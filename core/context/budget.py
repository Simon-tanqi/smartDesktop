"""预算计算：按模型窗口与 tier 计算固定开销、可支配预算与水位线。"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional

from .policy import ContextPolicy


class Tier(str, Enum):
    T0_RULE = "T0_RULE"
    T1_SIMPLE = "T1_SIMPLE"
    T2_STANDARD = "T2_STANDARD"
    T3_COMPLEX = "T3_COMPLEX"


_COMPLEX_HINTS = (
    "对比", "汇总", "报告", "ppt", "excel", "word", "多表", "多文件", "批量",
    "分析", "生成", "制作", "整理", "计划", "规划", "调研", "提取", "合并", "转换",
)
_TOOL_HINTS = (
    "文件", "表格", "excel", "word", "ppt", "读取", "写入", "搜索", "命令",
    "生成", "下载", "截图", "打开", "查询",
)


def resolve_tier(route_level: Optional[str], user_message: str = "",
                 window: Optional[int] = None) -> Tier:
    """根据意图层级/用户消息/窗口推断任务档位（保守：不确定时归 STANDARD）。"""
    lv = (route_level or "").upper()
    if lv in ("L0", "L1"):
        return Tier.T0_RULE
    msg = (user_message or "").lower()
    looks_complex = lv == "L3" or any(k in msg for k in _COMPLEX_HINTS)
    if looks_complex:
        tier = Tier.T3_COMPLEX
    elif lv == "L2" and not any(k in msg for k in _TOOL_HINTS):
        tier = Tier.T1_SIMPLE
    else:
        tier = Tier.T2_STANDARD
    if window and window < 8192 and tier != Tier.T0_RULE:
        tier = Tier.T1_SIMPLE
    return tier


@dataclass
class BudgetBreakdown:
    window: int
    output_reserve: int
    safety_margin: int
    fixed_tokens: int           # system + tools schema
    discretionary: int          # 真正可留给历史/任务/工具的流动预算
    max_allowed: int            # window * hard_limit_ratio
    watermarks: Dict[str, int]  # 各水位的 token 数


def compute_budget(window: int, output_reserve: int, fixed_tokens: int,
                   policy: Optional[ContextPolicy] = None) -> BudgetBreakdown:
    policy = policy or ContextPolicy()
    window = max(0, int(window))
    output_reserve = max(0, int(output_reserve))
    fixed_tokens = max(0, int(fixed_tokens))
    safety = int(round(window * float(policy.safety_ratio)))
    max_allowed = int(round(window * float(policy.hard_limit_ratio)))
    discretionary = max(0, window - output_reserve - safety - fixed_tokens)
    wm = {k: int(round(window * v)) for k, v in (policy.watermarks or {}).items()}
    return BudgetBreakdown(
        window=window, output_reserve=output_reserve, safety_margin=safety,
        fixed_tokens=fixed_tokens, discretionary=discretionary,
        max_allowed=max_allowed, watermarks=wm,
    )


def watermark_state(used_tokens: int, window: int,
                    policy: Optional[ContextPolicy] = None) -> str:
    """按当前输入占用返回水位：normal / soft / hard / emergency。"""
    policy = policy or ContextPolicy()
    if not window or window <= 0:
        return "normal"
    ratio = float(used_tokens) / float(window)
    wm = policy.watermarks or {}
    if ratio >= float(wm.get("emergency", 0.92)):
        return "emergency"
    if ratio >= float(wm.get("hard", 0.80)):
        return "hard"
    if ratio >= float(wm.get("soft", 0.60)):
        return "soft"
    return "normal"
