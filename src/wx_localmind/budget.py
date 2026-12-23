"""把 MCP 工具输出控制在字符上限内，并保证被裁掉的内容可以续读。"""

from __future__ import annotations

from typing import Any, Callable

Renderer = Callable[[dict[str, Any]], str]

# 单条记录渲染后至少约 20 字符，据此限制候选条数，避免为了测长度而渲染整个大结果
_MIN_CHARS_PER_ITEM = 20


def _with_warning(meta: dict[str, Any], message: str, **extra: Any) -> dict[str, Any]:
    warning = {"code": "OUTPUT_TRUNCATED", "message": message}
    return {**meta, **extra, "truncated": True, "warnings": [*meta.get("warnings", []), warning]}


def _shorten_text(msg: dict[str, Any], keep_chars: int) -> dict[str, Any]:
    text = msg.get("text") or ""
    if len(text) <= keep_chars:
        return msg
    return {**msg, "text": f"{text[:keep_chars]}…[消息过长已截断，原文 {len(text)} 字]"}


def _largest_fit(total: int, max_chars: int, build: Callable[[int], str]) -> str | None:
    """二分查找能放进上限的最大条数，返回对应文本；一条都放不下时返回 None。"""
    best: str | None = None
    low, high = 1, min(total, max(1, max_chars // _MIN_CHARS_PER_ITEM))
    while low <= high:
        mid = (low + high) // 2
        text = build(mid)
        if len(text) <= max_chars:
            best = text
            low = mid + 1
        else:
            high = mid - 1
    return best


def _new_messages(chat: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in chat["messages"] if not m.get("is_context_buffer")]


def fit_fetch_output(res: dict[str, Any], render: Renderer, max_chars: int) -> str:
    """裁剪 fetch 结果。

    增量模式从旧到新保留，续读用 `next_after_msg_id`；时间窗模式从新到旧保留，续读用
    `next_before_msg_id`。两者都按 msg_id 排序裁剪，所以续读不会漏消息，也不会停在原地。
    """
    chats = res["chats"]
    total = sum(len(_new_messages(c)) for c in chats)
    if total <= max_chars // _MIN_CHARS_PER_ITEM:
        text = render(res)
        if len(text) <= max_chars or total == 0:
            return text

    meta = res["meta"]
    incremental = meta.get("query_mode") == "incremental_cursor"
    cursor_key = "next_after_msg_id" if incremental else "next_before_msg_id"
    # 有会话被 limit_per_chat 截断时，续读会从 bound 开始，越过它的消息下次还会返回，这次不重复给
    bound = meta[cursor_key] if any(c["has_more"] for c in chats) else None
    ordered = sorted(
        (
            m
            for c in chats
            for m in _new_messages(c)
            if bound is None or (m["msg_id"] <= bound if incremental else m["msg_id"] >= bound)
        ),
        key=lambda m: m["msg_id"],
        reverse=not incremental,
    )

    def build(count: int, minimal: bool = False) -> str:
        kept_ids = {m["msg_id"] for m in ordered[:count]}
        out_chats: list[dict[str, Any]] = []
        omitted = 0
        for chat in chats:
            new = _new_messages(chat)
            kept = [m for m in new if m["msg_id"] in kept_ids]
            if new and not kept:
                omitted += 1
                continue
            cut = len(kept) < len(new)
            # 时间窗模式裁掉的是较早的消息，原上下文缓冲已不相邻，一并去掉
            keep_buffer = not minimal and (incremental or not cut)
            buffer = [m for m in chat["messages"] if m.get("is_context_buffer")] if keep_buffer else []
            if minimal:
                kept = [_shorten_text(m, max_chars // 4) for m in kept]
            out = {**chat, "messages": buffer + kept, "context_buffer_count": len(buffer)}
            if cut:
                ids = [m["msg_id"] for m in kept]
                out.update(
                    chat_min_msg_id=min(ids),
                    chat_latest_msg_id=max(ids),
                    new_message_count=len(kept),
                    has_more=True,
                )
            out_chats.append(out)

        cursor = ordered[count - 1]["msg_id"] if count < len(ordered) else meta[cursor_key]
        if cursor is None:
            hint = "调大 max_chars 可查看完整内容"
        elif incremental:
            hint = f"把 after_msg_id 设为 {cursor}（next_after_msg_id）继续读取后面的消息"
        else:
            hint = f"其他参数不变，把 before_msg_id 设为 {cursor}（next_before_msg_id）继续读取更早的消息"
        extra = {"omitted_chat_count": omitted, cursor_key: cursor}
        message = f"输出超过 {max_chars} 字符，已裁剪，另有 {omitted} 个会话未显示。{hint}。"
        return render({**res, "meta": _with_warning(meta, message, **extra), "chats": out_chats})

    fitted = _largest_fit(len(ordered), max_chars, build)
    return fitted if fitted is not None else build(1, minimal=True)


def fit_list_output(
    res: dict[str, Any],
    keys: tuple[str, ...],
    render: Renderer,
    max_chars: int,
    hint: str,
) -> str:
    """裁剪会话列表或检索结果，保留排在最前面的条目。`keys` 是内容相同、需要同步裁剪的字段。"""
    items = res[keys[0]]
    if len(items) <= max_chars // _MIN_CHARS_PER_ITEM:
        text = render(res)
        if len(text) <= max_chars or not items:
            return text

    def build(count: int, minimal: bool = False) -> str:
        kept = items[:count]
        if minimal:
            kept = [
                {**i, "matched_message": _shorten_text(i["matched_message"], max_chars // 4), "context_before": [], "context_after": []}
                if "matched_message" in i
                else i
                for i in kept
            ]
        message = f"输出超过 {max_chars} 字符，只显示前 {count} 条，共 {len(items)} 条。{hint}。"
        meta = _with_warning(res["meta"], message, returned_count=count, omitted_count=len(items) - count)
        return render({**res, "meta": meta, **{k: kept for k in keys}})

    fitted = _largest_fit(len(items), max_chars, build)
    return fitted if fitted is not None else build(1, minimal=True)
