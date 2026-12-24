# -*- coding: utf-8 -*-
"""上下文预算阶段 2 回归：ArtifactStore、工具结果信封、read_artifact、excel_read 游标。"""
import json
import sys
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.context.artifacts import ArtifactStore  # noqa: E402
from core.context.envelope import apply_envelopes, build_envelope  # noqa: E402
from core.context.token_counter import TokenCounter  # noqa: E402


class TestArtifactStore:
    def test_save_load_idempotent(self, tmp_path):
        store = ArtifactStore(root=str(tmp_path))
        raw = '{"success": true, "data": [1, 2, 3]}'
        aid = store.make_id("sess1", "call_1", raw)
        assert aid.startswith("art_")
        saved = store.save(raw, session_id="sess1", tool_name="excel_read",
                           tool_call_id="call_1", artifact_id=aid)
        assert saved == aid
        rec = store.load(aid)
        assert rec["content"] == raw and rec["tool_name"] == "excel_read"
        # 重复保存幂等
        assert store.save(raw, session_id="sess1", tool_call_id="call_1", artifact_id=aid) == aid

    def test_invalid_id_rejected(self, tmp_path):
        store = ArtifactStore(root=str(tmp_path))
        assert store.load("../etc/passwd") is None
        with pytest.raises(ValueError):
            store.save("x", session_id="s", artifact_id="../../evil")

    def test_session_sanitized_and_isolated(self, tmp_path):
        store = ArtifactStore(root=str(tmp_path))
        aid = store.save("hello", session_id="../../evil", tool_call_id="c1", tool_name="t")
        files = list(tmp_path.rglob(aid + ".json"))
        assert len(files) == 1
        assert files[0].parent.name == "default"
        assert tmp_path.resolve() in files[0].resolve().parents


class TestEnvelope:
    def _big_raw(self, n=80):
        return json.dumps({
            "success": True, "message": "读取成功",
            "columns": ["订单号", "部门", "销售额"],
            "total_rows": n + 3, "header_row": 2,
            "data": [{"订单号": f"SO{i:04d}", "部门": "销售一部", "销售额": i * 100} for i in range(n)],
            "warnings": ["表头自动探测"],
        }, ensure_ascii=False)

    def test_build_envelope_fields_and_cap(self):
        counter = TokenCounter()
        raw = self._big_raw()
        env_text = build_envelope("excel_read", raw, "art_0123456789abcdef", counter, cap_tokens=600)
        env = json.loads(env_text)
        assert env["_context_envelope"] is True
        assert env["artifact_id"] == "art_0123456789abcdef"
        assert env["truncated"] is True
        assert "read_artifact" in env["hint"]
        assert env["success"] is True
        assert counter.count_text(env_text) <= 600
        assert env["original_chars"] == len(raw)

    def test_apply_envelopes_replaces_only_large_tool(self, tmp_path):
        counter = TokenCounter()
        store = ArtifactStore(root=str(tmp_path))
        big = self._big_raw(120)
        small = '{"success": true, "message": "ok"}'
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "excel_read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "excel_read", "content": big},
            {"role": "tool", "tool_call_id": "c2", "name": "get_time", "content": small},
        ]
        out, stats = apply_envelopes(msgs, session_id="sess", provider="deepseek", model="deepseek-chat",
                                     tier="T2_STANDARD", counter=counter, store=store)
        assert len(stats) == 1 and stats[0]["tool"] == "excel_read"
        assert stats[0]["before_tokens"] > stats[0]["after_tokens"]
        assert out[0] is msgs[0]
        assert out[1] == msgs[1]  # assistant(tool_calls) 不受影响
        env = json.loads(out[2]["content"])
        assert env["artifact_id"] == stats[0]["artifact_id"]
        assert out[3]["content"] == small
        # 入参原文不被修改（检查点/会话库仍是全量）
        assert msgs[2]["content"] == big
        # artifact 里保存的是完整原文
        rec = store.load(stats[0]["artifact_id"])
        assert rec["content"] == big
        assert rec["tool_name"] == "excel_read"

    def test_envelope_idempotent(self, tmp_path):
        counter = TokenCounter()
        store = ArtifactStore(root=str(tmp_path))
        env_text = build_envelope("excel_read", self._big_raw(), "art_0123456789abcdef", counter, 600)
        msgs = [{"role": "tool", "tool_call_id": "c1", "name": "excel_read", "content": env_text}]
        out, stats = apply_envelopes(msgs, session_id="s", tier="T2_STANDARD", counter=counter, store=store)
        assert stats == []
        assert out[0] is msgs[0]

    def test_small_tool_untouched(self, tmp_path):
        counter = TokenCounter()
        store = ArtifactStore(root=str(tmp_path))
        msgs = [{"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": '{"success": true}'}]
        out, stats = apply_envelopes(msgs, session_id="s", tier="T2_STANDARD", counter=counter, store=store)
        assert stats == [] and out[0] is msgs[0]


class TestReadArtifactTool:
    def _register(self):
        import tools as T
        T._ensure_tool_registration()
        return T

    def test_read_artifact_paging_json_rows(self, tmp_path, monkeypatch):
        T = self._register()
        assert "read_artifact" in T.TOOL_REGISTRY
        store = ArtifactStore(root=str(tmp_path))
        rows = [{"订单号": f"SO{i:04d}", "部门": "销售一部", "销售额": i * 100} for i in range(60)]
        raw = json.dumps({"success": True, "message": "读取成功", "columns": ["订单号", "部门", "销售额"],
                          "total_rows": 63, "data": rows}, ensure_ascii=False)
        aid = store.save(raw, session_id="sess", tool_name="excel_read", tool_call_id="c1")
        monkeypatch.setattr("core.context.artifacts._default_root", lambda: tmp_path)
        fn = T.TOOL_REGISTRY["read_artifact"]["function"]
        r = json.loads(fn(artifact_id=aid, offset=50, limit=50))
        assert r["success"] is True and r["total_items"] == 60
        assert len(r["page"]) == 10 and r["next_offset"] is None and r["truncated"] is False
        assert r["meta"]["columns"] == ["订单号", "部门", "销售额"]
        r0 = json.loads(fn(artifact_id=aid, offset=0, limit=50))
        assert r0["next_offset"] == 50 and r0["truncated"] is True and len(r0["page"]) == 50

    def test_read_artifact_text_lines_and_missing(self, tmp_path, monkeypatch):
        T = self._register()
        store = ArtifactStore(root=str(tmp_path))
        raw = "\n".join(f"line {i}" for i in range(10))
        aid = store.save(raw, session_id="sess", tool_name="run_cmd", tool_call_id="c2")
        monkeypatch.setattr("core.context.artifacts._default_root", lambda: tmp_path)
        fn = T.TOOL_REGISTRY["read_artifact"]["function"]
        r = json.loads(fn(artifact_id=aid, offset=8, limit=5))
        assert r["page"] == "line 8\nline 9" and r["next_offset"] is None
        r2 = json.loads(fn(artifact_id="art_ffffffffffffffff"))
        assert r2["success"] is False


class TestExcelReadCursor:
    def _call(self, **kw):
        import tools as T
        T._ensure_tool_registration()
        return json.loads(T.TOOL_REGISTRY["excel_read"]["function"](**kw))

    def test_pagination_and_summary(self, tmp_path):
        f = tmp_path / "p.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["部门", "销售额"])
        for i in range(60):
            ws.append(["销售一部" if i % 2 == 0 else "销售二部", (i + 1) * 10])
        wb.save(f)
        r1 = self._call(file_path=str(f), max_rows=50)
        assert r1["success"] is True
        assert len(r1["data"]) == 50
        assert r1["truncated"] is True
        assert r1["next_cursor"]["offset"] == 50
        assert r1["summary"]["销售额"]["sum"] == sum((i + 1) * 10 for i in range(60))
        assert r1["total_rows"] == 61
        r2 = self._call(file_path=str(f), offset=50, max_rows=50)
        assert len(r2["data"]) == 10
        assert r2["truncated"] is False and r2["next_cursor"] is None
        assert r2["data"][0]["销售额"] == 510
