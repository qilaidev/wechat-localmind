"""Zero-dependency Model Context Protocol (MCP) Stdio Server for WeChat-LocalMind."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from . import config as config_module
from .budget import fit_fetch_output, fit_list_output
from .config import AppConfig
from .constants import (
    DEFAULT_FETCH_LIMIT,
    DEFAULT_MCP_MAX_CHARS,
    MAX_MCP_MAX_CHARS,
    MIN_MCP_MAX_CHARS,
    VALID_CHAT_TYPES,
)
from .db import QueryEngine
from .errors import UsageError, WXLocalMindError
from .formatter import (
    format_chats_markdown,
    format_fetch_markdown,
    format_groups_markdown,
    format_json_output,
    format_search_markdown,
)
from .media import MediaExporter
from .snapshot import SnapshotManager

READONLY_TOOL_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

MAX_CHARS_SCHEMA: dict[str, Any] = {
    "type": "integer",
    "description": (
        f"Max characters returned by this call (default {DEFAULT_MCP_MAX_CHARS}, "
        f"range {MIN_MCP_MAX_CHARS}-{MAX_MCP_MAX_CHARS}). When the result is cut, meta.truncated is true and an "
        "OUTPUT_TRUNCATED warning explains how to continue."
    ),
    "default": DEFAULT_MCP_MAX_CHARS,
}

MCP_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "wechat_list_chats",
        "description": (
            "List accessible macOS/Windows WeChat chat sessions across 1-on-1 direct chats (wxid_* / custom aliases / filehelper), "
            "group chats (@chatroom / @im.chatroom), and official accounts (gh_*), including chat_id, chat_name, "
            "chat_type, latest_msg_id cursor, 24h message count, and member count."
        ),
        "annotations": dict(READONLY_TOOL_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_type": {
                    "type": "string",
                    "enum": list(VALID_CHAT_TYPES),
                    "description": "Filter by session type: 'all' (default), 'direct', 'group', or 'official'.",
                    "default": "all",
                },
                "keyword": {
                    "type": "string",
                    "description": "Optional case-insensitive keyword filter for chat name, wxid, or alias.",
                },
                "include_blocked": {
                    "type": "boolean",
                    "description": "Whether to include chats blocked by current scope or blacklist/whitelist policy.",
                    "default": False,
                },
                "format": {
                    "type": "string",
                    "enum": ["json", "markdown"],
                    "default": "json",
                },
                "max_chars": dict(MAX_CHARS_SCHEMA),
                "fresh": {
                    "type": "boolean",
                    "description": "Force immediate SQLCipher decryption and SQLite snapshot refresh.",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "wechat_list_groups",
        "description": (
            "List accessible macOS/Windows WeChat group chats (@chatroom / @im.chatroom), including chat_id, "
            "group_name, latest_msg_id cursor, 24h message count, and member count."
        ),
        "annotations": dict(READONLY_TOOL_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "Optional case-insensitive keyword filter for group name.",
                },
                "include_blocked": {
                    "type": "boolean",
                    "description": "Whether to include groups blocked by blacklist/whitelist policy.",
                    "default": False,
                },
                "format": {
                    "type": "string",
                    "enum": ["json", "markdown"],
                    "default": "json",
                },
                "max_chars": dict(MAX_CHARS_SCHEMA),
                "fresh": {
                    "type": "boolean",
                    "description": "Force immediate SQLCipher decryption and SQLite snapshot refresh.",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "wechat_fetch_messages",
        "description": (
            "Fetch cleaned WeChat messages across 1-on-1 direct chats, group chats, or official accounts by "
            "incremental cursor (after_msg_id) or time window (since). Automatically resolves 4-tier real names "
            "(remark > group nick > nick > wxid), @mentions, 150-char <refermsg> reply chains, filters out revoked "
            "messages, and prepends context buffer messages."
        ),
        "annotations": dict(READONLY_TOOL_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Array of WeChat chat_ids (wxid_*, alias, @chatroom, gh_*, filehelper) "
                        "or ['ALL_ALLOWED'] / ['ALL_DIRECT'] / ['ALL_GROUPS'] / ['ALL_OFFICIAL']."
                    ),
                },
                "chat_type": {
                    "type": "string",
                    "enum": list(VALID_CHAT_TYPES),
                    "description": "Optional session type filter ('all', 'direct', 'group', 'official').",
                    "default": "all",
                },
                "after_msg_id": {
                    "type": "integer",
                    "description": "Global monotonic message cursor. Fetches only messages with msg_id > after_msg_id. "
                    "To continue without gaps, pass meta.next_after_msg_id from the previous response.",
                },
                "before_msg_id": {
                    "type": "integer",
                    "description": (
                        "Fetches only messages with msg_id < before_msg_id. To page back through a truncated time "
                        "window, repeat the call with meta.next_before_msg_id."
                    ),
                },
                "since": {
                    "type": "string",
                    "description": "Relative duration (e.g. '12h', '24h', '7d') or ISO-8601 timestamp when after_msg_id is not set.",
                    "default": "24h",
                },
                "until": {
                    "type": "string",
                    "description": "Optional upper bound ISO-8601 timestamp.",
                },
                "context_buffer": {
                    "type": "integer",
                    "description": "Number of preceding history messages to include as context buffer (default 10).",
                    "default": 10,
                },
                "limit_per_chat": {
                    "type": "integer",
                    "description": "Max messages per chat session (default 500, max 3000).",
                    "default": 500,
                },
                "fold_noise": {
                    "type": "boolean",
                    "description": "Fold consecutive short acknowledgment messages ('收到', 'OK', '+1') in markdown mode.",
                    "default": True,
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "json"],
                    "default": "markdown",
                },
                "max_chars": dict(MAX_CHARS_SCHEMA),
                "fresh": {
                    "type": "boolean",
                    "description": "Force immediate SQLCipher decryption and SQLite snapshot refresh.",
                    "default": False,
                },
            },
            "required": ["chat_ids"],
        },
    },
    {
        "name": "wechat_search_messages",
        "description": (
            "Search keyword across allowed WeChat 1-on-1 direct chats, group chats, and official accounts "
            "(including zstd-compressed XML messages) and return matching messages with surrounding context."
        ),
        "annotations": dict(READONLY_TOOL_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Space-separated keywords, all of which must match; wrap an exact phrase in double quotes. Searches message text and attachment titles.",
                },
                "chat_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of chat_ids or ['ALL_ALLOWED'] / ['ALL_DIRECT'] / ['ALL_GROUPS'].",
                },
                "chat_type": {
                    "type": "string",
                    "enum": list(VALID_CHAT_TYPES),
                    "description": "Optional session type filter ('all', 'direct', 'group', 'official').",
                    "default": "all",
                },
                "since": {
                    "type": "string",
                    "description": "Optional time window filter (e.g. '30d', '7d').",
                },
                "context": {
                    "type": "integer",
                    "description": "Number of before/after context messages per match (default 3).",
                    "default": 3,
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "json"],
                    "default": "markdown",
                },
                "max_chars": dict(MAX_CHARS_SCHEMA),
                "fresh": {
                    "type": "boolean",
                    "description": "Force immediate SQLCipher decryption and SQLite snapshot refresh.",
                    "default": False,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "wechat_export_media",
        "description": (
            "Safely export local WeChat media attachments from allowed chats (automatically decoding .dat XOR / "
            "V1-V2 AES+XOR images to .jpg/.png, voice .silk/.aud, documents .pdf/.xlsx) by msg_id."
        ),
        "annotations": dict(READONLY_TOOL_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "msg_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "List of target message msg_ids to export.",
                },
                "fresh": {
                    "type": "boolean",
                    "description": "Force immediate SQLCipher decryption and SQLite snapshot refresh.",
                    "default": False,
                },
            },
            "required": ["msg_ids"],
        },
    },
]

LIST_HINT = "用 keyword 或 chat_type 缩小范围，或调大 max_chars"
SEARCH_HINT = "用 since、chat_ids 或更具体的关键词缩小范围，或调小 context、调大 max_chars"

VALID_MCP_TOOL_NAMES = frozenset(t["name"] for t in MCP_TOOLS_SCHEMA)


def _execute_mcp_tool(
    name: str,
    arguments: dict[str, Any],
    config_path: Path | None = None,
) -> tuple[str, bool]:
    if name not in VALID_MCP_TOOL_NAMES:
        return json.dumps({"error": f"Unknown tool: {name}"}, ensure_ascii=False), True
    if not isinstance(arguments, dict):
        raise UsageError("MCP tool `arguments` must be a JSON object.")

    cfg = AppConfig.load(config_path)
    snap_mgr = SnapshotManager(cfg)
    fresh = bool(arguments.get("fresh", False))
    max_chars = max(
        MIN_MCP_MAX_CHARS, min(int(arguments.get("max_chars") or DEFAULT_MCP_MAX_CHARS), MAX_MCP_MAX_CHARS)
    )
    snap = snap_mgr.ensure_snapshot(force_fresh=fresh)

    if name == "wechat_list_chats":
        with QueryEngine(cfg, snap) as engine:
            res = engine.list_chats(
                keyword=arguments.get("keyword"),
                include_blocked=bool(arguments.get("include_blocked", False)),
                chat_type=str(arguments.get("chat_type", "all")),
            )
        fmt = arguments.get("format", "json")
        render = format_chats_markdown if fmt in ("md", "markdown") else format_json_output
        return fit_list_output(res, ("chats",), render, max_chars, LIST_HINT), False

    if name == "wechat_list_groups":
        with QueryEngine(cfg, snap) as engine:
            res = engine.list_groups(
                keyword=arguments.get("keyword"),
                include_blocked=bool(arguments.get("include_blocked", False)),
            )
        fmt = arguments.get("format", "json")
        render = format_groups_markdown if fmt in ("md", "markdown") else format_json_output
        return fit_list_output(res, ("chats", "groups"), render, max_chars, LIST_HINT), False

    if name == "wechat_fetch_messages":
        chat_ids = arguments.get("chat_ids") or ["ALL_ALLOWED"]
        if isinstance(chat_ids, str):
            chat_ids = [c.strip() for c in chat_ids.split(",") if c.strip()]
        with QueryEngine(cfg, snap) as engine:
            res = engine.fetch_messages(
                chat_ids=chat_ids,
                after_msg_id=arguments.get("after_msg_id"),
                before_msg_id=arguments.get("before_msg_id"),
                since_str=arguments.get("since"),
                until_str=arguments.get("until"),
                context_buffer_count=arguments.get("context_buffer"),
                limit_per_chat=int(arguments.get("limit_per_chat", DEFAULT_FETCH_LIMIT)),
                chat_type=str(arguments.get("chat_type", "all")),
            )
        fmt = arguments.get("format", "markdown")
        if fmt == "json":
            return fit_fetch_output(res, format_json_output, max_chars), False
        fold = bool(arguments.get("fold_noise", cfg.cleaning.fold_noise_markdown))

        def render_fetch(data: dict[str, Any]) -> str:
            return format_fetch_markdown(
                data,
                fold_noise=fold,
                long_audio_threshold_sec=cfg.cleaning.long_audio_threshold_sec,
            )

        return fit_fetch_output(res, render_fetch, max_chars), False

    if name == "wechat_search_messages":
        chat_ids = arguments.get("chat_ids")
        if isinstance(chat_ids, str):
            chat_ids = [c.strip() for c in chat_ids.split(",") if c.strip()]
        with QueryEngine(cfg, snap) as engine:
            res = engine.search_messages(
                query=str(arguments.get("query", "")),
                chat_ids=chat_ids,
                since_str=arguments.get("since"),
                context_window=int(arguments.get("context", 3)),
                limit=int(arguments.get("limit", 50)),
                chat_type=str(arguments.get("chat_type", "all")),
            )
        fmt = arguments.get("format", "markdown")
        if fmt == "json":
            return fit_list_output(res, ("matches",), format_json_output, max_chars, SEARCH_HINT), False

        def render_search(data: dict[str, Any]) -> str:
            return format_search_markdown(
                data,
                long_audio_threshold_sec=cfg.cleaning.long_audio_threshold_sec,
            )

        return fit_list_output(res, ("matches",), render_search, max_chars, SEARCH_HINT), False

    if name == "wechat_export_media":
        raw_ids = arguments.get("msg_ids") or []
        msg_ids = [int(x) for x in raw_ids]
        exporter = MediaExporter(cfg, snap)
        res = exporter.export_media_by_msg_ids(msg_ids)
        return format_json_output(res), False

    return json.dumps({"error": f"Unknown tool: {name}"}, ensure_ascii=False), True


def _dispatch_single_rpc(req: Any, config_path: Path | None) -> dict[str, Any] | None:
    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }

    req_id = req.get("id")
    method = req.get("method", "")
    raw_params = req.get("params")

    if req_id is None:
        return None

    if not isinstance(method, str) or not method:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32600, "message": "Invalid Request: missing method string"},
        }

    if raw_params is not None and not isinstance(raw_params, dict):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
        }
    params = raw_params or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "wechat-localmind",
                    "version": __version__,
                },
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": MCP_TOOLS_SCHEMA},
        }
    if method == "tools/call":
        tool_name = str(params.get("name", ""))
        tool_args = params.get("arguments")
        if tool_args is None:
            tool_args = {}
        try:
            text_out, is_err = _execute_mcp_tool(tool_name, tool_args, config_path)
        except WXLocalMindError as exc:
            err_payload = {
                "error_code": exc.error_code,
                "exit_code": exc.exit_code,
                "message": exc.message,
            }
            text_out = json.dumps(err_payload, ensure_ascii=False, indent=2)
            is_err = True
        except Exception as exc:
            text_out = json.dumps({"error": str(exc)}, ensure_ascii=False)
            is_err = True

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text_out}],
                "isError": is_err,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _pin_config_path(config_path: Path | None) -> Path | None:
    """默认位置的配置出现过，就固定用它：之后被删除或改名时报错，不会放宽成默认的全量范围。"""
    if config_path is None and os.path.exists(config_module.DEFAULT_CONFIG_PATH):
        return config_module.DEFAULT_CONFIG_PATH
    return config_path


def run_mcp_stdio_server(config_path: Path | None = None) -> int:
    """Run JSON-RPC 2.0 MCP Server over stdin/stdout."""
    # 启动时就校验配置，路径写错应立即失败，而不是等到首次调用工具
    config_path = _pin_config_path(config_path)
    AppConfig.load(config_path)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        config_path = _pin_config_path(config_path)
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue

        if isinstance(parsed, list):
            if not parsed:
                out_payload: Any = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request: empty batch"},
                }
            else:
                batch_resps = [
                    r for r in (_dispatch_single_rpc(item, config_path) for item in parsed) if r is not None
                ]
                if not batch_resps:
                    continue
                out_payload = batch_resps
        else:
            resp = _dispatch_single_rpc(parsed, config_path)
            if resp is None:
                continue
            out_payload = resp

        sys.stdout.write(json.dumps(out_payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    return 0
