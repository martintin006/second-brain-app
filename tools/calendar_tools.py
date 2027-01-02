"""Modular Google Calendar tools registered via @register_tool."""
from __future__ import annotations

from tools.registry import register_tool


@register_tool(
    name="list_events",
    description="List upcoming Google Calendar events within an ISO datetime window.",
    schema={
        "type": "object",
        "properties": {
            "time_min_iso": {"type": "string", "description": "Start ISO timestamp."},
            "time_max_iso": {"type": "string", "description": "End ISO timestamp."},
            "max_results": {"type": "integer", "description": "Max events.", "default": 20},
        },
        "required": ["time_min_iso", "time_max_iso"],
    },
    group="calendar",
)
def handle_list_events(time_min_iso: str, time_max_iso: str, max_results: int = 20) -> str:
    from brain.google_tools import list_events
    return list_events(time_min_iso=time_min_iso, time_max_iso=time_max_iso, max_results=max_results)


@register_tool(
    name="create_event",
    description="Create a Google Calendar event.",
    schema={
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "start_iso": {"type": "string"},
            "end_iso": {"type": "string"},
            "description": {"type": "string", "default": ""},
            "location": {"type": "string", "default": ""},
        },
        "required": ["summary", "start_iso", "end_iso"],
    },
    group="calendar",
)
def handle_create_event(
    summary: str,
    start_iso: str,
    end_iso: str,
    description: str = "",
    location: str = "",
) -> str:
    from brain.google_tools import create_event
    return create_event(
        summary=summary,
        start_iso=start_iso,
        end_iso=end_iso,
        description=description,
        location=location,
    )
