# -*- coding: utf-8 -*-
"""上下文预算阶段 5 回归：usage 归一化、流式 usage 采集、持久化校准。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import llm_client  # noqa: E402
from core.context.token_counter import TokenCounter  # noqa: E402
from core.context import usage as usage_mod  # noqa: E402


def _msgs():
    return [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]


class FakeResp:
    status_code = 200
    text = ""

    def __init__(self, lines=None, json_data=None):
        self._lines = lines or []
        self._json = json_data or {}

    def raise_for_status(self):
        return None

    def iter_lines(self, decode_unicode=True):
        for line in self._lines:
            yield line

    def json(self):
        return self._json


class TestNormalizeUsage:
    def test_openai_usage(self):
        n = usage_mod.normalize_usage({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120})
        assert n == {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}

    def test_ollama_usage(self):
        n = usage_mod.normalize_usage({"prompt_eval_count": 80, "eval_count": 15})
        assert n["prompt_tokens"] == 80 and n["completion_tokens"] == 15 and n["total_tokens"] == 95

    def test_empty(self):
        n = usage_mod.normalize_usage(None)
        assert n["prompt_tokens"] is None and n["total_tokens"] is None


class TestCalibration:
    def test_record_usage_persists_and_ema(self, tmp_path):
        f = tmp_path / "cal.json"
        rec = usage_mod.record_usage("deepseek:deepseek-chat", 1000,
                                     {"prompt_tokens": 1200, "completion_tokens": 50},
                                     path=str(f), log=False)
        assert rec["estimated_prompt_tokens"] == 1000 and rec["actual_prompt_tokens"] == 1200
        assert rec["total_tokens"] == 1250
        assert abs(rec["factor"] - 1.2) < 1e-6
        assert abs(usage_mod.get_factor("deepseek:deepseek-chat", str(f)) - 1.2) < 1e-6
        # 第二次观察按 EMA(alpha=0.3) 更新
        rec2 = usage_mod.record_usage("deepseek:deepseek-chat", 1000,
                                      {"prompt_tokens": 1100}, path=str(f), log=False)
        assert abs(rec2["factor"] - 1.17) < 1e-6
        # 持久化文件可读
        data = json.loads(f.read_text(encoding="utf-8"))
        assert abs(data["ratios"]["deepseek:deepseek-chat"] - 1.17) < 1e-6
        # 清空内存缓存后从磁盘恢复
        usage_mod._CACHE.pop(str(f), None)
        assert abs(usage_mod.get_factor("deepseek:deepseek-chat", str(f)) - 1.17) < 1e-6

    def test_no_actual_usage_returns_none(self, tmp_path):
        assert usage_mod.record_usage("m", 1000, {}, path=str(tmp_path / "c.json"), log=False) is None

    def test_record_stream_usage_estimates_prompt(self, tmp_path):
        msgs = _msgs()
        tools = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
        c = TokenCounter()
        est = c.count_messages(msgs) + c.count_tools(tools)
        rec = usage_mod.record_stream_usage(
            {"prompt_tokens": est + 10, "completion_tokens": 5}, msgs, tools,
            provider="deepseek", model="deepseek-chat",
            path=str(tmp_path / "c.json"), log=False,
        )
        assert rec is not None
        assert rec["estimated_prompt_tokens"] == est
        assert rec["actual_prompt_tokens"] == est + 10
        assert rec["model_key"] == "deepseek:deepseek-chat"


class TestStreamUsageCapture:
    def test_openai_compatible_stream_requests_and_captures_usage(self, monkeypatch):
        captured = {}

        def fake_post(url, headers=None, json=None, stream=True, timeout=None):
            captured["url"] = url
            captured["payload"] = json
            lines = [
                'data: {"choices":[{"delta":{"content":"你好"}}]}',
                "",
                'data: {"choices":[],"usage":{"prompt_tokens":123,"completion_tokens":4,"total_tokens":127}}',
                "",
                "data: [DONE]",
                "",
            ]
            return FakeResp(lines=lines)

        monkeypatch.setattr(llm_client._session, "post", fake_post)
        events = list(llm_client._deepseek_call_stream(
            _msgs(), "deepseek-chat", "sk-test", "https://api.deepseek.com", trace_id="ut"))
        result = [e for e in events if e.get("type") == "result"][-1]
        assert result["usage"]["prompt_tokens"] == 123
        assert result["usage"]["completion_tokens"] == 4
        assert captured["payload"]["stream_options"] == {"include_usage": True}
        assert captured["payload"]["stream"] is True

    def test_stream_usage_flag_disables_stream_options(self, monkeypatch):
        captured = {}
        monkeypatch.setenv("SMARTDESKTOP_STREAM_USAGE", "0")

        def fake_post(url, headers=None, json=None, stream=True, timeout=None):
            captured["payload"] = json
            return FakeResp(lines=['data: {"choices":[{"delta":{"content":"hi"}}]}', "data: [DONE]", ""])

        monkeypatch.setattr(llm_client._session, "post", fake_post)
        list(llm_client._deepseek_call_stream(
            _msgs(), "deepseek-chat", "sk-test", "https://api.deepseek.com", trace_id="ut"))
        assert "stream_options" not in captured["payload"]

    def test_nonstream_openai_usage_attached(self, monkeypatch):
        def fake_post(url, headers=None, json=None, stream=True, timeout=None):
            return FakeResp(json_data={
                "choices": [{"message": {"content": "hi"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            })

        monkeypatch.setattr(llm_client._session, "post", fake_post)
        events = list(llm_client._deepseek_call_stream(
            _msgs(), "deepseek-chat", "sk-test", "https://api.deepseek.com",
            trace_id="ut", stream=False))
        result = [e for e in events if e.get("type") == "result"][-1]
        assert result["usage"]["prompt_tokens"] == 10

    def test_ollama_stream_captures_eval_counts(self, monkeypatch):
        def fake_post(url, headers=None, json=None, stream=True, timeout=None):
            lines = [
                '{"message":{"content":"hi"},"done":false}',
                '{"message":{"content":""},"done":true,"prompt_eval_count":88,"eval_count":5}',
            ]
            return FakeResp(lines=lines)

        monkeypatch.setattr(llm_client._session, "post", fake_post)
        events = list(llm_client._ollama_call_stream(_msgs(), "deepseek-r1:7b", trace_id="ut"))
        result = [e for e in events if e.get("type") == "result"][-1]
        assert result["usage"] == {"prompt_eval_count": 88, "eval_count": 5}
