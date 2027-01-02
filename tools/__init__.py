"""Standardized tools package with @register_tool registry and MCP-Lite bridge.

Also imports the modular built-in handlers so they auto-register on import.
"""
from __future__ import annotations

from tools import calendar_tools, email_tools, file_tools, search_tools  # noqa: F401
from tools.mcp_bridge import StdioJsonRpcClient, load_external_tools, load_tools_config
from tools.registry import (
    RegisteredTool,
    clear_registry,
    execute_registered_tool,
    export_openai_tools,
    get_tool,
    list_registered_tools,
    register_tool,
    register_tool_instance,
    unregister_tool,
)

__all__ = [
    "RegisteredTool",
    "StdioJsonRpcClient",
    "clear_registry",
    "execute_registered_tool",
    "export_openai_tools",
    "get_tool",
    "list_registered_tools",
    "load_external_tools",
    "load_tools_config",
    "register_tool",
    "register_tool_instance",
    "unregister_tool",
]
