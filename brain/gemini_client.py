import base64
import time
from typing import Any
import requests
from brain.config import FALLBACK_MODEL_ID, GEMINI_API_KEY, MODEL_ID, setup_logger

logger = setup_logger("gemini-client")


class GeminiHTTPError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code


def part_text(text: str) -> dict:
    return {"text": text}


def normalize_mime_type(mime_type: str, fallback: str = "application/octet-stream") -> str:
    """Strip parameters such as '; codecs=opus' that Gemini inlineData rejects."""
    clean = (mime_type or "").split(";", 1)[0].strip().lower()
    return clean or fallback


def part_bytes(data: bytes, mime_type: str) -> dict:
    return {
        "inlineData": {
            "mimeType": normalize_mime_type(mime_type),
            "data": base64.b64encode(data).decode("ascii"),
        }
    }


def part_function_response(name: str, result_str: str) -> dict:
    return {
        "functionResponse": {
            "name": name,
            "response": {"result": result_str},
        }
    }


def call_gemini_with_retry(
    contents: list[dict],
    system_instruction: str,
    tools_decl: list[dict] | None = None,
    thinking_level: str | None = "MEDIUM",
    temperature: float | None = None,
) -> dict:
    models_to_try = [MODEL_ID]
    if FALLBACK_MODEL_ID and FALLBACK_MODEL_ID != MODEL_ID:
        models_to_try.append(FALLBACK_MODEL_ID)

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }
    last_error = GeminiHTTPError(503, "Servizio temporaneamente non disponibile")

    for idx_m, current_model in enumerate(models_to_try):
        is_last_model = idx_m == len(models_to_try) - 1
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{current_model}:generateContent"

        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [part_text(system_instruction)]},
            "contents": contents,
        }
        if tools_decl:
            payload["tools"] = tools_decl

        gen_cfg: dict[str, Any] = {}
        if temperature is not None:
            gen_cfg["temperature"] = temperature
        if thinking_level and "gemini-3" in current_model.lower():
            gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
        if gen_cfg:
            payload["generationConfig"] = gen_cfg

        backoff_delays = [3, 8, 18] if is_last_model else [2, 6]
        for attempt in range(len(backoff_delays) + 1):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=90)
            except requests.RequestException as exc:
                last_error = GeminiHTTPError(503, f"Errore di rete/timeout: {type(exc).__name__}")
                if attempt < len(backoff_delays):
                    wait_s = backoff_delays[attempt]
                    logger.warning(f"Gemini ({current_model}) rete/timeout ({type(exc).__name__}): attesa {wait_s}s...")
                    time.sleep(wait_s)
                    continue
                break
            if resp.status_code == 200:
                return resp.json()
            last_error = GeminiHTTPError(resp.status_code, resp.text[:300])
            if resp.status_code in {429, 500, 502, 503, 504} and attempt < len(backoff_delays):
                wait_s = backoff_delays[attempt]
                logger.warning(f"Gemini ({current_model}) HTTP {resp.status_code}: attesa {wait_s}s...")
                time.sleep(wait_s)
                continue
            break

        if not is_last_model:
            logger.warning(f"Passaggio automatico al modello di riserva: {models_to_try[idx_m + 1]}")

    raise last_error
