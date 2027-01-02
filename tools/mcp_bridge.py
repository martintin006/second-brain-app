"""Lightweight stdio JSON-RPC 2.0 client (MCP-Lite Bridge).

Loads external local tools defined in ``tools_config.json`` and registers them
in ``tools.registry`` so they appear seamlessly alongside built-in tools.
"""
from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

from tools.registry import register_tool_instance

APP_DIR = Path(__file__).resolve().parent.parent
DEFAULT_TOOLS_CONFIG_PATH = APP_DIR / "tools_config.json"


class StdioJsonRpcClient:
    """Minimal line-delimited stdio JSON-RPC 2.0 client for local MCP-Lite servers."""

    def __init__(self, command: list[str], env: dict[str, str] | None = None, timeout: float = 30.0):
        self.command = list(command)
        self.env = env
        self.timeout = timeout
        self._lock = threading.Lock()
        self._req_id = 0
        self._proc: subprocess.Popen[str] | None = None

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=self.env,
            bufsize=1,
        )

    def stop(self) -> None:
        if self._proc is None:
            return
        try:
            self._proc.terminate()
            self._proc.wait(timeout=3)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        finally:
            self._proc = None

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """Send a JSON-RPC 2.0 request and return the ``result`` payload."""
        with self._lock:
            self.start()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            self._req_id += 1
            req_id = self._req_id
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params or {},
            }
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()

            line = self._proc.stdout.readline()
            if not line:
                raise RuntimeError(f"MCP-Lite server closed stdout while handling '{method}'.")
            resp = json.loads(line)
            if "error" in resp and resp["error"] is not None:
                raise RuntimeError(f"MCP-Lite JSON-RPC error: {resp['error']}")
            return resp.get("result")

    def list_tools(self) -> list[dict[str, Any]]:
        result = self.call("tools/list", {})
        if isinstance(result, dict):
            tools = result.get("tools", [])
            return tools if isinstance(tools, list) else []
        if isinstance(result, list):
            return result
        return []

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        return self.call("tools/call", {"name": name, "arguments": arguments or {}})


def load_tools_config(config_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Read server definitions from ``tools_config.json``."""
    path = Path(config_path) if config_path is not None else DEFAULT_TOOLS_CONFIG_PATH
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        servers = raw.get("servers") or raw.get("mcpServers") or []
        if isinstance(servers, dict):
            out = []
            for sname, cfg in servers.items():
                if isinstance(cfg, dict):
                    item = dict(cfg)
                    item.setdefault("name", sname)
                    out.append(item)
            return out
        return servers if isinstance(servers, list) else []
    if isinstance(raw, list):
        return raw
    return []


def load_external_tools(
    config_path: Path | str | None = None,
    register: bool = True,
) -> tuple[list[str], list[StdioJsonRpcClient]]:
    """Start configured MCP-Lite servers, discover their tools, and register them."""
    servers = load_tools_config(config_path)
    registered_names: list[str] = []
    clients: list[StdioJsonRpcClient] = []

    for srv in servers:
        if srv.get("enabled", True) is False:
            continue
        cmd = srv.get("command")
        if isinstance(cmd, str):
            cmd_list = [cmd] + list(srv.get("args") or [])
        elif isinstance(cmd, list):
            cmd_list = [str(c) for c in cmd] + [str(a) for a in (srv.get("args") or [])]
        else:
            continue

        client = StdioJsonRpcClient(command=cmd_list, env=srv.get("env"))
        try:
            tool_defs = client.list_tools()
        except Exception:
            client.stop()
            continue

        clients.append(client)
        for tdef in tool_defs:
            tname = str(tdef.get("name", "")).strip()
            if not tname:
                continue
            tdesc = str(tdef.get("description", ""))
            tschema = tdef.get("inputSchema") or tdef.get("schema") or {"type": "object", "properties": {}}
            if register:
                def _make_handler(c: StdioJsonRpcClient, n: str):
                    def _handler(**kwargs):
                        return c.call_tool(n, kwargs)
                    return _handler

                register_tool_instance(
                    name=tname,
                    description=tdesc,
                    schema=tschema,
                    handler=_make_handler(client, tname),
                    group=str(srv.get("group", "mcp")),
                    source=f"mcp:{srv.get('name', 'external')}",
                )
            registered_names.append(tname)

    return registered_names, clients
