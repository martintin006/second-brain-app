"""
Script idempotente per integrare `search_web_history` e `web_history/` nei file
esistenti (`brain/registry.py`, `brain/local_llm.py`, `SYSTEM_PROMPT.md`) senza
sovrascrivere alcuna personalizzazione preesistente.

Eseguire dalla root del repository `second-brain-app`:
    python patch_history_integration.py
"""

from __future__ import annotations

import py_compile
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path


def _backup_file(path: Path) -> None:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = path.with_name(f"{path.name}.bak_{ts}")
    shutil.copy2(path, bak)


def patch_registry(app_dir: Path) -> str:
    reg_path = app_dir / "brain" / "registry.py"
    if not reg_path.exists():
        return "SKIP: brain/registry.py non trovato"

    src = reg_path.read_text(encoding="utf-8")
    if "search_web_history" in src:
        return "OK: brain/registry.py contiene già search_web_history"

    _backup_file(reg_path)

    import_line = "from brain.history_tools import search_web_history\n"
    lines = src.splitlines(keepends=True)
    last_import_idx = 0
    for idx, line in enumerate(lines):
        if line.startswith(("import ", "from ")):
            last_import_idx = idx + 1
    lines.insert(last_import_idx, import_line)
    updated = "".join(lines)

    # Caso 1: ALL_TOOLS = [ ... ]
    m_list = re.search(r"(ALL_TOOLS\s*(?::[^=]+)?=\s*\[)", updated)
    # Caso 2: ALL_TOOLS = { ... }
    m_dict = re.search(r"(ALL_TOOLS\s*(?::[^=]+)?=\s*\{)", updated)

    if m_list:
        pos = m_list.end()
        updated = updated[:pos] + "\n    search_web_history," + updated[pos:]
    elif m_dict:
        pos = m_dict.end()
        updated = updated[:pos] + '\n    "search_web_history": search_web_history,' + updated[pos:]
    else:
        updated += "\nALL_TOOLS.append(search_web_history)\n"

    reg_path.write_text(updated, encoding="utf-8")
    return "AGGIORNATO: brain/registry.py"


def patch_local_llm(app_dir: Path) -> str:
    llm_path = app_dir / "brain" / "local_llm.py"
    if not llm_path.exists():
        return "SKIP: brain/local_llm.py non trovato"

    src = llm_path.read_text(encoding="utf-8")
    if "search_web_history" in src:
        return "OK: brain/local_llm.py contiene già search_web_history"

    _backup_file(llm_path)

    m_col = re.search(r"(LOCAL_CAMERIERE_TOOL_NAMES\s*(?::[^=]+)?=\s*[\{\[\(])", src)
    if m_col:
        pos = m_col.end()
        updated = src[:pos] + '\n    "search_web_history",' + src[pos:]
    else:
        updated = src + '\n# Tool cronologia web\n'

    llm_path.write_text(updated, encoding="utf-8")
    return "AGGIORNATO: brain/local_llm.py"


def patch_system_prompt(app_dir: Path) -> list[str]:
    results: list[str] = []
    marker = "<!-- WEB_HISTORY_SECTION -->"
    section = f"""

{marker}
## Cronologia Web & Ricerche Google (`web_history/`)
- I file mensili `web_history/YYYY-MM.md` contengono il registro tabellare compatto delle pagine visitate (Opera PC e Chrome Android) e delle ricerche Google dell'utente (sincronizzato automaticamente ogni notte).
- Quando l'utente chiede di ritrovare una pagina vista in passato, un sito cercato o una ricerca effettuata (es. *"tirami fuori quella pagina che avevo cercato su..."*), usa subito il tool **`search_web_history(query, date_from, date_to)`** invece di leggere manualmente i file mensili riga per riga.
- I file dentro `web_history/` sono gestiti esclusivamente in automatico dal sistema: non modificarli manualmente a meno che l'utente non lo richieda esplicitamente.
"""

    for fname in ("SYSTEM_PROMPT.md", "SYSTEM_PROMPT_UPDATED.md"):
        p = app_dir / fname
        if not p.exists():
            continue
        txt = p.read_text(encoding="utf-8")
        if marker in txt or "search_web_history" in txt:
            results.append(f"OK: {fname} contiene già le istruzioni web_history")
            continue
        _backup_file(p)
        p.write_text(txt.rstrip() + "\n" + section.lstrip("\n"), encoding="utf-8")
        results.append(f"AGGIORNATO: {fname}")

    return results


def main() -> int:
    app_dir = Path(__file__).resolve().parent
    print(patch_registry(app_dir))
    print(patch_local_llm(app_dir))
    for line in patch_system_prompt(app_dir):
        print(line)

    py_targets = [
        app_dir / "history_sync.py",
        app_dir / "brain" / "history_tools.py",
        app_dir / "brain" / "registry.py",
        app_dir / "brain" / "local_llm.py",
    ]
    for py_file in py_targets:
        if py_file.exists():
            py_compile.compile(str(py_file), doraise=True)
    print("VERIFICA SINTASSI (py_compile): OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())