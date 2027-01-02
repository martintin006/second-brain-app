import base64
import mimetypes
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from brain.config import (
    LLAMA_MMPROJ_PATH,
    REPO_DIR,
    WHISPER_BIN,
    WHISPER_MODEL,
    setup_logger,
)

logger = setup_logger("local-media")

_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_ALLEGATI_IMG_RE = re.compile(r"(allegati/[A-Za-z0-9_./-]+\.(?:jpg|jpeg|png|webp))", re.IGNORECASE)
_TIMESTAMP_LINE_RE = re.compile(r"^\s*\[\d{2}:\d{2}(?::\d{2})?[.,]\d+\s*-->\s*\d{2}:\d{2}(?::\d{2})?[.,]\d+\]\s*")


def is_mmproj_available() -> bool:
    """Verifica se LLAMA_MMPROJ_PATH è impostato ed esiste su disco."""
    return bool(LLAMA_MMPROJ_PATH and LLAMA_MMPROJ_PATH.exists() and LLAMA_MMPROJ_PATH.is_file())


def is_whisper_available() -> bool:
    """Verifica se binario whisper-cli e modello ggml-base.bin esistono su disco."""
    return bool(
        WHISPER_BIN.exists()
        and WHISPER_BIN.is_file()
        and WHISPER_MODEL.exists()
        and WHISPER_MODEL.is_file()
    )


def encode_image_to_data_uri(image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime_type};base64,{b64}"


def build_multimodal_user_content(text: str, images: list[tuple[bytes, str]]) -> list[dict]:
    """Costruisce content array OpenAI multimodal (text + image_url data URI base64)."""
    content: list[dict] = [{"type": "text", "text": text}]
    for img_bytes, mime in images:
        content.append({
            "type": "image_url",
            "image_url": {"url": encode_image_to_data_uri(img_bytes, mime)},
        })
    return content


def extract_attachment_image_paths(text: str) -> list[Path]:
    """Estrae percorsi validi di immagini in REPO_DIR/allegati/ citati in un testo."""
    allegati_root = (REPO_DIR / "allegati").resolve()
    found: list[Path] = []
    seen: set[Path] = set()
    for match in _ALLEGATI_IMG_RE.finditer(text or ""):
        rel = match.group(1).replace("\\", "/")
        candidate = (REPO_DIR / rel).resolve()
        if candidate in seen:
            continue
        if (
            candidate.exists()
            and candidate.is_file()
            and candidate.suffix.lower() in _IMAGE_EXTENSIONS
            and candidate.is_relative_to(allegati_root)
        ):
            seen.add(candidate)
            found.append(candidate)
    return found


def load_image_tuples_from_paths(paths: list[Path]) -> list[tuple[bytes, str]]:
    items: list[tuple[bytes, str]] = []
    for p in paths:
        mime, _ = mimetypes.guess_type(str(p))
        items.append((p.read_bytes(), mime or "image/jpeg"))
    return items


def transcribe_audio_local(audio_bytes: bytes, ext: str = ".ogg") -> str | None:
    """Trascrive un audio usando whisper.cpp locale (se installato) e ffmpeg per la conversione a WAV 16kHz."""
    if not is_whisper_available():
        return None
    if not audio_bytes:
        return None

    clean_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    try:
        with tempfile.TemporaryDirectory(prefix="sb_whisper_") as tmpdir:
            tmp_path = Path(tmpdir)
            in_path = tmp_path / f"input{clean_ext}"
            in_path.write_bytes(audio_bytes)

            target_wav = in_path
            if clean_ext != ".wav":
                ffmpeg_bin = shutil.which("ffmpeg")
                if not ffmpeg_bin:
                    logger.warning("ffmpeg non trovato: impossibile convertire audio non-WAV per whisper.cpp.")
                    return None
                target_wav = tmp_path / "input.wav"
                conv = subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-i",
                        str(in_path),
                        "-ar",
                        "16000",
                        "-ac",
                        "1",
                        "-c:a",
                        "pcm_s16le",
                        str(target_wav),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                if conv.returncode != 0 or not target_wav.exists():
                    logger.warning(f"Errore conversione ffmpeg per whisper.cpp: rc={conv.returncode}")
                    return None

            proc = subprocess.run(
                [
                    str(WHISPER_BIN),
                    "-m",
                    str(WHISPER_MODEL),
                    "-f",
                    str(target_wav),
                    "-l",
                    "auto",
                    "-nt",
                ],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=180,
                check=False,
            )
            if proc.returncode != 0:
                logger.warning(f"Errore esecuzione whisper-cli: rc={proc.returncode}")
                return None

            lines = []
            for raw_line in (proc.stdout or "").splitlines():
                cleaned = _TIMESTAMP_LINE_RE.sub("", raw_line).strip()
                if cleaned:
                    lines.append(cleaned)
            transcript = " ".join(lines).strip()
            return transcript or None
    except subprocess.TimeoutExpired:
        logger.warning("Timeout durante trascrizione audio locale (ffmpeg/whisper-cli).")
        return None
    except OSError as exc:
        logger.warning(f"Errore OS durante trascrizione audio locale: {exc}")
        return None
