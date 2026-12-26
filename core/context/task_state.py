"""TaskState：结构化任务状态（目标/约束/关键事实/产物/已完成），用于跨压缩保持任务不失忆。

从对话消息确定性提取（不依赖 LLM）：
- goal：首条用户消息
- constraints：用户消息里含“不要/必须/只能/记住/偏好/别”等约束的短句
- key_facts：工具结果信封/摘要中的 key_facts（标量）
- artifacts：信封中的 artifact_id → 工具/摘要
- done：已完成的工具调用（成功/失败 + 摘要），保留最近若干条
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

_CONSTRAINT_HINTS = ("不要", "必须", "只能", "记住", "偏好", "别用", "不能用", "要求", "仅")


@dataclass
class TaskState:
    goal: str = ""
    constraints: List[str] = field(default_factory=list)
    key_facts: Dict[str, Any] = field(default_factory=dict)
    artifacts: Dict[str, str] = field(default_factory=dict)
    done: List[str] = field(default_factory=list)
    todo: List[str] = field(default_factory=list)
    current_focus: str = ""

    # ---------- 提取 ----------
    @classmethod
    def from_messages(cls, messages: List[Dict[str, Any]]) -> "TaskState":
        st = cls()
        msgs = messages or []
        first_user = True
        last_user = ""
        tool_results: Dict[str, Dict[str, Any]] = {}
        tool_names: Dict[str, str] = {}
        for m in msgs:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            content = m.get("content", "")
            if role == "user" and isinstance(content, str) and content.strip():
                txt = content.strip()
                last_user = txt
                if first_user:
                    st.goal = txt[:240]
                    first_user = False
                for seg in re.split(r"[。\n；;]", txt):
                    seg = seg.strip()
                    if seg and any(k in seg for k in _CONSTRAINT_HINTS) and len(seg) <= 120:
                        if seg not in st.constraints and len(st.constraints) < 5:
                            st.constraints.append(seg)
            elif role == "assistant" and isinstance(m.get("tool_calls"), list):
                for tc in m["tool_calls"]:
                    fn = tc.get("function") if isinstance(tc, dict) else None
                    if isinstance(fn, dict) and tc.get("id"):
                        tool_names[str(tc["id"])] = str(fn.get("name") or "?")
            elif role == "tool":
                cid = str(m.get("tool_call_id") or "")
                data: Dict[str, Any] = {}
                if isinstance(content, str):
                    try:
                        parsed = json.loads(content)
                        if isinstance(parsed, dict):
                            data = parsed
                    except Exception:
                        data = {}
                tool_results[cid] = data
        # 已完成步骤 + 信封关键事实/产物
        for cid, data in tool_results.items():
            name = str(data.get("tool") or tool_names.get(cid) or "?")
            if data.get("_context_envelope") or data.get("_context_gist"):
                ok = data.get("success", True)
                summary = str(data.get("summary") or data.get("message") or "")[:60]
                st.done.append(f"{name}: {'ok' if ok else 'fail'} {summary}".strip())
                aid = data.get("artifact_id")
                if aid:
                    st.artifacts[str(aid)] = f"{name}: {summary[:40]}"
                kf = data.get("key_facts")
                if isinstance(kf, dict):
                    for k, v in kf.items():
                        if isinstance(v, (str, int, float, bool)) and k not in ("success",):
                            st.key_facts[str(k)] = (v[:80] if isinstance(v, str) else v)
            else:
                # 普通工具结果：仅在明确有 message 时记录简短成功步骤
                if data.get("success") is True and len(st.done) < 12:
                    st.done.append(f"{name}: ok")
        # 限制长度
        if len(st.done) > 8:
            st.done = st.done[-8:]
        if len(st.key_facts) > 15:
            st.key_facts = dict(list(st.key_facts.items())[:15])
        st.current_focus = last_user[:120]
        return st

    # ---------- 输出 ----------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "goal": self.goal,
            "constraints": self.constraints,
            "key_facts": self.key_facts,
            "artifacts": self.artifacts,
            "done": self.done,
            "todo": self.todo,
            "current_focus": self.current_focus,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "TaskState":
        data = data or {}
        return cls(
            goal=str(data.get("goal") or ""),
            constraints=list(data.get("constraints") or []),
            key_facts=dict(data.get("key_facts") or {}),
            artifacts=dict(data.get("artifacts") or {}),
            done=list(data.get("done") or []),
            todo=list(data.get("todo") or []),
            current_focus=str(data.get("current_focus") or ""),
        )

    def meaningful(self) -> bool:
        """除 goal 外是否有值得注入的信息（避免简单问答多花 token）。"""
        return bool(self.constraints or self.key_facts or self.artifacts or self.done or self.todo)

    def to_message_text(self, counter=None, max_tokens: int = 700) -> str:
        """渲染为紧凑的 [TASK_STATE] 文本并限 token。"""
        data = self.to_dict()
        # goal 在目标消息里已有，这里保留精简版用于跨压缩锚定
        text = "[TASK_STATE] " + json.dumps(data, ensure_ascii=False, default=str)
        if counter is None:
            return text
        if counter.count_text(text) <= max_tokens:
            return text
        # 逐步收缩：done -> key_facts -> constraints -> artifacts
        d = self.to_dict()
        while counter.count_text("[TASK_STATE] " + json.dumps(d, ensure_ascii=False, default=str)) > max_tokens:
            if len(d["done"]) > 1:
                d["done"] = d["done"][-max(1, len(d["done"]) // 2):]
            elif len(d["key_facts"]) > 2:
                d["key_facts"] = dict(list(d["key_facts"].items())[:max(2, len(d["key_facts"]) // 2)])
            elif len(d["artifacts"]) > 1:
                d["artifacts"] = dict(list(d["artifacts"].items())[:max(1, len(d["artifacts"]) // 2)])
            elif d["constraints"]:
                d["constraints"] = d["constraints"][:max(0, len(d["constraints"]) - 1)]
            elif len(d.get("goal", "")) > 60:
                d["goal"] = d["goal"][:60]
            elif len(d.get("current_focus", "")) > 40:
                d["current_focus"] = d["current_focus"][:40]
            else:
                break
        return "[TASK_STATE] " + json.dumps(d, ensure_ascii=False, default=str)
