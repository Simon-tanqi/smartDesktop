# -*- coding: utf-8 -*-
"""上下文预算阶段 4 回归：ContextBudgetManager 水位线裁剪、TaskState、不变量。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.context.artifacts import ArtifactStore  # noqa: E402
from core.context.manager import ContextBudgetManager, _verify_pairing  # noqa: E402
from core.context.task_state import TaskState  # noqa: E402
from core.context.token_counter import TokenCounter  # noqa: E402


def _mgr(tmp_path):
    return ContextBudgetManager(store=ArtifactStore(root=str(tmp_path)))


def _tool_group(i, content):
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "name": "read_file", "content": content},
    ]


class TestTaskState:
    def test_from_messages_and_roundtrip(self):
        msgs = [
            {"role": "user", "content": "读取三个表并汇总成报告。必须用中文输出"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "excel_read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "excel_read", "content": json.dumps({
                "_context_envelope": True, "success": True, "summary": "读取成功",
                "key_facts": {"total_rows": 120, "columns": ["部门", "销售额"]},
                "artifact_id": "art_0123456789abcdef"}, ensure_ascii=False)},
            {"role": "user", "content": "好的继续"},
        ]
        st = TaskState.from_messages(msgs)
        assert st.goal.startswith("读取三个表")
        assert any("中文" in c for c in st.constraints)
        assert st.key_facts.get("total_rows") == 120
        assert "art_0123456789abcdef" in st.artifacts
        assert any("excel_read" in d for d in st.done)
        assert st.meaningful() is True
        st2 = TaskState.from_dict(st.to_dict())
        assert st2.to_dict() == st.to_dict()
        text = st.to_message_text(TokenCounter(), max_tokens=600)
        assert text.startswith("[TASK_STATE]")

    def test_simple_task_not_meaningful(self):
        st = TaskState.from_messages([{"role": "user", "content": "什么是向量？"}])
        assert st.meaningful() is False


class TestPrepareBasics:
    def test_no_pressure_returns_same(self, tmp_path):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "你好"}]
        orig = [dict(m) for m in msgs]
        res = _mgr(tmp_path).prepare(msgs, None, provider="deepseek", model="deepseek-chat",
                                     tier="T2_STANDARD", user_message="你好")
        assert res.messages == msgs
        assert msgs == orig
        assert res.report["over_budget"] is False
        assert res.report["watermark"] == "normal"

    def test_envelope_large_tool_result(self, tmp_path):
        big = json.dumps({"success": True, "message": "读取成功", "columns": ["a"],
                          "data": [{"a": "销售明细数据" * 4} for i in range(300)]}, ensure_ascii=False)
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "读取文件"}]
        msgs += _tool_group(1, big)
        res = _mgr(tmp_path).prepare(msgs, None, provider="deepseek", model="deepseek-chat",
                                     session_id="s1", tier="T2_STANDARD", user_message="读取文件")
        assert any(a.startswith("envelope:") for a in res.actions)
        tool_msg = next(m for m in res.messages if m.get("role") == "tool")
        env = json.loads(tool_msg["content"])
        assert env["truncated"] is True and env["artifact_id"].startswith("art_")
        # 原始消息不变
        assert msgs[-1]["content"] == big
        assert _verify_pairing(res.messages)

    def test_soft_watermark_ages_old_tool_results(self, tmp_path):
        mgr = _mgr(tmp_path)
        msgs = [{"role": "system", "content": "sys"}]
        for i in range(13):
            content = json.dumps({"success": True, "message": "ok", "content": "测" * 430}, ensure_ascii=False)
            msgs += _tool_group(i, content)
        msgs += [{"role": "user", "content": "继续总结"}, {"role": "assistant", "content": "好的"}]
        res = mgr.prepare(msgs, None, provider="x", model="y", model_config={"context_window": 8000},
                          tier="T1_SIMPLE", session_id="s2")
        assert any(a.startswith("age:") for a in res.actions), res.actions
        assert res.report["after_tokens"] < res.report["before_tokens"]
        assert res.report["invariants_ok"] is True
        assert any("artifact_id" in (m.get("content") or "") for m in res.messages if m.get("role") == "tool")

    def test_hard_pressure_summarizes_old_units(self, tmp_path):
        mgr = _mgr(tmp_path)
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "读取多个文件并生成报告"}]
        for i in range(30):
            content = json.dumps({"success": True, "message": "ok", "total_rows": i, "columns": ["a"],
                                  "content": "数据" * 60}, ensure_ascii=False)
            msgs += _tool_group(i, content)
        msgs += [{"role": "user", "content": "继续"}]
        res = mgr.prepare(msgs, None, provider="x", model="y", model_config={"context_window": 8000},
                          tier="T2_STANDARD", session_id="s3")
        assert any(a.startswith("summarize:") for a in res.actions), res.actions
        assert any(m.get("role") == "system" and str(m.get("content", "")).startswith("[历史摘要]")
                   for m in res.messages)
        assert res.report["after_tokens"] < res.report["before_tokens"]
        assert res.report["invariants_ok"] is True
        assert _verify_pairing(res.messages)

    def test_task_state_injected_only_when_meaningful(self, tmp_path):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "整理数据"}]
        msgs += _tool_group(1, json.dumps({"success": True, "message": "ok"}, ensure_ascii=False))
        res = _mgr(tmp_path).prepare(msgs, None, provider="deepseek", model="deepseek-chat",
                                     tier="T2_STANDARD", session_id="s4", user_message="整理数据")
        assert res.report["task_state_injected"] is True
        assert "[TASK_STATE]" in res.messages[0]["content"]
        # 简单任务不注入
        simple = [{"role": "system", "content": "sys"}, {"role": "user", "content": "什么是向量？"}]
        res2 = _mgr(tmp_path).prepare(simple, None, provider="deepseek", model="deepseek-chat",
                                      tier="T2_STANDARD", user_message="什么是向量？")
        assert res2.report["task_state_injected"] is False
        assert "[TASK_STATE]" not in res2.messages[0]["content"]
