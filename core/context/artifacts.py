"""ArtifactStore：被上下文压缩掉的大工具结果原文仓库。

- 存放路径：<DATA_DIR>/data/artifacts/<session_id>/<artifact_id>.json
- artifact_id 由 session_id + tool_call_id + 内容哈希确定性生成（幂等，重放不会重复写）
- 写入采用 临时文件 + os.replace 原子替换
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ARTIFACT_RE = re.compile(r"^art_[A-Za-z0-9]{8,32}$")


def _default_root() -> Path:
    try:
        from config.settings import DATA_DIR
        base = Path(DATA_DIR)
    except Exception:
        base = Path(os.environ.get("APPDATA", os.path.expanduser("~"))) / "smartDesktop"
    return base / "data" / "artifacts"


class ArtifactStore:
    def __init__(self, root: Optional[str] = None):
        self.root = Path(root) if root else _default_root()

    def _session_dir(self, session_id: str) -> Path:
        sid = str(session_id or "")
        if not _SESSION_RE.fullmatch(sid):
            sid = "default"
        d = self.root / sid
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def make_id(session_id: str, tool_call_id: str, content: str) -> str:
        raw = f"{session_id}|{tool_call_id}|{content}".encode("utf-8", "ignore")
        return "art_" + hashlib.sha1(raw).hexdigest()[:16]

    def save(self, content: Any, *, session_id: str = "", tool_name: str = "",
             tool_call_id: str = "", artifact_id: Optional[str] = None) -> str:
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False, default=str)
        aid = artifact_id or self.make_id(session_id, tool_call_id, content)
        if not _ARTIFACT_RE.fullmatch(aid):
            raise ValueError(f"invalid artifact_id: {aid!r}")
        path = self._session_dir(session_id) / f"{aid}.json"
        if path.exists():
            return aid
        record = {
            "artifact_id": aid,
            "session_id": session_id,
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "size_chars": len(content),
            "sha256": hashlib.sha256(content.encode("utf-8", "ignore")).hexdigest(),
            "content": content,
        }
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False, default=str)
            os.replace(tmp, path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        return aid

    def load(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        aid = str(artifact_id or "")
        if not _ARTIFACT_RE.fullmatch(aid):
            return None
        try:
            if not self.root.exists():
                return None
            for p in self.root.glob(f"*/{aid}.json"):
                try:
                    return json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
        except Exception:
            return None
        return None
