"""Self-Improving Skill Library (skills/*.md).

Parses reusable Markdown playbooks with YAML frontmatter (`name`, `triggers`,
`steps`), matches them against incoming user messages to inject procedural
guidance into the system prompt, and distills successful multi-tool trajectories
into new reusable skill files.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

APP_DIR = Path(__file__).resolve().parent
DEFAULT_SKILLS_DIR = APP_DIR / "skills"

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_RE = re.compile(r"\w+", flags=re.UNICODE)


@dataclass
class Skill:
    slug: str
    name: str
    triggers: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    body: str = ""
    path: Path | None = None
    created_at: str = ""

    def render_prompt_block(self) -> str:
        lines = [f"### Skill: {self.name}"]
        if self.triggers:
            lines.append(f"Triggers: {', '.join(self.triggers)}")
        if self.steps:
            lines.append("Steps:")
            for idx, step in enumerate(self.steps, start=1):
                lines.append(f"{idx}. {step}")
        elif self.body.strip():
            lines.append(self.body.strip())
        return "\n".join(lines)


def slugify(text: str) -> str:
    clean = _SLUG_RE.sub("-", (text or "").strip().lower()).strip("-")
    return clean[:64] or "skill"


def _strip_quotes(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1].strip()
    return v


def _parse_inline_list(raw: str) -> list[str]:
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return [_strip_quotes(part) for part in text.split(",") if _strip_quotes(part)]


def parse_skill_markdown(text: str, path: Path | None = None) -> Skill | None:
    """Parse a Markdown skill playbook with YAML frontmatter."""
    if not isinstance(text, str) or not text.strip():
        return None

    lines = text.splitlines()
    meta: dict[str, str | list[str]] = {}
    body_lines = lines

    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            current_list_key: str | None = None
            for raw_line in lines[1:end_idx]:
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("- ") and current_list_key:
                    item = _strip_quotes(stripped[2:])
                    if item:
                        existing = meta.get(current_list_key)
                        if isinstance(existing, list):
                            existing.append(item)
                        else:
                            meta[current_list_key] = [item]
                    continue
                if ":" in stripped:
                    key, _, val = stripped.partition(":")
                    key = key.strip().lower()
                    val = val.strip()
                    if not key:
                        continue
                    if not val:
                        meta[key] = []
                        current_list_key = key
                    elif val.startswith("[") and val.endswith("]"):
                        meta[key] = _parse_inline_list(val)
                        current_list_key = None
                    else:
                        meta[key] = _strip_quotes(val)
                        current_list_key = None
            body_lines = lines[end_idx + 1 :]

    body = "\n".join(body_lines).strip()
    slug = path.stem if path else slugify(str(meta.get("name") or "skill"))
    raw_name = meta.get("name")
    name = (
        raw_name.strip()
        if isinstance(raw_name, str) and raw_name.strip()
        else slug.replace("-", " ").title()
    )

    raw_triggers = meta.get("triggers", [])
    if isinstance(raw_triggers, list):
        triggers = [t.strip() for t in raw_triggers if t.strip()]
    else:
        triggers = _parse_inline_list(str(raw_triggers))

    raw_steps = meta.get("steps", [])
    if isinstance(raw_steps, list):
        steps = [s.strip() for s in raw_steps if s.strip()]
    elif isinstance(raw_steps, str) and raw_steps.strip():
        steps = [s.strip() for s in raw_steps.split(";") if s.strip()]
    else:
        steps = []

    if not steps and body:
        for ln in body.splitlines():
            m = re.match(r"^\s*(?:\d+[.)]|[-*])\s+(.*\S)\s*$", ln)
            if m:
                steps.append(m.group(1).strip())

    created_at = str(meta.get("created_at", "")).strip()
    return Skill(
        slug=slug,
        name=name,
        triggers=triggers,
        steps=steps,
        body=body,
        path=path,
        created_at=created_at,
    )


def format_skill_markdown(
    name: str,
    triggers: list[str],
    steps: list[str],
    notes: str = "",
    created_at: str | None = None,
) -> str:
    """Serialize a skill playbook into Markdown with clean YAML frontmatter."""
    ts = created_at or datetime.now().strftime("%Y-%m-%d")
    clean_name = name.strip().replace('"', "'")
    clean_triggers = [t.strip().replace('"', "'") for t in triggers if t.strip()]
    clean_steps = [s.strip().replace('"', "'") for s in steps if s.strip()]

    lines = [
        "---",
        f'name: "{clean_name}"',
        "triggers:",
    ]
    for trig in clean_triggers:
        lines.append(f'  - "{trig}"')
    lines.append("steps:")
    for step in clean_steps:
        lines.append(f'  - "{step}"')
    lines.append(f'created_at: "{ts}"')
    lines.append("---")
    lines.append("")
    lines.append(f"# {clean_name}")
    if notes.strip():
        lines.append("")
        lines.append(notes.strip())
    if clean_steps:
        lines.append("")
        lines.append("## Procedure")
        for idx, step in enumerate(clean_steps, start=1):
            lines.append(f"{idx}. {step}")
    lines.append("")
    return "\n".join(lines)


def _skills_dir(skills_dir: Path | str | None = None) -> Path:
    d = Path(skills_dir) if skills_dir is not None else DEFAULT_SKILLS_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_skills(skills_dir: Path | str | None = None) -> list[Skill]:
    """Load and parse all ``*.md`` skill files in ``skills_dir``."""
    base = _skills_dir(skills_dir)
    skills: list[Skill] = []
    for path in sorted(base.glob("*.md")):
        if not path.is_file() or path.name.startswith("."):
            continue
        try:
            parsed = parse_skill_markdown(path.read_text(encoding="utf-8", errors="replace"), path=path)
            if parsed:
                skills.append(parsed)
        except OSError:
            continue
    return skills


def match_skills(
    user_message: str,
    skills_dir: Path | str | None = None,
    max_matches: int = 3,
) -> list[Skill]:
    """Return skills whose triggers or name match ``user_message``."""
    if not user_message or not user_message.strip():
        return []
    msg_low = user_message.lower()
    msg_tokens = set(_TOKEN_RE.findall(msg_low))

    scored: list[tuple[float, Skill]] = []
    for skill in load_skills(skills_dir):
        score = 0.0
        for trig in skill.triggers:
            t_low = trig.lower().strip()
            if not t_low:
                continue
            if t_low in msg_low:
                score += 2.0
            else:
                t_tokens = set(_TOKEN_RE.findall(t_low))
                if t_tokens:
                    overlap = len(t_tokens & msg_tokens) / len(t_tokens)
                    if overlap >= 0.6:
                        score += overlap
        name_low = skill.name.lower().strip()
        if name_low and name_low in msg_low:
            score += 1.5
        if score > 0.0:
            scored.append((score, skill))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [skill for _, skill in scored[: max(1, max_matches)]]


def inject_matching_skills(
    system_prompt: str,
    user_message: str,
    skills_dir: Path | str | None = None,
    max_matches: int = 3,
) -> str:
    """Append matching skill playbooks to ``system_prompt`` before LLM inference."""
    matched = match_skills(user_message, skills_dir=skills_dir, max_matches=max_matches)
    if not matched:
        return system_prompt
    blocks = "\n\n".join(s.render_prompt_block() for s in matched)
    return f"{system_prompt}\n\n---\n# Matching Learned Skills\n{blocks}"


def _extract_triggers_from_text(title: str, actions_log: list[str]) -> list[str]:
    triggers: list[str] = []
    if title.strip():
        triggers.append(title.strip().lower()[:60])
    stop = {
        "the", "and", "for", "with", "from", "task", "file", "note",
        "il", "la", "le", "di", "da", "in", "per", "con", "una", "uno", "del", "della",
    }
    words = [w for w in _TOKEN_RE.findall(title.lower()) if len(w) >= 4 and w not in stop]
    for w in words[:4]:
        if w not in triggers:
            triggers.append(w)
    for act in actions_log:
        fn_name = act.split("(", 1)[0].strip().lower()
        if fn_name and fn_name not in triggers and len(triggers) < 8:
            triggers.append(fn_name.replace("_", " "))
    return triggers[:8]


def _extract_skill_via_llm(
    title: str,
    actions_log: list[str],
    outcome_summary: str,
    llm_fn: Callable[[str], str],
) -> tuple[str, list[str], list[str]] | None:
    prompt = (
        "Summarize this successful multi-tool workflow into a reusable skill playbook.\n"
        f"Task title: {title}\n"
        "Tool calls:\n" + "\n".join(f"- {a}" for a in actions_log[:20]) + "\n"
        f"Outcome: {outcome_summary[:600]}\n\n"
        "Reply strictly as Markdown with YAML frontmatter containing name, triggers, and steps."
    )
    try:
        raw = llm_fn(prompt)
        parsed = parse_skill_markdown(raw or "")
        if parsed and parsed.steps:
            return parsed.name, (parsed.triggers or _extract_triggers_from_text(title, actions_log)), parsed.steps
    except Exception:
        return None
    return None


def save_skill_from_trajectory(
    title: str,
    actions_log: list[str],
    outcome_summary: str = "",
    llm_fn: Callable[[str], str] | None = None,
    skills_dir: Path | str | None = None,
    min_actions: int = 2,
) -> Path | None:
    """Inspect a successful multi-tool trajectory and write ``skills/{slug}.md``.

    Returns the written ``Path``, or ``None`` if the trajectory is too short.
    """
    clean_actions = [a.strip() for a in (actions_log or []) if a and a.strip()]
    if len(clean_actions) < max(1, min_actions):
        return None

    skill_name = title.strip() or "Automated Workflow"
    triggers = _extract_triggers_from_text(skill_name, clean_actions)
    steps = [f"Execute {act}" for act in clean_actions[:15]]

    if llm_fn is not None:
        distilled = _extract_skill_via_llm(skill_name, clean_actions, outcome_summary, llm_fn)
        if distilled is not None:
            skill_name, triggers, steps = distilled

    slug = slugify(skill_name)
    out_path = _skills_dir(skills_dir) / f"{slug}.md"
    notes = f"Learned automatically from successful task: {title.strip()}."
    if outcome_summary.strip():
        notes += f"\n\nExpected outcome: {outcome_summary.strip()[:300]}"
    out_path.write_text(
        format_skill_markdown(name=skill_name, triggers=triggers, steps=steps, notes=notes),
        encoding="utf-8",
    )
    return out_path


def get_skill(name_or_slug: str, skills_dir: Path | str | None = None) -> Skill | None:
    target = (name_or_slug or "").strip().lower()
    if not target:
        return None
    target_slug = slugify(target)
    for skill in load_skills(skills_dir):
        if skill.slug.lower() in {target, target_slug} or skill.name.lower() == target:
            return skill
    return None


def delete_skill(name_or_slug: str, skills_dir: Path | str | None = None) -> bool:
    skill = get_skill(name_or_slug, skills_dir=skills_dir)
    if skill is None or skill.path is None or not skill.path.exists():
        return False
    skill.path.unlink()
    return True


def format_skills_list(skills_dir: Path | str | None = None) -> str:
    skills = load_skills(skills_dir)
    if not skills:
        return "Nessuna skill salvata al momento in skills/."
    lines = [f"SKILL SALVATE ({len(skills)}):"]
    for s in skills:
        trig = f" | trigger: {', '.join(s.triggers[:4])}" if s.triggers else ""
        lines.append(f"- {s.slug}: {s.name} ({len(s.steps)} step{trig})")
    lines.append("\nUso: /skills | /skills view <slug> | /skills delete <slug>")
    return "\n".join(lines)


def handle_skills_command(args_text: str = "", skills_dir: Path | str | None = None) -> str:
    """Handle Telegram ``/skills [list|view <slug>|delete <slug>]`` command."""
    raw = (args_text or "").strip()
    if not raw or raw.lower() == "list":
        return format_skills_list(skills_dir=skills_dir)

    parts = raw.split(maxsplit=1)
    action = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if action in {"view", "show", "get"}:
        if not arg:
            return "Uso: /skills view <slug>"
        skill = get_skill(arg, skills_dir=skills_dir)
        if not skill:
            return f"Skill '{arg}' non trovata."
        content = skill.path.read_text(encoding="utf-8") if skill.path and skill.path.exists() else skill.render_prompt_block()
        return content[:3500]

    if action in {"delete", "del", "rm", "remove"}:
        if not arg:
            return "Uso: /skills delete <slug>"
        if delete_skill(arg, skills_dir=skills_dir):
            return f"Skill '{arg}' eliminata."
        return f"Skill '{arg}' non trovata."

    # Fallback: treat single unknown arg as skill slug to view
    skill = get_skill(raw, skills_dir=skills_dir)
    if skill and skill.path and skill.path.exists():
        return skill.path.read_text(encoding="utf-8")[:3500]
    return "Uso: /skills | /skills view <slug> | /skills delete <slug>"
