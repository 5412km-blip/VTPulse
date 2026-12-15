"""輕量級 MCP (Model Context Protocol) JSON-RPC 2.0 連線測試客戶端（零額外依賴，支援 HTTP 與 Stdio）"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


MCP_PROTOCOL_VERSION = "2024-11-05"


@dataclass
class McpTestResult:
    ok: bool
    message: str
    server_name: str = ""
    server_version: str = ""
    tools: List[str] = field(default_factory=list)
    latency_ms: int = 0


def _no_win_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _extract_jsonrpc_from_sse_or_json(raw_text: str) -> Optional[Dict[str, Any]]:
    """相容標準 application/json 回應與 text/event-stream (SSE) data: {...} 回應"""
    txt = (raw_text or "").strip()
    if not txt:
        return None
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    for line in txt.splitlines():
        ln = line.strip()
        if ln.startswith("data:"):
            payload = ln[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
                if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                    return obj
            except Exception:
                continue
    return None


def _post_http_jsonrpc(
    url: str,
    payload: Dict[str, Any],
    timeout_sec: float = 6.0,
    session_id: str = "",
) -> tuple[Optional[Dict[str, Any]], str]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        new_sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id") or session_id
        raw = resp.read().decode("utf-8", errors="ignore")
        return _extract_jsonrpc_from_sse_or_json(raw), new_sid


def test_mcp_http_connection(url: str, timeout_sec: float = 6.0) -> McpTestResult:
    """透過 Streamable HTTP / JSON-RPC POST 測試遠端或本機 MCP Server 連線與工具列表"""
    target = (url or "").strip()
    if not target:
        return McpTestResult(ok=False, message="請先輸入 MCP Server 網址（例：http://127.0.0.1:8000/mcp）。")
    if not (target.startswith("http://") or target.startswith("https://")):
        return McpTestResult(ok=False, message="HTTP 模式網址必須以 http:// 或 https:// 開頭。")
    if os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1":
        from llm_client import is_strict_loopback_url
        if not is_strict_loopback_url(target):
            return McpTestResult(
                ok=False,
                message=f"🔒 目前已啟用「僅本機模式」，已攔截非本機 MCP 端點連線：{target}",
            )

    t0 = time.perf_counter()
    try:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "vtuber-clipper", "version": "1.0"},
            },
        }
        init_resp, sid = _post_http_jsonrpc(target, init_req, timeout_sec=timeout_sec)
        if not init_resp:
            return McpTestResult(ok=False, message="伺服器已回應，但回傳內容非標準 MCP JSON-RPC 格式。")
        if "error" in init_resp:
            err = init_resp["error"]
            return McpTestResult(ok=False, message=f"MCP initialize 拒絕：{err.get('message', err)}")

        result = init_resp.get("result") or {}
        s_info = result.get("serverInfo") or {}
        s_name = str(s_info.get("name") or "MCP Server")
        s_ver = str(s_info.get("version") or "")

        # 嘗試取得 tools/list（部分精簡 server 若不支援仍視為連線成功）
        tools: List[str] = []
        try:
            list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
            list_resp, _ = _post_http_jsonrpc(target, list_req, timeout_sec=timeout_sec, session_id=sid)
            if list_resp and isinstance(list_resp.get("result"), dict):
                for t in list_resp["result"].get("tools") or []:
                    if isinstance(t, dict) and t.get("name"):
                        tools.append(str(t["name"]))
        except Exception:
            pass

        ms = int((time.perf_counter() - t0) * 1000)
        ver_part = f" v{s_ver}" if s_ver else ""
        return McpTestResult(
            ok=True,
            message=f"連線成功：{s_name}{ver_part}（偵測到 {len(tools)} 個工具，{ms}ms）",
            server_name=s_name,
            server_version=s_ver,
            tools=tools,
            latency_ms=ms,
        )
    except urllib.error.HTTPError as exc:
        return McpTestResult(ok=False, message=f"HTTP 錯誤 {exc.code}：{exc.reason}")
    except urllib.error.URLError as exc:
        return McpTestResult(ok=False, message=f"無法連線至 {target}（{exc.reason}），請確認 MCP Server 已啟動。")
    except Exception as exc:
        return McpTestResult(ok=False, message=f"連線測試失敗：{exc}")


def test_mcp_stdio_connection(command_line: str, timeout_sec: float = 8.0) -> McpTestResult:
    """透過 Stdio 子進程測試本機 MCP Server（JSON-RPC 2.0 逐行收發 initialize + tools/list）"""
    cmd_str = (command_line or "").strip()
    if not cmd_str:
        return McpTestResult(ok=False, message="請先輸入本機 MCP Server 啟動指令（例：python resolve_mcp.py）。")

    try:
        raw_args = shlex.split(cmd_str, posix=(os.name != "nt"))
        args = [a[1:-1] if (len(a) >= 2 and a[0] == a[-1] and a[0] in ('"', "'")) else a for a in raw_args]
    except ValueError as exc:
        return McpTestResult(ok=False, message=f"指令格式解析失敗：{exc}")
    if not args:
        return McpTestResult(ok=False, message="指令不可空白。")

    t0 = time.perf_counter()
    proc: Optional[subprocess.Popen[str]] = None
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="ignore",
            **_no_win_kwargs(),
        )
        assert proc.stdin is not None and proc.stdout is not None

        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "vtuber-clipper", "version": "1.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()

        def _read_resp_with_timeout(expect_id: int, deadline: float) -> Optional[Dict[str, Any]]:
            assert proc is not None and proc.stdout is not None
            import threading

            box: List[Optional[Dict[str, Any]]] = [None]

            def _reader() -> None:
                while time.perf_counter() < deadline:
                    line = proc.stdout.readline()  # type: ignore[union-attr]
                    if not line:
                        break
                    ln = line.strip()
                    if not ln.startswith("{"):
                        continue
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict) and obj.get("id") == expect_id:
                            box[0] = obj
                            return
                    except Exception:
                        continue

            th = threading.Thread(target=_reader, daemon=True)
            th.start()
            th.join(max(0.1, deadline - time.perf_counter()))
            return box[0]

        deadline = time.perf_counter() + timeout_sec
        init_resp = _read_resp_with_timeout(1, deadline)
        if not init_resp:
            err_tail = ""
            if proc.poll() is not None and proc.stderr is not None:
                err_tail = (proc.stderr.read() or "").strip()[:160]
            return McpTestResult(
                ok=False,
                message=f"等待 MCP Server 回應逾時（{timeout_sec:.0f}s）。" + (f" 錯誤輸出：{err_tail}" if err_tail else ""),
            )
        if "error" in init_resp:
            err = init_resp["error"]
            return McpTestResult(ok=False, message=f"MCP initialize 拒絕：{err.get('message', err)}")

        result = init_resp.get("result") or {}
        s_info = result.get("serverInfo") or {}
        s_name = str(s_info.get("name") or "Stdio MCP Server")
        s_ver = str(s_info.get("version") or "")

        # 送出 initialized 通知與 tools/list
        tools: List[str] = []
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
            proc.stdin.flush()
            list_resp = _read_resp_with_timeout(2, min(deadline, time.perf_counter() + 3.0))
            if list_resp and isinstance(list_resp.get("result"), dict):
                for t in list_resp["result"].get("tools") or []:
                    if isinstance(t, dict) and t.get("name"):
                        tools.append(str(t["name"]))
        except Exception:
            pass

        ms = int((time.perf_counter() - t0) * 1000)
        ver_part = f" v{s_ver}" if s_ver else ""
        return McpTestResult(
            ok=True,
            message=f"連線成功：{s_name}{ver_part}（偵測到 {len(tools)} 個工具，{ms}ms）",
            server_name=s_name,
            server_version=s_ver,
            tools=tools,
            latency_ms=ms,
        )
    except FileNotFoundError:
        return McpTestResult(ok=False, message=f"找不到可執行檔：{args[0]}，請確認指令與路徑正確。")
    except Exception as exc:
        return McpTestResult(ok=False, message=f"Stdio MCP 啟動失敗：{exc}")
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def test_mcp_connection(transport: str, endpoint: str, timeout_sec: float = 6.0) -> McpTestResult:
    """依傳輸模式（'http' | 'stdio'）測試 MCP Server 連線"""
    mode = (transport or "http").strip().lower()
    if mode == "stdio":
        return test_mcp_stdio_connection(endpoint, timeout_sec=max(timeout_sec, 8.0))
    return test_mcp_http_connection(endpoint, timeout_sec=timeout_sec)
