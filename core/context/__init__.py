"""上下文预算子系统（阶段 0/1：策略、计量、预算与影子账本）。

当前阶段只做“统计与报告”，不改变任何消息裁剪/压缩行为；
后续阶段由 ContextBudgetManager 基于这里的计量与预算执行实际裁剪。
"""
from .policy import ContextPolicy, TierSpec, ModelWindowSpec, load_policy, resolve_window
from .token_counter import TokenCounter, TokenCalibrator, make_counter
from .budget import Tier, BudgetBreakdown, compute_budget, resolve_tier, watermark_state
from .artifacts import ArtifactStore
from .envelope import apply_envelopes, build_envelope
from .manager import ContextBudgetManager, PreparedContext
from .task_state import TaskState
from .shadow import build_shadow_report, log_shadow_report

__all__ = [
    "ContextPolicy", "TierSpec", "ModelWindowSpec", "load_policy", "resolve_window",
    "TokenCounter", "TokenCalibrator", "make_counter",
    "Tier", "BudgetBreakdown", "compute_budget", "resolve_tier", "watermark_state",
    "build_shadow_report", "log_shadow_report",
    "ArtifactStore", "apply_envelopes", "build_envelope",
    "ContextBudgetManager", "PreparedContext", "TaskState",
]
