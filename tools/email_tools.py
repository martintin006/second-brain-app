"""Modular Gmail tools registered via @register_tool."""
from __future__ import annotations

from tools.registry import register_tool


@register_tool(
    name="search_emails",
    description="Search emails across configured Gmail accounts.",
    schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Gmail search query."},
            "max_results": {"type": "integer", "default": 10},
            "account": {"type": "string", "default": "PRINCIPALE"},
        },
        "required": ["query"],
    },
    group="email",
)
def handle_search_emails(query: str, max_results: int = 10, account: str = "PRINCIPALE") -> str:
    from brain.google_tools import search_emails
    return search_emails(query=query, max_results=max_results, account=account)


@register_tool(
    name="read_email",
    description="Read a specific Gmail message by ID.",
    schema={
        "type": "object",
        "properties": {
            "message_id": {"type": "string"},
            "account": {"type": "string", "default": "PRINCIPALE"},
        },
        "required": ["message_id"],
    },
    group="email",
)
def handle_read_email(message_id: str, account: str = "PRINCIPALE") -> str:
    from brain.google_tools import read_email
    return read_email(message_id=message_id, account=account)


@register_tool(
    name="create_draft",
    description="Create a Gmail draft reply or new draft message.",
    schema={
        "type": "object",
        "properties": {
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "account": {"type": "string", "default": "PRINCIPALE"},
        },
        "required": ["to", "subject", "body"],
    },
    group="email",
)
def handle_create_draft(to: str, subject: str, body: str, account: str = "PRINCIPALE") -> str:
    from brain.google_tools import create_draft
    return create_draft(to=to, subject=subject, body=body, account=account)
