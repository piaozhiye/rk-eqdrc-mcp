#!/usr/bin/env python3
"""Zero-SDK MCP stdio server for RK EQ/DRC Studio.

Speaks standard MCP JSON-RPC 2.0 over stdin/stdout and forwards tool calls
to the running RK EQ/DRC Studio HTTP daemon (default http://127.0.0.1:8000).
Compatible with Claude Code, Gemini CLI, Cursor, Windsurf, Cline, Cherry Studio, etc.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

STUDIO_PORT = os.environ.get("EQDRC_STUDIO_PORT", "8000").strip() or "8000"
STUDIO_URL = os.environ.get("EQDRC_STUDIO_URL", f"http://127.0.0.1:{STUDIO_PORT}").rstrip("/")
STUDIO_TOKEN = os.environ.get("EQDRC_STUDIO_TOKEN", "").strip()
PROTOCOL_VERSION = "2024-11-05"
MAX_LINE_BYTES = 1_048_576

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "get_eqdrc_state",
        "description": "获取当前 Rockchip EQ/DRC 完整状态（采样率、模块开关、preGain、EQ10、MBDRC、Maximizer、削波安全预警及 ADB 设备状态）。调参前请先调用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "integer", "description": "声道 0 或 1，默认 0", "default": 0}
            },
        },
    },
    {
        "name": "set_module_switches",
        "description": "开启或关闭 DSP 模块开关（autogain, bass, exciter, deesser, eq10, mbdrc, agc, maximizer）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "switches": {
                    "type": "object",
                    "description": "模块名到布尔值的映射，例如 {\"eq10\": true, \"maximizer\": true}",
                }
            },
            "required": ["switches"],
        },
    },
    {
        "name": "set_pregain",
        "description": "设置前置增益 preGain（dB，范围 -24 到 +12），用于预留 Headroom 防止数字削波。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gain_db": {"type": "number", "description": "前置增益 dB"},
                "channel": {"type": "integer", "default": 0},
            },
            "required": ["gain_db"],
        },
    },
    {
        "name": "patch_eq_bands",
        "description": "批量修改 EQ10 频段（band 0..9）。后端默认开启单次 ±6dB 防炸喇叭步长限制，并实时同步刷新 PC/手机网页曲线。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "integer", "default": 0},
                "allow_large_step": {"type": "boolean", "default": False},
                "bands": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "band": {"type": "integer", "description": "频段编号 0..9"},
                            "enable": {"type": "boolean"},
                            "filter_type": {
                                "type": "string",
                                "enum": [
                                    "Parametric", "LowShelf", "HighShelf",
                                    "GeneralLP", "GeneralHP", "GeneralBP",
                                    "ButterLP", "ButterHP",
                                ],
                            },
                            "fc": {"type": "number", "description": "频率 Hz (20..20000)"},
                            "q": {"type": "number", "description": "Q 值 (0.1..20.0)"},
                            "gain": {"type": "number", "description": "增益 dB (-18..+18)"},
                        },
                        "required": ["band"],
                    },
                },
            },
            "required": ["bands"],
        },
    },
    {
        "name": "patch_mbdrc_band",
        "description": "修改多段动态压缩 MBDRC 指定频段（LOW/MED1/MED2/HIGH），自动保证阈值顺序合法。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "band_name": {"type": "string", "enum": ["LOW", "MED1", "MED2", "HIGH"]},
                "channel": {"type": "integer", "default": 0},
                "updates": {
                    "type": "object",
                    "description": "字段可含 freq_start, freq_end, gain_db, drc_enable, compress_start, expand_end, noise_threshold, max_gain, max_peak, attack_time, release_time, hold_time",
                },
            },
            "required": ["band_name", "updates"],
        },
    },
    {
        "name": "patch_maximizer",
        "description": "修改 Maximizer 限幅器（threshold < ceiling <= 0 dB, release ms）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "integer", "default": 0},
                "threshold": {"type": "number"},
                "ceiling": {"type": "number"},
                "release": {"type": "number"},
            },
        },
    },
    {
        "name": "pull_from_device",
        "description": "从已连接的 ADB 设备重新拉取 .bin 参数作为当前状态和 A/B 基线。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "set_ab_baseline",
        "description": "将当前调好的参数保存为 A/B 对比基线，便于后续盲听对比。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "push_to_device",
        "description": "将当前 2176 字节 .bin 通过 ADB 下发。Linux 原子替换，Android 备份并校验原地写入。仅 reload_status=verified 表示已捕获重载日志。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "undo_last_change",
        "description": "撤销上一步 EQ/DRC 参数修改并同步刷新网页曲线。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _http_json(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: Dict[str, str] = {}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if STUDIO_TOKEN:
        headers["X-Studio-Token"] = STUDIO_TOKEN
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        return {"ok": False, "status": exc.code, "error": body}
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "error": (
                f"无法连接 RK EQ/DRC Studio ({STUDIO_URL}): {exc.reason}\n"
                "请先启动 server.py，并确认 EQDRC_STUDIO_PORT / EQDRC_STUDIO_URL / EQDRC_STUDIO_TOKEN 配置一致。"
            ),
        }


def call_studio_tool(name: str, args: Dict[str, Any], studio_url: str = STUDIO_URL) -> Dict[str, Any]:
    if name == "get_eqdrc_state":
        ch = int(args.get("channel", 0))
        return _http_json("GET", f"{studio_url}/api/state", params={"channel": ch})
    if name == "set_module_switches":
        return _http_json("POST", f"{studio_url}/api/switches", payload={"switches": args.get("switches", {}), "source": "mcp"})
    if name == "set_pregain":
        return _http_json(
            "POST",
            f"{studio_url}/api/pregain",
            payload={"channel": int(args.get("channel", 0)), "gain_db": float(args["gain_db"]), "source": "mcp"},
        )
    if name == "patch_eq_bands":
        return _http_json(
            "POST",
            f"{studio_url}/api/eq",
            payload={
                "channel": int(args.get("channel", 0)),
                "bands": args.get("bands", []),
                "allow_large_step": bool(args.get("allow_large_step", False)),
                "source": "mcp",
            },
        )
    if name == "patch_mbdrc_band":
        return _http_json(
            "POST",
            f"{studio_url}/api/mbdrc",
            payload={
                "channel": int(args.get("channel", 0)),
                "band_name": args["band_name"],
                "updates": args.get("updates", {}),
                "source": "mcp",
            },
        )
    if name == "patch_maximizer":
        return _http_json(
            "POST",
            f"{studio_url}/api/maximizer",
            payload={
                "channel": int(args.get("channel", 0)),
                "threshold": args.get("threshold"),
                "ceiling": args.get("ceiling"),
                "release": args.get("release"),
                "source": "mcp",
            },
        )
    if name == "pull_from_device":
        return _http_json("POST", f"{studio_url}/api/adb/pull", params={"source": "mcp"})
    if name == "set_ab_baseline":
        return _http_json("POST", f"{studio_url}/api/baseline/set", params={"source": "mcp"})
    if name == "push_to_device":
        return _http_json("POST", f"{studio_url}/api/adb/push", params={"source": "mcp"})
    if name == "undo_last_change":
        return _http_json("POST", f"{studio_url}/api/undo", params={"source": "mcp"})
    return {"ok": False, "error": f"Unknown tool: {name}"}


def handle_jsonrpc(req: Any, executor=call_studio_tool) -> Optional[Dict[str, Any]]:
    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }
    if req.get("jsonrpc") != "2.0":
        return {
            "jsonrpc": "2.0",
            "id": req.get("id"),
            "error": {"code": -32600, "message": "Invalid Request: jsonrpc must be '2.0'"},
        }

    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected object"},
        }

    # Notifications have no id and expect no response
    if req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "rk-eqdrc-studio", "version": "1.1.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid tool arguments: expected object"},
            }
        try:
            res = executor(name, args)
            is_err = isinstance(res, dict) and res.get("ok") is False
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": is_err,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error calling RK EQ/DRC Studio ({STUDIO_URL}): {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    stream = sys.stdin.buffer
    while True:
        raw_line = stream.readline(MAX_LINE_BYTES + 1)
        if not raw_line:
            break
        if len(raw_line) > MAX_LINE_BYTES:
            while raw_line and not raw_line.endswith(b"\n"):
                raw_line = stream.readline(MAX_LINE_BYTES + 1)
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Request exceeds maximum allowed size"},
            }
            sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        try:
            resp = handle_jsonrpc(req)
        except Exception as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": req.get("id") if isinstance(req, dict) else None,
                "error": {"code": -32603, "message": f"Internal error: {exc}"},
            }
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
