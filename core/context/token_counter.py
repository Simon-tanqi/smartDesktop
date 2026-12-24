"""Token 计量：覆盖 content、tool_calls.arguments、tools schema 与多模态占位。

无真实 tokenizer 时使用策略配置的启发式系数（默认中文 0.9 token/字、ASCII 0.28 token/字）；
若环境安装了 tiktoken 且指定了 encoding，则优先用 tiktoken 精确计数（按文本缓存）。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Optional, Tuple

_cjk_ranges = (
    (0x4E00, 0x9FFF),   # CJK Unified Ideographs
    (0x3400, 0x4DBF),   # CJK Extension A
    (0x3040, 0x30FF),   # Hiragana / Katakana
    (0xAC00, 0xD7AF),   # Hangul
)


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    for lo, hi in _cjk_ranges:
        if lo <= o <= hi:
            return True
    return False


class TokenCounter:
    """按策略估算 token。所有方法为纯函数式（除 tiktoken 文本缓存外无状态）。"""

    def __init__(self, cjk_per_char: float = 0.9, ascii_per_char: float = 0.28,
                 per_message_overhead: float = 4, image_tokens: float = 256,
                 encoding: Optional[str] = None):
        self.cjk_per_char = float(cjk_per_char)
        self.ascii_per_char = float(ascii_per_char)
        self.per_message_overhead = float(per_message_overhead)
        self.image_tokens = float(image_tokens)
        self._encoding = None
        self._text_cache: Dict[str, int] = {}
        if encoding:
            try:
                import tiktoken  # type: ignore
                self._encoding = tiktoken.get_encoding(encoding)
            except Exception:
                self._encoding = None

    @property
    def name(self) -> str:
        return f"tiktoken:{self._encoding.name}" if self._encoding is not None else "heuristic"

    def count_text(self, text: Any) -> int:
        if not text:
            return 0
        if not isinstance(text, str):
            try:
                text = json.dumps(text, ensure_ascii=False, default=str)
            except Exception:
                text = str(text)
        cached = self._text_cache.get(text)
        if cached is not None:
            return cached
        if self._encoding is not None:
            n = len(self._encoding.encode(text, disallowed_special=()))
        else:
            cjk = sum(1 for ch in text if _is_cjk(ch))
            other = len(text) - cjk
            n = max(1, int(round(cjk * self.cjk_per_char + other * self.ascii_per_char)))
        if len(self._text_cache) < 512:
            self._text_cache[text] = n
        return n

    def count_content(self, content: Any) -> int:
        """统计 message.content；兼容 str 与多模态 list。"""
        if content is None:
            return 0
        if isinstance(content, str):
            return self.count_text(content)
        if isinstance(content, list):
            total = 0
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        total += self.count_text(part.get("text", ""))
                    else:
                        total += int(self.image_tokens)
                else:
                    total += self.count_text(part)
            return total
        return self.count_text(content)

    def count_tool_call(self, tc: Any) -> int:
        """统计单个 tool_call：函数名 + arguments（字符串或对象）。"""
        if not isinstance(tc, dict):
            return self.count_text(tc)
        fn = tc.get("function") or {}
        if not isinstance(fn, dict):
            fn = {}
        name = fn.get("name", "") or ""
        args = fn.get("arguments", "")
        if isinstance(args, str):
            args_text = args
        else:
            try:
                args_text = json.dumps(args, ensure_ascii=False, default=str)
            except Exception:
                args_text = str(args)
        return self.count_text(name) + self.count_text(args_text) + int(self.per_message_overhead)

    def count_message(self, message: Dict[str, Any]) -> int:
        if not isinstance(message, dict):
            return self.count_text(message)
        n = int(self.per_message_overhead)
        n += self.count_content(message.get("content"))
        tcs = message.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                n += self.count_tool_call(tc)
        return n

    def count_messages(self, messages: Iterable[Dict[str, Any]]) -> int:
        return sum(self.count_message(m) for m in (messages or []))

    def count_messages_split(self, messages: Iterable[Dict[str, Any]]) -> Tuple[int, int, int]:
        """返回 (total, system_tokens, history_tokens)；history 为非 system 消息。"""
        system = 0
        history = 0
        for m in (messages or []):
            n = self.count_message(m)
            if isinstance(m, dict) and m.get("role") == "system":
                system += n
            else:
                history += n
        return system + history, system, history

    def count_tools(self, tools_param: Any) -> int:
        """统计 tools schema（OpenAI function 列表）的 token；空则 0。"""
        if not tools_param:
            return 0
        try:
            raw = json.dumps(tools_param, ensure_ascii=False, default=str)
        except Exception:
            raw = str(tools_param)
        return self.count_text(raw)


def make_counter(policy=None, encoding: Optional[str] = None) -> TokenCounter:
    """按策略构造 TokenCounter。"""
    est = {}
    if policy is not None and getattr(policy, "estimator", None):
        est = policy.estimator
    return TokenCounter(
        cjk_per_char=float(est.get("cjk_per_char", 0.9)),
        ascii_per_char=float(est.get("ascii_per_char", 0.28)),
        per_message_overhead=float(est.get("per_message_overhead", 4)),
        image_tokens=float(est.get("image_tokens", 256)),
        encoding=encoding,
    )


class TokenCalibrator:
    """按模型维护 实际/估算 的校准系数（EMA），供后续接入 API usage 回灌使用。"""

    def __init__(self, alpha: float = 0.3):
        self.alpha = float(alpha)
        self._ratios: Dict[str, float] = {}

    def observe(self, model_key: str, estimated_prompt_tokens: int, actual_prompt_tokens: int) -> Optional[float]:
        if not model_key or estimated_prompt_tokens <= 0 or actual_prompt_tokens <= 0:
            return None
        ratio = float(actual_prompt_tokens) / float(estimated_prompt_tokens)
        old = self._ratios.get(model_key)
        if old is None:
            self._ratios[model_key] = ratio
        else:
            self._ratios[model_key] = old + self.alpha * (ratio - old)
        return self._ratios[model_key]

    def factor(self, model_key: str) -> float:
        return float(self._ratios.get(model_key, 1.0))

    def calibrated(self, model_key: str, estimated_prompt_tokens: int) -> int:
        return int(round(estimated_prompt_tokens * self.factor(model_key)))
