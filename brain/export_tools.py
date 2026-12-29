import io
import os
from pathlib import Path
from typing import Optional
from docx import Document as DocxDocument
from fpdf import FPDF
from brain.config import DRY_RUN, OUTBOX_DIR
from brain.security import sanitize_filename, secure_write_bytes


def _build_docx_bytes(title: str, markdown_content: str) -> bytes:
    doc = DocxDocument()
    if title.strip():
        doc.add_heading(title.strip(), level=0)

    for raw_line in markdown_content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("### "):
            doc.add_heading(line[4:].strip(), level=3)
        elif line.startswith("## "):
            doc.add_heading(line[3:].strip(), level=2)
        elif line.startswith("# "):
            doc.add_heading(line[2:].strip(), level=1)
        elif line.startswith(("- ", "* ")):
            doc.add_paragraph(line[2:].strip(), style="List Bullet")
        else:
            doc.add_paragraph(line)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _find_unicode_ttf() -> Optional[str]:
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    candidates = [
        f"{prefix}/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for c in candidates:
        if Path(c).exists():
            return c
    return None


def _build_pdf_bytes(title: str, markdown_content: str) -> bytes:
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    ttf_path = _find_unicode_ttf()
    use_unicode = False
    if ttf_path:
        pdf.add_font("DejaVu", "", ttf_path)
        font_family = "DejaVu"
        use_unicode = True
    else:
        font_family = "helvetica"

    def safe_txt(s: str) -> str:
        return s if use_unicode else s.encode("latin-1", errors="replace").decode("latin-1")

    if title.strip():
        pdf.set_font(font_family, size=16)
        pdf.multi_cell(0, 9, safe_txt(title.strip()))
        pdf.ln(3)

    for raw_line in markdown_content.splitlines():
        line = raw_line.strip()
        if not line:
            pdf.ln(3)
            continue
        if line.startswith("### "):
            pdf.set_font(font_family, size=12)
            pdf.multi_cell(0, 7, safe_txt(line[4:].strip()))
        elif line.startswith("## "):
            pdf.set_font(font_family, size=13)
            pdf.multi_cell(0, 8, safe_txt(line[3:].strip()))
        elif line.startswith("# "):
            pdf.set_font(font_family, size=15)
            pdf.multi_cell(0, 8, safe_txt(line[2:].strip()))
        elif line.startswith(("- ", "* ")):
            pdf.set_font(font_family, size=11)
            pdf.multi_cell(0, 6, safe_txt(f"• {line[2:].strip()}"))
        else:
            pdf.set_font(font_family, size=11)
            pdf.multi_cell(0, 6, safe_txt(line))

    return bytes(pdf.output())


def export_document(filename: str, doc_format: str, title: str, markdown_content: str) -> str:
    """Genera un documento impaginato PDF ('pdf') o Word ('docx') e lo mette in coda per l'invio in chat Telegram."""
    fmt = doc_format.strip().lower().lstrip(".")
    if fmt not in {"pdf", "docx"}:
        raise ValueError("Formato non valido: specifica 'pdf' oppure 'docx'.")

    base_clean = sanitize_filename(filename, fallback="documento")
    if not base_clean.lower().endswith(f".{fmt}"):
        stem = Path(base_clean).stem or "documento"
        base_clean = f"{stem}.{fmt}"

    if DRY_RUN:
        return f"[DRY-RUN SIMULATO] Generazione e invio in chat del file '{base_clean}' ({fmt.upper()}) simulati."

    file_bytes = _build_docx_bytes(title, markdown_content) if fmt == "docx" else _build_pdf_bytes(title, markdown_content)

    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(OUTBOX_DIR, 0o700)
    secure_write_bytes(OUTBOX_DIR / base_clean, file_bytes)
    return (
        f"Documento '{base_clean}' ({len(file_bytes)} byte) generato con successo. "
        "Verrà inviato automaticamente come allegato nella chat Telegram al termine di questo turno."
    )
