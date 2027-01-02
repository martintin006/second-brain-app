"""Modular search tools registered via @register_tool."""
from __future__ import annotations

from tools.registry import register_tool


@register_tool(
    name="search_vault",
    description="Hybrid local search (SQLite FTS5 BM25 + TF-IDF cosine similarity) over vault Markdown notes.",
    schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search keywords or natural query."},
            "top_k": {"type": "integer", "description": "Maximum ranked snippets to return.", "default": 5},
        },
        "required": ["query"],
    },
    group="search",
)
def handle_search_vault(query: str, top_k: int = 5) -> str:
    from indexer import search_vault_tool
    return search_vault_tool(query=query, top_k=top_k)


@register_tool(
    name="search_notes",
    description="Hybrid SQLite FTS5 + embedding search over repository Markdown notes.",
    schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Query text."},
            "max_results": {"type": "integer", "description": "Max results.", "default": 15},
        },
        "required": ["query"],
    },
    group="search",
)
def handle_search_notes(query: str, max_results: int = 15) -> str:
    from brain.memory_tools import search_notes
    return search_notes(query=query, max_results=max_results)
