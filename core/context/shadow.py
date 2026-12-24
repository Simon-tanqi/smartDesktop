"""影子账本（阶段 0）：只统计并写日志，不改变任何消息/裁剪行为。

每次 LLM 调用前由 llm_client.call_llm_and_parse 调用 log_shadow_report：
- 用 TokenCounter 统计 system / tools schema / history 的真实构成（估算）
- 用预算公式计算该模型窗口下的可支配预算与水位
- 以 `context_budget_shadow {json}` 形式写入应用日志，供后续阶段标定与对比
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from .budget import Tier, compute_budget, resolve_tier, watermark_state
from .policy import ContextPolicy, load_policy, resolve_window
from .token_counter import TokenCounter, make_counter


def _last_user_message(messages: List[Dict[str, Any]]) -> str:
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content", "")
            return c if isinstance(c, str) else str(c)
    return ""


def _legacy_estimate(messages: List[Dict[str, Any]]) -> int:
    """旧版 memory.compressor.estimate_messages_tokens 的口径（仅 content + 4，不计 tools）。"""
    total = 0
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        text = m.get("content", "") or ""
        if not isinstance(text, str):
            text = str(text)
        cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff" or "\u3040" <= c <= "\u30ff")
        ascii_n = len(text) - cjk
        total += max(1, int(cjk * 1.5 + ascii_n * 0.25)) if text else 0
        total += 4
    return total


def _tier_spec(policy: ContextPolicy, tier: Tier):
    return policy.tiers.get(tier.value)


def build_shadow_report(messages: List[Dict[str, Any]], tools_param: Any,
                        provider: str = "", model: str = "",
                        policy: Optional[ContextPolicy] = None,
                        model_config: Optional[Dict[str, Any]] = None,
                        tier: Optional[Tier] = None,
                        route_level: Optional[str] = None,
                        user_message: str = "",
                        step: Optional[int] = None,
                        counter: Optional[TokenCounter] = None) -> Dict[str, Any]:
    policy = policy or load_policy()
    counter = counter or make_counter(policy)
    window, window_source = resolve_window(policy, provider, model, model_config)

    tier_enum = tier if isinstance(tier, Tier) else None
    if tier_enum is None:
        if isinstance(tier, str):
            try:
                tier_enum = Tier(tier)
            except ValueError:
                tier_enum = None
    if tier_enum is None:
        tier_enum = resolve_tier(route_level, user_message or _last_user_message(messages or []), window)

    spec = _tier_spec(policy, tier_enum)
    output_reserve = int(spec.output_reserve) if spec is not None else 4096
    if tier_enum == Tier.T0_RULE:
        output_reserve = 0
    output_reserve = min(output_reserve, max(0, window // 2))

    total_messages, system_tokens, history_tokens = counter.count_messages_split(messages or [])
    tools_tokens = counter.count_tools(tools_param)
    input_tokens = system_tokens + tools_tokens + history_tokens
    fixed_tokens = system_tokens + tools_tokens
    budget = compute_budget(window, output_reserve, fixed_tokens, policy)
    projected_total = input_tokens + output_reserve
    legacy = _legacy_estimate(messages or [])

    report: Dict[str, Any] = {
        "event": "context_budget_shadow",
        "provider": provider,
        "model": model,
        "step": step,
        "tier_guess": tier_enum.value,
        "window": window,
        "window_source": window_source,
        "message_count": len(messages or []),
        "system_tokens": system_tokens,
        "tools_schema_tokens": tools_tokens,
        "history_tokens": history_tokens,
        "input_tokens": input_tokens,
        "fixed_tokens": fixed_tokens,
        "output_reserve": output_reserve,
        "safety_margin": budget.safety_margin,
        "discretionary": budget.discretionary,
        "max_allowed": budget.max_allowed,
        "projected_total": projected_total,
        "utilization": round(input_tokens / window, 4) if window else None,
        "projected_utilization": round(projected_total / window, 4) if window else None,
        "watermark": watermark_state(input_tokens, window, policy),
        "over_budget": projected_total > budget.max_allowed,
        "legacy_estimate_tokens": legacy,
        "estimator": counter.name,
    }
    return report


def log_shadow_report(trace_id: str = "", session_id: str = "", step: Optional[int] = None,
                      messages: Optional[List[Dict[str, Any]]] = None, tools_param: Any = None,
                      provider: str = "", model: str = "", model_config: Optional[Dict[str, Any]] = None,
                      tier: Any = None, route_level: Optional[str] = None,
                      user_message: str = "", policy: Optional[ContextPolicy] = None) -> Dict[str, Any]:
    """生成并写入影子账本日志；任何异常都不影响主流程（由调用方兜底更保险）。"""
    report = build_shadow_report(
        messages or [], tools_param, provider=provider, model=model,
        policy=policy or load_policy(), model_config=model_config,
        tier=tier, route_level=route_level, user_message=user_message, step=step,
    )
    try:
        from logger import get_logger
        get_logger().info(
            "context_budget_shadow " + json.dumps(report, ensure_ascii=False, default=str),
            trace_id=trace_id, session_id=session_id,
        )
    except Exception:
        pass
    return report
