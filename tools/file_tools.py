"""Modular file read/write tools registered via @register_tool."""
from __future__ import annotations

from tools.registry import register_tool


@register_tool(
    name="list_files",
    description="List Markdown (.md) files inside the vault or a subfolder.",
    schema={
        "type": "object",
        "properties": {
            "subfolder": {"type": "string", "description": "Optional relative subfolder path.", "default": ""},
        },
    },
    group="files",
)
def handle_list_files(subfolder: str = "") -> str:
    from brain.memory_tools import list_files
    return list_files(subfolder=subfolder)


@register_tool(
    name="read_file",
    description="Read the text content of a Markdown (.md) note.",
    schema={
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Relative path to the .md file."},
        },
        "required": ["file_path"],
    },
    group="files",
)
def handle_read_file(file_path: str) -> str:
    from brain.memory_tools import read_file
    return read_file(file_path=file_path)


@register_tool(
    name="write_file",
    description="Create or overwrite a Markdown (.md) note and commit the change to Git.",
    schema={
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Relative path to the .md file."},
            "content": {"type": "string", "description": "Full Markdown content."},
            "commit_message": {"type": "string", "description": "Git commit message."},
        },
        "required": ["file_path", "content", "commit_message"],
    },
    group="files",
)
def handle_write_file(file_path: str, content: str, commit_message: str) -> str:
    from brain.memory_tools import write_file
    return write_file(file_path=file_path, content=content, commit_message=commit_message)
