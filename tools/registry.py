"""Standardized Tool Registry with @register_tool decorator.

Decouples tool definitions from the bot core and exports OpenAI-compatible
tool schemas ready for local/cloud function calling and MCP-Lite bridging.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class RegisteredTool:
    name: str
    description: str
    schema: dict[str, Any]
    handler: Callable[..., Any]
    group: str = "core"
    source: str = "local"

    def to_openai_tool(self) -> dict[str, Any]:
        params = dict(self.schema or {})
        params.setdefault("type", "object")
        params.setdefault("properties", {})
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": params,
            },
        }


_TOOL_REGISTRY: dict[str, RegisteredTool] = {}


def register_tool(
    name: str,
    description: str,
    schema: dict[str, Any],
    group: str = "core",
    source: str = "local",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator registering a callable tool with an OpenAI-compatible JSON schema."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Tool name cannot be empty.")

    def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        _TOOL_REGISTRY[clean_name] = RegisteredTool(
            name=clean_name,
            description=(description or (fn.__doc__ or "")).strip(),
            schema=schema,
            handler=fn,
            group=group,
            source=source,
        )
        return fn

    return _decorator


def register_tool_instance(
    name: str,
    description: str,
    schema: dict[str, Any],
    handler: Callable[..., Any],
    group: str = "external",
    source: str = "mcp",
) -> RegisteredTool:
    """Programmatically register a tool (e.g. loaded via MCP-Lite stdio bridge)."""
    tool = RegisteredTool(
        name=name.strip(),
        description=(description or "").strip(),
        schema=schema or {"type": "object", "properties": {}},
        handler=handler,
        group=group,
        source=source,
    )
    _TOOL_REGISTRY[tool.name] = tool
    return tool


def unregister_tool(name: str) -> bool:
    return _TOOL_REGISTRY.pop(name, None) is not None


def get_tool(name: str) -> RegisteredTool | None:
    return _TOOL_REGISTRY.get(name)


def list_registered_tools(group: str | None = None, source: str | None = None) -> list[RegisteredTool]:
    items = list(_TOOL_REGISTRY.values())
    if group is not None:
        items = [t for t in items if t.group == group]
    if source is not None:
        items = [t for t in items if t.source == source]
    return items


def export_openai_tools(group: str | None = None) -> list[dict[str, Any]]:
    """Export all registered tools (or a group subset) as OpenAI tool definitions."""
    return [t.to_openai_tool() for t in list_registered_tools(group=group)]


def execute_registered_tool(name: str, arguments: dict[str, Any] | None = None) -> Any:
    """Invoke a registered tool by name."""
    tool = _TOOL_REGISTRY.get(name)
    if tool is None:
        raise KeyError(f"Tool '{name}' is not registered.")
    return tool.handler(**(arguments or {}))


def clear_registry(source: str | None = None) -> None:
    """Clear registered tools (optionally filtered by source). Handy in tests."""
    if source is None:
        _TOOL_REGISTRY.clear()
        return
    to_remove = [k for k, v in _TOOL_REGISTRY.items() if v.source == source]
    for k in to_remove:
        del _TOOL_REGISTRY[k]
