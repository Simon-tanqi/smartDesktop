# -*- coding: utf-8 -*-
"""上下文预算阶段 0/1 回归：计量、预算公式、策略加载、tier、影子账本。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.context import (  # noqa: E402
    BudgetBreakdown, ContextPolicy, Tier, TokenCalibrator,
    TokenCounter, build_shadow_report, compute_budget, load_policy, make_counter,
    resolve_tier, resolve_window, watermark_state,
)


class TestTokenCounter:
    def test_empty_text(self):
        assert TokenCounter().count_text("") == 0

    def test_cjk_and_ascii_ratio(self):
        c = TokenCounter(cjk_per_char=1.0, ascii_per_char=0.5, per_message_overhead=0)
        assert c.count_text("你好世界") == 4
        assert c.count_text("abcd") == 2

    def test_message_overhead_and_content(self):
        c = TokenCounter(cjk_per_char=1.0, ascii_per_char=0.5, per_message_overhead=4)
        assert c.count_message({"role": "user", "content": "abcd"}) == 6

    def test_tool_calls_arguments_counted(self):
        c = TokenCounter(cjk_per_char=1.0, ascii_per_char=0.5, per_message_overhead=4)
        msg = {
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": "write_file", "arguments": json.dumps({"content": "x" * 400})}}],
        }
        base = {"role": "assistant", "content": ""}
        assert c.count_message(msg) > c.count_message(base) + 100

    def test_tools_schema_counted(self):
        c = TokenCounter()
        tools = [{"type": "function", "function": {"name": "read_file", "description": "读取文件内容",
                                                   "parameters": {"type": "object"}}}]
        assert c.count_tools(tools) > 0
        assert c.count_tools(None) == 0

    def test_messages_split(self):
        c = TokenCounter()
        msgs = [{"role": "system", "content": "系统提示"}, {"role": "user", "content": "你好"}]
        total, system, history = c.count_messages_split(msgs)
        assert total == system + history
        assert system > 0 and history > 0

    def test_multimodal_content(self):
        c = TokenCounter(image_tokens=100)
        content = [{"type": "text", "text": "abc"}, {"type": "image_url", "image_url": {"url": "x"}}]
        assert c.count_content(content) >= 100

    def test_make_counter_uses_policy(self):
        p = ContextPolicy(estimator={"cjk_per_char": 1.0, "ascii_per_char": 0.5,
                                     "per_message_overhead": 4, "image_tokens": 10})
        c = make_counter(p)
        assert c.cjk_per_char == 1.0 and c.ascii_per_char == 0.5


class TestBudget:
    def test_budget_formula(self):
        p = ContextPolicy()
        b = compute_budget(window=28000, output_reserve=4096, fixed_tokens=8000, policy=p)
        assert isinstance(b, BudgetBreakdown)
        assert b.safety_margin == 1400
        assert b.max_allowed == 26600
        assert b.discretionary == 28000 - 4096 - 1400 - 8000
        assert b.watermarks["soft"] == 16800 and b.watermarks["emergency"] == 25760

    def test_budget_never_negative(self):
        b = compute_budget(window=4096, output_reserve=2048, fixed_tokens=5000,
                           policy=ContextPolicy())
        assert b.discretionary == 0

    def test_watermark_states(self):
        p = ContextPolicy()
        assert watermark_state(1000, 28000, p) == "normal"
        assert watermark_state(17000, 28000, p) == "soft"
        assert watermark_state(23000, 28000, p) == "hard"
        assert watermark_state(26000, 28000, p) == "emergency"
        assert watermark_state(100, 0, p) == "normal"


class TestPolicy:
    def test_load_default_policy(self):
        p = load_policy()
        assert p.default_window == 32768
        assert p.safety_ratio == 0.05
        assert "deepseek-chat" in p.model_windows
        assert p.model_windows["deepseek-chat"].window == 65536
        assert {"T1_SIMPLE", "T2_STANDARD", "T3_COMPLEX"} <= set(p.tiers)
        assert p.tiers["T3_COMPLEX"].output_reserve == 8192

    def test_resolve_window_priority(self):
        p = load_policy()
        assert resolve_window(p, "deepseek", "deepseek-chat") == (65536, "policy:deepseek-chat")
        assert resolve_window(p, "deepseek", "unknown-model") == (32768, "default")
        assert resolve_window(p, "ollama", "deepseek-r1:7b") == (4096, "ollama_default")
        assert resolve_window(p, "deepseek", "deepseek-chat", {"context_window": 90000}) == (90000, "model_config")

    def test_policy_cache_reloads_on_mtime(self, tmp_path):
        f = tmp_path / "policy.yaml"
        f.write_text("context:\n  default_window: 11111\n", encoding="utf-8")
        p1 = load_policy(str(f))
        assert p1.default_window == 11111
        f.write_text("context:\n  default_window: 22222\n", encoding="utf-8")
        import os
        os.utime(f, (f.stat().st_atime, f.stat().st_mtime + 2))
        p2 = load_policy(str(f))
        assert p2.default_window == 22222


class TestTier:
    def test_rule_route_is_t0(self):
        assert resolve_tier("L0", "你好") == Tier.T0_RULE
        assert resolve_tier("L1", "现在几点") == Tier.T0_RULE

    def test_complex_route_or_hints(self):
        assert resolve_tier("L3", "帮我做一份报告") == Tier.T3_COMPLEX
        assert resolve_tier("L2", "把 Excel 汇总成 PPT 报告") == Tier.T3_COMPLEX

    def test_simple_l2_without_tool_hints(self):
        assert resolve_tier("L2", "解释一下什么是向量") == Tier.T1_SIMPLE

    def test_tool_hints_default_standard(self):
        assert resolve_tier("L2", "读取这个文件的内容") == Tier.T2_STANDARD

    def test_small_window_forces_simple(self):
        assert resolve_tier("L3", "帮我做一份报告", window=4096) == Tier.T1_SIMPLE


class TestCalibrator:
    def test_observe_and_factor(self):
        cal = TokenCalibrator(alpha=0.5)
        assert cal.observe("m", 100, 120) == 1.2
        assert cal.observe("m", 100, 100) == 1.1
        assert cal.factor("none") == 1.0
        assert cal.calibrated("m", 1000) == 1100


class TestShadowReport:
    def _msgs(self):
        return [
            {"role": "system", "content": "你是桌面助手"},
            {"role": "user", "content": "读取文件"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"file_path": "D:\\\\a.txt"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "文件内容" * 20},
        ]

    def test_report_fields_and_math(self):
        msgs = self._msgs()
        tools = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
        r = build_shadow_report(msgs, tools, provider="deepseek", model="deepseek-chat", step=3)
        c = TokenCounter(cjk_per_char=0.9, ascii_per_char=0.28, per_message_overhead=4)
        assert r["event"] == "context_budget_shadow"
        assert r["window"] == 65536
        assert r["system_tokens"] == c.count_message(msgs[0])
        assert r["tools_schema_tokens"] == c.count_tools(tools)
        assert r["history_tokens"] == sum(c.count_message(m) for m in msgs[1:])
        assert r["input_tokens"] == r["system_tokens"] + r["tools_schema_tokens"] + r["history_tokens"]
        assert r["projected_total"] == r["input_tokens"] + r["output_reserve"]
        assert r["max_allowed"] == int(round(65536 * 0.95))
        assert r["discretionary"] == max(0, 65536 - r["output_reserve"] - r["safety_margin"] - r["fixed_tokens"])
        assert r["legacy_estimate_tokens"] > 0
        assert isinstance(r["over_budget"], bool)
        assert r["tier_guess"] in ("T1_SIMPLE", "T2_STANDARD", "T3_COMPLEX")

    def test_explicit_tier_and_ollama_window(self):
        r = build_shadow_report([{"role": "user", "content": "hi"}], None,
                                provider="ollama", model="deepseek-r1:7b", tier="T1_SIMPLE")
        assert r["window"] == 4096
        assert r["window_source"] == "ollama_default"
        assert r["tier_guess"] == "T1_SIMPLE"
        assert r["output_reserve"] == 1024

    def test_legacy_estimate_ignores_tools_and_args(self):
        msgs = [{"role": "assistant", "content": "hi", "tool_calls": [
            {"function": {"name": "x", "arguments": "a" * 300}}]}]
        r = build_shadow_report(msgs, None, provider="deepseek", model="deepseek-chat")
        assert r["history_tokens"] > r["legacy_estimate_tokens"] + 50
