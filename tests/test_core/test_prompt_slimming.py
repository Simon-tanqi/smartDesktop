# -*- coding: utf-8 -*-
"""上下文预算阶段 3：系统提示词分层瘦身回归。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tools as T  # noqa: E402
from core.context.token_counter import TokenCounter  # noqa: E402
from core.message_builder import build_system_prompt  # noqa: E402

T._ensure_tool_registration()


class TestSlimPrompt:
    def test_default_slim_prompt_budget_and_contract(self):
        p = T.build_dynamic_system_prompt([], None)
        c = TokenCounter()
        assert c.count_text(p) <= 5000
        for kw in ("P0", "P1", "load_domain_skills", "read_artifact", "工具", "action"):
            assert kw in p, f"精简提示词缺少关键约定: {kw}"

    def test_runtime_system_prompt_budget_with_domains(self):
        domains = ["excel_analyze", "office_word"]
        tp = T.build_tools_param(domains) or []
        p = T.build_dynamic_system_prompt(domains, None)
        full = build_system_prompt(mode="default", tools=tp, safety_rules=p)
        c = TokenCounter()
        assert c.count_message({"role": "system", "content": full}) <= 8000
        assert "## 当前可用工具" in full

    def test_tools_schema_not_duplicated_in_system(self):
        tools = [{"type": "function", "function": {
            "name": "read_file", "description": "VERY_LONG_DESCRIPTION_FOR_TEST", "parameters": {}}}]
        s = build_system_prompt(mode="default", tools=tools, safety_rules="rules")
        assert "read_file" in s
        assert "VERY_LONG_DESCRIPTION_FOR_TEST" not in s
        assert "## 角色与模式" not in s  # default 模式不再占提示词

    def test_domain_hints_and_skills_included(self):
        p = T.build_dynamic_system_prompt(["excel_analyze"], None)
        assert "任务要点" in p
        assert "技能域：excel_analyze" in p
        assert "excel_read" in p

    def test_t1_skill_budget(self):
        p = T.build_dynamic_system_prompt(["excel_analyze"], None, tier="T1_SIMPLE")
        assert TokenCounter().count_text(p) <= 2000

    def test_catalog_lists_only_unloaded_domains(self):
        p = T.build_dynamic_system_prompt([], None)
        assert "load_domain_skills" in p
        catalog = [line for line in p.splitlines() if "可按需通过" in line]
        assert catalog and "excel_analyze" in catalog[0]
        p2 = T.build_dynamic_system_prompt(["excel_analyze"], None)
        catalog2 = [line for line in p2.splitlines() if "可按需通过" in line]
        assert catalog2 and "excel_analyze" not in catalog2[0]

    def test_legacy_layer_switch(self, monkeypatch):
        monkeypatch.setenv("CONTEXT_PROMPT_LAYER", "legacy")
        legacy = T.build_dynamic_system_prompt([], None)
        monkeypatch.delenv("CONTEXT_PROMPT_LAYER", raising=False)
        slim = T.build_dynamic_system_prompt([], None)
        c = TokenCounter()
        assert c.count_text(legacy) > c.count_text(slim) * 3
        assert "SmartDesktop Agent — 核心系统提示词" in legacy
        assert "SmartDesktop Agent — 核心系统提示词" not in slim
