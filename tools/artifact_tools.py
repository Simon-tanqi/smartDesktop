"""上下文预算工具：分页读取被压缩的大工具结果原文（ArtifactStore）。"""
import json

from . import register_tool


@register_tool(timeout=15)
def read_artifact(artifact_id: str, offset: int = 0, limit: int = 50) -> str:
    """分页读取被上下文压缩的大工具结果原文。

    Args:
        artifact_id: 工具结果信封中的 artifact_id（形如 art_xxxxxxxxxxxxxxxx）
        offset: 起始条目/行偏移（默认 0）
        limit: 每页条数或行数（默认 50，上限 200）

    Returns:
        JSON：success、artifact_id、tool、offset、next_offset、truncated、total_items、
        page（结构化结果优先按 data 列表分页；普通文本按行分页）、meta（小字段）。
    """
    from core.context.artifacts import ArtifactStore

    try:
        aid = str(artifact_id or "").strip()
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 50), 200))
        rec = ArtifactStore().load(aid)
        if not rec:
            return json.dumps({
                "success": False,
                "message": f"artifact 不存在或已过期: {aid}",
            }, ensure_ascii=False)
        raw = rec.get("content", "") or ""
        tool_name = rec.get("tool_name", "")
        data = None
        try:
            data = json.loads(raw)
        except Exception:
            data = None

        if isinstance(data, dict) and isinstance(data.get("data"), list):
            rows = data["data"]
            page = rows[off:off + lim]
            nxt = off + lim if off + lim < len(rows) else None
            meta = {}
            _meta_keys = {"columns", "warnings", "next_cursor", "header_row", "header_auto_detected",
                          "total_rows", "rows_returned", "summary", "truncated", "offset", "success",
                          "message", "file_path", "output_file"}
            for k, v in data.items():
                if k == "data":
                    continue
                if k in _meta_keys or isinstance(v, (str, int, float, bool)) or v is None:
                    meta[k] = v
            out = {
                "success": True,
                "artifact_id": aid,
                "tool": tool_name,
                "offset": off,
                "limit": lim,
                "total_items": len(rows),
                "next_offset": nxt,
                "truncated": nxt is not None,
                "page": page,
                "meta": meta,
            }
            return json.dumps(out, ensure_ascii=False, default=str)

        lines = raw.splitlines() or [raw]
        page = lines[off:off + lim]
        nxt = off + lim if off + lim < len(lines) else None
        out = {
            "success": True,
            "artifact_id": aid,
            "tool": tool_name,
            "offset": off,
            "limit": lim,
            "total_items": len(lines),
            "next_offset": nxt,
            "truncated": nxt is not None,
            "page": "\n".join(page),
        }
        return json.dumps(out, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "message": f"读取 artifact 失败: {e}"}, ensure_ascii=False)
