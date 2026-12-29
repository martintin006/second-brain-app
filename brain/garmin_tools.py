"""Integrazione deterministica Garmin Connect + motore matematico GoldenCheetah (PMC & HRV).

Responsabilità:
1. Client Garmin Connect con auto-refresh token persistiti in CONFIG_DIR/garmin_tokens/, pause gentili e backoff 429/5xx.
2. Motore matematico pure-Python GoldenCheetah (TSS/BikeScore, Banister TRIMP/hrTSS, CTL τ=42, ATL τ=7, TSB, Ramp7, ACWR, HRV baseline 28g/SWC/CV7).
3. Scrittura idempotente machine-first in REPO_DIR/garmin_data/ (wellness/YYYY-MM.md, activities/YYYY-MM.md, schede FIT-like, _INDEX.md).
4. Valutazione soglie silenzio/allerta verso Topic 151 ed esposizione hook collect_fitness_signals().
5. Tool esposti al gruppo "garmin" per Cameriere e Cuoco.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from brain.config import (
    ATHLETE_CP_W,
    ATHLETE_LTHR,
    ATHLETE_MAX_HR,
    ATHLETE_REST_HR,
    ATHLETE_SEX,
    GARMIN_BACKFILL_STATE_FILE,
    GARMIN_PMC_CACHE_FILE,
    GARMIN_TOKENS_DIR,
    LOCAL_TZ,
    REPO_DIR,
    setup_logger,
)
from brain.security import atomic_write_text

logger = setup_logger("garmin-tools")

# Costanti Banister continue usate da GoldenCheetah
PMC_CTL_TAU = 42.0
PMC_ATL_TAU = 7.0
PMC_CTL_DECAY = 1.0 - math.exp(-1.0 / PMC_CTL_TAU)
PMC_ATL_DECAY = 1.0 - math.exp(-1.0 / PMC_ATL_TAU)

DEFAULT_REQUEST_DELAY_S = 0.6
MAX_BACKOFF_RETRIES = 4

WELLNESS_HEADER = (
    "| Data | Sonno_h | Fasi_P/L/R/S_min | Score | HRV_ms | HRV_Base28 | HRV_Stato | "
    "RHR | BB_Min_Max | Stress | Passi | TSS | CTL | ATL | TSB | Ramp7 |"
)
WELLNESS_SEP = (
    "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | "
    ":---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
)

ACTIVITIES_HEADER = (
    "| Data_Ora | ID | Titolo | Sport | Luogo | Km | Durata | D+_m | "
    "FC_Avg/Max | Watt_Avg/NP | Vel/Passo | TSS | TE_Aer/Ana | Scheda |"
)
ACTIVITIES_SEP = (
    "| :--- | :---: | :--- | :--- | :--- | :---: | :---: | :---: | "
    ":---: | :---: | :---: | :---: | :---: | :---: |"
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_HTML_TAG_RE = re.compile(r"<[^>]*>")


# ---------------------------------------------------------------------------
# 1. Sanitizzazione e Formattazione Helpers
# ---------------------------------------------------------------------------

def sanitize_garmin_text(value: Any, fallback: str = "-") -> str:
    """Rimuove caratteri di controllo, tag XML/HTML e pipe per tabelle Markdown sicure."""
    if value is None:
        return fallback
    txt = str(value)
    txt = _HTML_TAG_RE.sub("", txt)
    txt = txt.replace("<", "").replace(">", "")
    txt = _CONTROL_CHARS_RE.sub(" ", txt)
    txt = txt.replace("|", "/").replace("\r", " ").replace("\n", " ")
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt or fallback


def _fmt_duration(seconds: float | int | None) -> str:
    if seconds is None or seconds <= 0:
        return "-"
    total = int(round(float(seconds)))
    hh, rem = divmod(total, 3600)
    mm, ss = divmod(rem, 60)
    if hh > 0:
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    return f"{mm:02d}:{ss:02d}"


def _fmt_speed_or_pace(avg_speed_ms: float | None, sport: str) -> str:
    if avg_speed_ms is None or avg_speed_ms <= 0:
        return "-"
    sport_low = (sport or "").lower()
    if any(k in sport_low for k in ("run", "trail", "walk", "hike", "corsa")):
        pace_sec_km = 1000.0 / float(avg_speed_ms)
        if 120 <= pace_sec_km <= 1800:
            mm, ss = divmod(int(round(pace_sec_km)), 60)
            return f"{mm}:{ss:02d} /km"
    kmh = float(avg_speed_ms) * 3.6
    return f"{kmh:.1f} km/h"


def _fmt_num(val: float | int | None, decimals: int = 1, default: str = "-") -> str:
    if val is None:
        return default
    if decimals == 0:
        return str(int(round(float(val))))
    return f"{float(val):.{decimals}f}"


def _yaml_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    clean = sanitize_garmin_text(val, fallback="").replace('"', "'")
    return f'"{clean}"'


def _garmin_dir(repo_dir: Path | None = None) -> Path:
    return (repo_dir or REPO_DIR) / "garmin_data"


def _parse_iso_date(raw: str) -> date:
    return date.fromisoformat(raw.strip()[:10])


# ---------------------------------------------------------------------------
# 2. Motore Matematico GoldenCheetah (pure-Python)
# ---------------------------------------------------------------------------

def compute_power_tss(
    duration_s: float,
    norm_power_w: float,
    cp_w: float,
) -> tuple[float, float]:
    """Calcola BikeScore/TSS da potenza normalizzata (NP/xPower) e Critical Power (FTP)."""
    if duration_s <= 0 or norm_power_w <= 0 or cp_w <= 0:
        return 0.0, 0.0
    ri = float(norm_power_w) / float(cp_w)
    tss = (float(duration_s) * float(norm_power_w) * ri) / (float(cp_w) * 3600.0) * 100.0
    return round(tss, 2), round(ri, 3)


def compute_banister_trimp_hrtss(
    duration_s: float,
    avg_hr: float,
    lthr: float | None = None,
    max_hr: float = 190.0,
    rest_hr: float = 55.0,
    sex: str = "M",
) -> float:
    """Calcola hrTSS tramite modello Banister TRIMP normalizzato (60 min @ LTHR = 100 TSS)."""
    if duration_s <= 0 or avg_hr <= 0 or max_hr <= rest_hr:
        return 0.0
    eff_lthr = float(lthr) if lthr and lthr > rest_hr else float(round(0.88 * max_hr))
    eff_lthr = min(eff_lthr, float(max_hr))
    k = 1.67 if str(sex).strip().upper() == "F" else 1.92
    hr_span = float(max_hr - rest_hr)

    def _trimp(dur_min: float, hr_val: float) -> float:
        delta = max(0.0, min(1.0, (float(hr_val) - float(rest_hr)) / hr_span))
        return dur_min * delta * 0.64 * math.exp(k * delta)

    dur_min = float(duration_s) / 60.0
    act_trimp = _trimp(dur_min, float(avg_hr))
    ref_trimp = _trimp(60.0, eff_lthr)
    if ref_trimp <= 0:
        return 0.0
    return round((act_trimp / ref_trimp) * 100.0, 2)


def compute_activity_tss(
    activity: dict[str, Any],
    cp_w: float | None = None,
    lthr: int | None = None,
    max_hr: int | None = None,
    rest_hr: int | None = None,
    sex: str | None = None,
) -> tuple[float, float | None, str]:
    """Determina lo stress dell'attività con gerarchia: Potenza/CP -> training_load Garmin -> Banister hrTSS."""
    eff_cp = cp_w if cp_w is not None else ATHLETE_CP_W
    eff_lthr = lthr if lthr is not None else ATHLETE_LTHR
    eff_max_hr = max_hr if max_hr is not None else ATHLETE_MAX_HR
    eff_rest_hr = rest_hr if rest_hr is not None else ATHLETE_REST_HR
    eff_sex = sex if sex is not None else ATHLETE_SEX

    duration_s = float(activity.get("duration_s") or 0.0)
    np_w = activity.get("norm_power_w") or activity.get("avg_power_w")
    if eff_cp and eff_cp > 0 and np_w and float(np_w) > 0 and duration_s > 0:
        tss, ri = compute_power_tss(duration_s, float(np_w), float(eff_cp))
        return tss, ri, "power"

    garmin_load = activity.get("training_load")
    if garmin_load is not None and float(garmin_load) > 0:
        return round(float(garmin_load), 2), None, "garmin_load"

    avg_hr = activity.get("avg_hr")
    if avg_hr is not None and float(avg_hr) > eff_rest_hr and duration_s > 0:
        hrtss = compute_banister_trimp_hrtss(
            duration_s=duration_s,
            avg_hr=float(avg_hr),
            lthr=eff_lthr,
            max_hr=eff_max_hr,
            rest_hr=eff_rest_hr,
            sex=eff_sex,
        )
        return hrtss, None, "hr_trimp"

    return 0.0, None, "none"


def compute_pmc_series(
    daily_tss: dict[str, float],
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, dict[str, float | None]]:
    """Calcola la serie continua PMC GoldenCheetah (CTL τ=42, ATL τ=7, TSB, Ramp7, ACWR)."""
    if not daily_tss and not (start_date and end_date):
        return {}

    dates_parsed = [_parse_iso_date(d) for d in daily_tss.keys()]
    first = _parse_iso_date(start_date) if start_date else min(dates_parsed)
    last = _parse_iso_date(end_date) if end_date else max(dates_parsed)
    if first > last:
        return {}

    series: dict[str, dict[str, float | None]] = {}
    ctl = 0.0
    atl = 0.0
    ctl_history: list[float] = []

    cur = first
    while cur <= last:
        d_str = cur.isoformat()
        s_t = float(daily_tss.get(d_str, 0.0) or 0.0)
        ctl = ctl + (s_t - ctl) * PMC_CTL_DECAY
        atl = atl + (s_t - atl) * PMC_ATL_DECAY
        tsb = ctl - atl
        ramp7 = round(ctl - ctl_history[-7], 2) if len(ctl_history) >= 7 else None
        acwr = round(atl / ctl, 2) if ctl >= 15.0 else None

        series[d_str] = {
            "tss": round(s_t, 1),
            "ctl": round(ctl, 2),
            "atl": round(atl, 2),
            "tsb": round(tsb, 2),
            "ramp7": ramp7,
            "acwr": acwr,
        }
        ctl_history.append(ctl)
        cur += timedelta(days=1)

    return series


def _mean_std(vals: list[float]) -> tuple[float, float]:
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    mu = sum(vals) / n
    var = sum((x - mu) ** 2 for x in vals) / n
    return mu, math.sqrt(var)


def compute_rolling_stats(
    values_by_date: dict[str, float],
    target_date: str,
    window: int = 28,
    include_target: bool = False,
    min_samples: int = 7,
) -> dict[str, float | int] | None:
    """Calcola media, deviazione standard, SWC e CV% sui valori validi in finestra mobile."""
    t_dt = _parse_iso_date(target_date)
    eligible: list[tuple[date, float]] = []
    for d_str, raw_val in values_by_date.items():
        if raw_val is None:
            continue
        try:
            d_obj = _parse_iso_date(d_str)
            v = float(raw_val)
        except (ValueError, TypeError):
            continue
        if v <= 0:
            continue
        if include_target:
            if d_obj <= t_dt:
                eligible.append((d_obj, v))
        else:
            if d_obj < t_dt:
                eligible.append((d_obj, v))

    eligible.sort(key=lambda item: item[0])
    sample = [v for _, v in eligible[-window:]]
    if len(sample) < min_samples:
        return None
    mu, sigma = _mean_std(sample)
    swc = 0.5 * sigma
    cv = (sigma / mu) * 100.0 if mu > 0 else 0.0
    return {
        "count": len(sample),
        "mean": round(mu, 2),
        "std": round(sigma, 2),
        "swc": round(swc, 2),
        "cv": round(cv, 2),
    }


def compute_hrv_snapshot(
    wellness_by_date: dict[str, dict[str, Any]],
    target_date: str,
) -> dict[str, Any]:
    """Calcola baseline HRV 28g (precedenti al target), media 7g (inclusiva), SWC, CV7 e RHR baseline 28g."""
    hrv_map: dict[str, float] = {}
    rhr_map: dict[str, float] = {}
    for d_str, rec in wellness_by_date.items():
        if rec.get("hrv_ms") is not None:
            hrv_map[d_str] = float(rec["hrv_ms"])
        if rec.get("rhr") is not None:
            rhr_map[d_str] = float(rec["rhr"])

    base28 = compute_rolling_stats(hrv_map, target_date, window=28, include_target=False, min_samples=7)
    win7 = compute_rolling_stats(hrv_map, target_date, window=7, include_target=True, min_samples=3)
    rhr_base28 = compute_rolling_stats(rhr_map, target_date, window=28, include_target=False, min_samples=7)

    today_rec = wellness_by_date.get(target_date) or {}
    today_hrv = float(today_rec["hrv_ms"]) if today_rec.get("hrv_ms") is not None else None
    today_rhr = float(today_rec["rhr"]) if today_rec.get("rhr") is not None else None

    return {
        "date": target_date,
        "hrv_today": today_hrv,
        "rhr_today": today_rhr,
        "base28": base28,
        "win7": win7,
        "rhr_base28": rhr_base28,
        "status_raw": today_rec.get("hrv_status") or "-",
    }


def evaluate_goldencheetah_thresholds(
    pmc_series: dict[str, dict[str, float | None]],
    wellness_by_date: dict[str, dict[str, Any]],
    target_date: str,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Valuta tutte le soglie GoldenCheetah per la regola del Silenzio Intelligente verso Topic 151."""
    alerts: list[dict[str, str]] = []
    insights: list[dict[str, str]] = []

    t_dt = _parse_iso_date(target_date)
    pmc_today = pmc_series.get(target_date) or {}
    tsb = pmc_today.get("tsb")
    ctl = pmc_today.get("ctl")
    atl = pmc_today.get("atl")
    ramp7 = pmc_today.get("ramp7")
    acwr = pmc_today.get("acwr")

    # 1. Allerte Carico / Overreaching (PMC GoldenCheetah)
    if tsb is not None:
        consec_crit = 0
        for back in range(3):
            d_check = (t_dt - timedelta(days=back)).isoformat()
            d_tsb = (pmc_series.get(d_check) or {}).get("tsb")
            if d_tsb is not None and float(d_tsb) < -30.0:
                consec_crit += 1
        if consec_crit >= 3:
            alerts.append({
                "code": "tsb_critical_3d",
                "severity": "critical",
                "title": "ALLERTA CARICO CRITICO (GoldenCheetah PMC)",
                "body": (
                    f"TSB sotto -30 per 3 giorni consecutivi (oggi: {tsb:.1f}).\n"
                    f"CTL: {ctl:.1f} | ATL: {atl:.1f} | Ramp7: {_fmt_num(ramp7, 1)}\n"
                    "Consiglio: programma recupero attivo o giorno di riposo."
                ),
                "dedupe_key": f"tsb_critical_{target_date}",
            })
        elif float(tsb) < -25.0:
            alerts.append({
                "code": "tsb_low",
                "severity": "warning",
                "title": "AVVISO AFFATICAMENTO ELEVATO (GoldenCheetah PMC)",
                "body": (
                    f"TSB: {tsb:.1f} (soglia: -25.0).\n"
                    f"CTL: {ctl:.1f} | ATL: {atl:.1f} | Ramp7: {_fmt_num(ramp7, 1)}\n"
                    "Consiglio: monitora recupero e evita ulteriori picchi ad alta intensita."
                ),
                "dedupe_key": f"tsb_low_{target_date}",
            })

    if ramp7 is not None and float(ramp7) > 7.0:
        alerts.append({
            "code": "ramp_high",
            "severity": "warning",
            "title": "AVVISO RAMP RATE ALTO (GoldenCheetah PMC)",
            "body": (
                f"Ramp Rate 7g: +{ramp7:.1f} pt/settimana (soglia: +7.0).\n"
                f"CTL: {ctl:.1f} | ATL: {atl:.1f} | TSB: {_fmt_num(tsb, 1)}\n"
                "Consiglio: consolida il carico prima di aumentare ancora volume/intensita."
            ),
            "dedupe_key": f"ramp_high_{target_date}",
        })

    if acwr is not None and ctl is not None and float(ctl) >= 15.0 and float(acwr) > 1.4:
        alerts.append({
            "code": "acwr_high",
            "severity": "warning",
            "title": "AVVISO PICCO ACUTO ACWR (GoldenCheetah PMC)",
            "body": (
                f"ACWR: {acwr:.2f} (soglia: 1.40, CTL={ctl:.1f}).\n"
                f"ATL: {atl:.1f} | TSB: {_fmt_num(tsb, 1)}\n"
                "Consiglio: rischio overreaching acuto, valuta scarico."
            ),
            "dedupe_key": f"acwr_high_{target_date}",
        })

    # 2. Allerte Recupero / HRV / Sonno
    snap = compute_hrv_snapshot(wellness_by_date, target_date)
    base28 = snap["base28"]
    win7 = snap["win7"]
    rhr_base28 = snap["rhr_base28"]
    hrv_today = snap["hrv_today"]
    rhr_today = snap["rhr_today"]

    if hrv_today is not None and base28 is not None:
        drop_vs_28 = hrv_today < (float(base28["mean"]) - 1.5 * float(base28["std"]))
        drop_vs_7 = win7 is not None and hrv_today < (0.85 * float(win7["mean"]))
        rhr_elevated = (
            rhr_today is not None
            and rhr_base28 is not None
            and rhr_today > (float(rhr_base28["mean"]) + 4.0)
        )
        high_fatigue = tsb is not None and float(tsb) < -20.0
        if (drop_vs_28 or drop_vs_7) and (rhr_elevated or high_fatigue):
            reasons = []
            if rhr_elevated and rhr_base28 is not None:
                reasons.append(f"RHR {rhr_today:.0f} bpm (> base {rhr_base28['mean']:.0f}+4)")
            if high_fatigue and tsb is not None:
                reasons.append(f"TSB {tsb:.1f} (< -20)")
            alerts.append({
                "code": "hrv_acute_drop",
                "severity": "warning",
                "title": "ALLERTA RECUPERO / HRV (GoldenCheetah)",
                "body": (
                    f"HRV oggi: {hrv_today:.0f} ms (base 28g: {base28['mean']:.0f}±{base28['std']:.0f} ms).\n"
                    f"Segnale abbinato: {', '.join(reasons)}."
                ),
                "dedupe_key": f"hrv_acute_{target_date}",
            })

    # Trend negativo consolidato: μ7 < μ28 - SWC per >= 3 giorni consecutivi
    consec_trend = 0
    for back in range(3):
        d_check = (t_dt - timedelta(days=back)).isoformat()
        s_day = compute_hrv_snapshot(wellness_by_date, d_check)
        b = s_day["base28"]
        w = s_day["win7"]
        if b is not None and w is not None and float(w["mean"]) < (float(b["mean"]) - float(b["swc"])):
            consec_trend += 1
    if consec_trend >= 3 and base28 is not None and win7 is not None:
        alerts.append({
            "code": "hrv_negative_trend",
            "severity": "warning",
            "title": "TREND HRV NEGATIVO (3 giorni)",
            "body": (
                f"Media mobile 7g ({win7['mean']:.1f} ms) sotto base 28g - SWC "
                f"({base28['mean'] - base28['swc']:.1f} ms) per 3 giorni consecutivi.\n"
                "Possibile affaticamento cumulativo o stress/infezione incipiente."
            ),
            "dedupe_key": f"hrv_trend_{target_date}",
        })

    # Sonno critico dopo giornata ad alto carico (S_{t-1} > 100)
    today_well = wellness_by_date.get(target_date) or {}
    prev_date = (t_dt - timedelta(days=1)).isoformat()
    prev_tss = float((pmc_series.get(prev_date) or {}).get("tss") or 0.0)
    sleep_h = today_well.get("sleep_h")
    sleep_score = today_well.get("sleep_score")
    bad_sleep = (
        (sleep_h is not None and float(sleep_h) < 5.5)
        or (sleep_score is not None and float(sleep_score) < 55)
    )
    if bad_sleep and prev_tss > 100.0:
        alerts.append({
            "code": "sleep_critical_post_load",
            "severity": "warning",
            "title": "SONNO CRITICO POST-CARICO ELEVATO",
            "body": (
                f"Sonno: {_fmt_num(sleep_h, 1)} h (Score: {_fmt_num(sleep_score, 0)}) "
                f"dopo carico di ieri pari a {prev_tss:.0f} TSS.\n"
                "Consiglio: alleggerisci la seduta di oggi e dai priorita al recupero."
            ),
            "dedupe_key": f"sleep_crit_{target_date}",
        })

    # 3. Insight Positivo (Supercompensazione / Picco Forma)
    prev_ctl = (pmc_series.get(prev_date) or {}).get("ctl")
    ctl_stable_or_up = (
        (ramp7 is not None and float(ramp7) >= -0.5)
        or (ctl is not None and prev_ctl is not None and float(ctl) >= float(prev_ctl))
    )
    if (
        tsb is not None
        and -5.0 <= float(tsb) <= 15.0
        and ctl_stable_or_up
        and hrv_today is not None
        and base28 is not None
        and hrv_today >= (float(base28["mean"]) + float(base28["swc"]))
    ):
        insights.append({
            "code": "supercompensation",
            "severity": "positive",
            "title": "PICCO FORMA / SUPERCOMPENSAZIONE",
            "body": (
                f"TSB: {tsb:+.1f} (zona ideale [-5, +15]) | CTL: {_fmt_num(ctl, 1)} | "
                f"Ramp7: {_fmt_num(ramp7, 1)}\n"
                f"HRV oggi: {hrv_today:.0f} ms (>= base {base28['mean']:.0f} + SWC {base28['swc']:.1f}).\n"
                "Ottima finestra per test, gara o seduta di qualita!"
            ),
            "dedupe_key": f"supercomp_{target_date}",
        })

    return alerts, insights


# ---------------------------------------------------------------------------
# 3. Cache PMC Locale & Stato Backfill
# ---------------------------------------------------------------------------

def load_pmc_cache(cache_file: Path | None = None) -> dict[str, Any]:
    path = cache_file or GARMIN_PMC_CACHE_FILE
    default_data: dict[str, Any] = {
        "last_sync_at": None,
        "last_activity_id": None,
        "cp_w": ATHLETE_CP_W,
        "daily_tss": {},
        "wellness": {},
        "pmc": {},
    }
    if not path.exists():
        return default_data
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            default_data.update(raw)
            for k in ("daily_tss", "wellness", "pmc"):
                if not isinstance(default_data.get(k), dict):
                    default_data[k] = {}
    except Exception:
        pass
    return default_data


def save_pmc_cache(cache: dict[str, Any], cache_file: Path | None = None) -> None:
    path = cache_file or GARMIN_PMC_CACHE_FILE
    atomic_write_text(path, json.dumps(cache, ensure_ascii=False, indent=2))


def load_backfill_state(state_file: Path | None = None) -> dict[str, Any]:
    path = state_file or GARMIN_BACKFILL_STATE_FILE
    if not path.exists():
        return {"completed_months": [], "last_updated": None}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "completed_months": list(raw.get("completed_months") or []),
                "last_updated": raw.get("last_updated"),
            }
    except Exception:
        pass
    return {"completed_months": [], "last_updated": None}


def save_backfill_state(state: dict[str, Any], state_file: Path | None = None) -> None:
    path = state_file or GARMIN_BACKFILL_STATE_FILE
    state["last_updated"] = datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# 4. Scrittura Idempotente Markdown "FIT-like" in garmin_data/
# ---------------------------------------------------------------------------

def _upsert_md_table_row(
    md_path: Path,
    title_line: str,
    header_line: str,
    sep_line: str,
    key_col_index: int,
    row_key: str,
    new_row: str,
) -> None:
    md_path.parent.mkdir(parents=True, exist_ok=True)
    rows: dict[str, str] = {}
    if md_path.exists():
        for line in md_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s.startswith("|") or s == header_line or s == sep_line or s.startswith("| :---"):
                continue
            cols = [c.strip() for c in s.strip("|").split("|")]
            if len(cols) > key_col_index and cols[key_col_index]:
                rows[cols[key_col_index]] = s
    rows[row_key] = new_row

    lines = [title_line, "", header_line, sep_line]
    for k in sorted(rows.keys()):
        lines.append(rows[k])
    content = "\n".join(lines).rstrip() + "\n"
    if not md_path.exists() or md_path.read_text(encoding="utf-8", errors="replace") != content:
        md_path.write_text(content, encoding="utf-8")


def write_wellness_month_row(
    d_str: str,
    well: dict[str, Any],
    pmc_day: dict[str, float | None],
    hrv_snap: dict[str, Any],
    repo_dir: Path | None = None,
) -> Path:
    ym = d_str[:7]
    md_path = _garmin_dir(repo_dir) / "wellness" / f"{ym}.md"

    sleep_h = _fmt_num(well.get("sleep_h"), 1)
    phases = well.get("sleep_phases") or {}
    if any(phases.get(k) is not None for k in ("deep", "light", "rem", "awake")):
        fasi = (
            f"{_fmt_num(phases.get('deep'), 0, '0')}/"
            f"{_fmt_num(phases.get('light'), 0, '0')}/"
            f"{_fmt_num(phases.get('rem'), 0, '0')}/"
            f"{_fmt_num(phases.get('awake'), 0, '0')}"
        )
    else:
        fasi = "-"
    score = _fmt_num(well.get("sleep_score"), 0)
    hrv_ms = _fmt_num(well.get("hrv_ms"), 0)

    base28 = hrv_snap.get("base28")
    if base28 is not None:
        hrv_base_txt = f"{base28['mean']:.0f}±{base28['std']:.0f}"
    else:
        hrv_base_txt = "-"

    hrv_status = sanitize_garmin_text(well.get("hrv_status"), fallback="-")
    rhr = _fmt_num(well.get("rhr"), 0)
    bb_min = well.get("bb_min")
    bb_max = well.get("bb_max")
    bb_txt = f"{int(round(bb_min))}-{int(round(bb_max))}" if (bb_min is not None and bb_max is not None) else "-"
    stress = _fmt_num(well.get("stress_avg"), 0)
    steps = _fmt_num(well.get("steps"), 0)
    tss = _fmt_num(pmc_day.get("tss"), 0)
    ctl = _fmt_num(pmc_day.get("ctl"), 1)
    atl = _fmt_num(pmc_day.get("atl"), 1)
    tsb = _fmt_num(pmc_day.get("tsb"), 1)
    ramp_val = pmc_day.get("ramp7")
    ramp_txt = f"{float(ramp_val):+.1f}" if ramp_val is not None else "-"

    row = (
        f"| {d_str} | {sleep_h} | {fasi} | {score} | {hrv_ms} | {hrv_base_txt} | {hrv_status} | "
        f"{rhr} | {bb_txt} | {stress} | {steps} | {tss} | {ctl} | {atl} | {tsb} | {ramp_txt} |"
    )
    _upsert_md_table_row(
        md_path=md_path,
        title_line=f"# Garmin Wellness & PMC {ym}",
        header_line=WELLNESS_HEADER,
        sep_line=WELLNESS_SEP,
        key_col_index=0,
        row_key=d_str,
        new_row=row,
    )
    return md_path


def write_activity_files(
    act: dict[str, Any],
    repo_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Scrive idempotentemente sia la scheda FIT-like YYYY/YYYY-MM-DD_<id>.md sia la riga mensile."""
    gdir = _garmin_dir(repo_dir)
    act_id = str(act["garmin_id"])
    d_str = str(act["date"])[:10]
    ym = d_str[:7]
    year = d_str[:4]
    title_clean = sanitize_garmin_text(act.get("title"), fallback="Attivita Garmin")
    sport = sanitize_garmin_text(act.get("sport"), fallback="other")
    sub_sport = sanitize_garmin_text(act.get("sub_sport"), fallback="generic")
    location = sanitize_garmin_text(act.get("location"), fallback="-")
    gear = sanitize_garmin_text(act.get("gear"), fallback="-")

    card_path = gdir / "activities" / year / f"{d_str}_{act_id}.md"
    card_path.parent.mkdir(parents=True, exist_ok=True)

    fm_lines = [
        "---",
        f"garmin_id: {act_id}",
        f"date: {d_str}",
        f"start_local: {_yaml_scalar(act.get('start_local'))}",
        f"sport: {sport}",
        f"sub_sport: {sub_sport}",
        f"title: {_yaml_scalar(title_clean)}",
        f"location: {_yaml_scalar(location)}",
        f"distance_km: {_yaml_scalar(round(float(act['distance_km']), 2) if act.get('distance_km') is not None else None)}",
        f"duration_s: {_yaml_scalar(int(round(act['duration_s'])) if act.get('duration_s') is not None else None)}",
        f"moving_s: {_yaml_scalar(int(round(act['moving_s'])) if act.get('moving_s') is not None else None)}",
        f"elev_gain_m: {_yaml_scalar(int(round(act['elev_gain_m'])) if act.get('elev_gain_m') is not None else None)}",
        f"elev_loss_m: {_yaml_scalar(int(round(act['elev_loss_m'])) if act.get('elev_loss_m') is not None else None)}",
        f"avg_hr: {_yaml_scalar(int(round(act['avg_hr'])) if act.get('avg_hr') is not None else None)}",
        f"max_hr: {_yaml_scalar(int(round(act['max_hr'])) if act.get('max_hr') is not None else None)}",
        f"avg_power_w: {_yaml_scalar(int(round(act['avg_power_w'])) if act.get('avg_power_w') is not None else None)}",
        f"norm_power_w: {_yaml_scalar(int(round(act['norm_power_w'])) if act.get('norm_power_w') is not None else None)}",
        f"max_power_w: {_yaml_scalar(int(round(act['max_power_w'])) if act.get('max_power_w') is not None else None)}",
        f"avg_cadence: {_yaml_scalar(int(round(act['avg_cadence'])) if act.get('avg_cadence') is not None else None)}",
        f"avg_speed_kmh: {_yaml_scalar(round(float(act['avg_speed_kmh']), 2) if act.get('avg_speed_kmh') is not None else None)}",
        f"calories: {_yaml_scalar(int(round(act['calories'])) if act.get('calories') is not None else None)}",
        f"tss: {_yaml_scalar(round(float(act['tss']), 1) if act.get('tss') is not None else None)}",
        f"intensity_factor: {_yaml_scalar(act.get('intensity_factor'))}",
        f"aerobic_te: {_yaml_scalar(act.get('aerobic_te'))}",
        f"anaerobic_te: {_yaml_scalar(act.get('anaerobic_te'))}",
        f"training_load: {_yaml_scalar(act.get('training_load'))}",
        f"gear: {_yaml_scalar(gear)}",
        "---",
        f"# {title_clean} ({d_str})",
        "",
    ]

    laps = act.get("laps") or []
    fm_lines.append("## Laps")
    if laps:
        fm_lines.append("| Lap | Dist_km | Tempo | Vel/Passo | FC_Avg | FC_Max | Watt_Avg | Watt_NP | Cad | D+_m |")
        fm_lines.append("| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for idx, lap in enumerate(laps, start=1):
            l_dist = _fmt_num(lap.get("distance_km"), 2)
            l_dur = _fmt_duration(lap.get("duration_s"))
            l_spd = _fmt_speed_or_pace(lap.get("avg_speed_ms"), sport)
            l_hr = _fmt_num(lap.get("avg_hr"), 0)
            l_hrmax = _fmt_num(lap.get("max_hr"), 0)
            l_pavg = _fmt_num(lap.get("avg_power_w"), 0)
            l_pnp = _fmt_num(lap.get("norm_power_w"), 0)
            l_cad = _fmt_num(lap.get("avg_cadence"), 0)
            l_elev = _fmt_num(lap.get("elev_gain_m"), 0)
            fm_lines.append(
                f"| {idx} | {l_dist} | {l_dur} | {l_spd} | {l_hr} | {l_hrmax} | {l_pavg} | {l_pnp} | {l_cad} | {l_elev} |"
            )
    else:
        fm_lines.append("- Nessun lap registrato.")

    fm_lines.extend(["", "## Zone_Minuti"])
    hr_zones = act.get("hr_zones_min") or {}
    pwr_zones = act.get("power_zones_min") or {}
    if hr_zones:
        hr_str = " | ".join(f"{z}:{int(round(m))}" for z, m in hr_zones.items())
        fm_lines.append(f"- HR: {hr_str}")
    else:
        fm_lines.append("- HR: -")
    if pwr_zones:
        pwr_str = " | ".join(f"{z}:{int(round(m))}" for z, m in pwr_zones.items())
        fm_lines.append(f"- PWR: {pwr_str}")
    else:
        fm_lines.append("- PWR: -")

    card_content = "\n".join(fm_lines).rstrip() + "\n"
    if not card_path.exists() or card_path.read_text(encoding="utf-8", errors="replace") != card_content:
        card_path.write_text(card_content, encoding="utf-8")

    # Riga nel registro mensile activities/YYYY-MM.md
    start_local = str(act.get("start_local") or d_str)
    dt_col = start_local[:16].replace("T", " ")
    dist_txt = _fmt_num(act.get("distance_km"), 1)
    dur_txt = _fmt_duration(act.get("duration_s"))
    elev_txt = _fmt_num(act.get("elev_gain_m"), 0)
    hr_txt = (
        f"{_fmt_num(act.get('avg_hr'), 0)}/{_fmt_num(act.get('max_hr'), 0)}"
        if (act.get("avg_hr") is not None or act.get("max_hr") is not None)
        else "-"
    )
    pwr_txt = (
        f"{_fmt_num(act.get('avg_power_w'), 0)}/{_fmt_num(act.get('norm_power_w'), 0)}"
        if (act.get("avg_power_w") is not None or act.get("norm_power_w") is not None)
        else "-"
    )
    spd_ms = (act.get("avg_speed_kmh") / 3.6) if act.get("avg_speed_kmh") else act.get("avg_speed_ms")
    spd_txt = _fmt_speed_or_pace(spd_ms, sport)
    tss_txt = _fmt_num(act.get("tss"), 0)
    te_txt = (
        f"{_fmt_num(act.get('aerobic_te'), 1)}/{_fmt_num(act.get('anaerobic_te'), 1)}"
        if (act.get("aerobic_te") is not None or act.get("anaerobic_te") is not None)
        else "-"
    )
    link_txt = f"[scheda]({year}/{d_str}_{act_id}.md)"

    month_path = gdir / "activities" / f"{ym}.md"
    row = (
        f"| {dt_col} | {act_id} | {title_clean} | {sport} | {location} | {dist_txt} | "
        f"{dur_txt} | {elev_txt} | {hr_txt} | {pwr_txt} | {spd_txt} | {tss_txt} | {te_txt} | {link_txt} |"
    )
    _upsert_md_table_row(
        md_path=month_path,
        title_line=f"# Garmin Attività {ym}",
        header_line=ACTIVITIES_HEADER,
        sep_line=ACTIVITIES_SEP,
        key_col_index=1,
        row_key=act_id,
        new_row=row,
    )
    return month_path, card_path


def update_garmin_index(repo_dir: Path | None = None) -> Path:
    """Aggiorna deterministicamente garmin_data/_INDEX.md."""
    gdir = _garmin_dir(repo_dir)
    gdir.mkdir(parents=True, exist_ok=True)

    well_files = sorted(p.name for p in (gdir / "wellness").glob("*.md")) if (gdir / "wellness").exists() else []
    act_files = sorted(p.name for p in (gdir / "activities").glob("*.md")) if (gdir / "activities").exists() else []

    lines = [
        "# Indice Garmin Connect & GoldenCheetah",
        "",
        "Archivio automatico machine-first gestito deterministicamente da `brain/garmin_tools.py`.",
        "Non modificare manualmente i numeri storici; usa `training_sport/` per piani e note personali.",
        "",
        "## Riepiloghi Mensili Wellness & PMC",
    ]
    if well_files:
        for fname in well_files:
            lines.append(f"- [{fname}](wellness/{fname}) — Sonno, HRV, baseline 28g, RHR e serie PMC GoldenCheetah.")
    else:
        lines.append("- (nessun dato wellness ancora sincronizzato)")

    lines.extend(["", "## Registri Mensili Attività"])
    if act_files:
        for fname in act_files:
            lines.append(f"- [{fname}](activities/{fname}) — Registro sintetico attività del mese (con link alle schede FIT-like).")
    else:
        lines.append("- (nessuna attività ancora sincronizzata)")

    idx_path = gdir / "_INDEX.md"
    content = "\n".join(lines).rstrip() + "\n"
    if not idx_path.exists() or idx_path.read_text(encoding="utf-8", errors="replace") != content:
        idx_path.write_text(content, encoding="utf-8")
    return idx_path


# ---------------------------------------------------------------------------
# 5. Client Garmin Connect (Adapter + Backoff + Normalizzazione)
# ---------------------------------------------------------------------------

def _is_retryable_garmin_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    if any(code in msg for code in ("429", "too many requests", "500", "502", "503", "504", "timeout", "temporarily")):
        return True
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in {429, 500, 502, 503, 504}


def _call_with_backoff(fn: Callable[[], Any], delay_s: float = DEFAULT_REQUEST_DELAY_S) -> Any:
    last_exc: Exception | None = None
    for attempt in range(MAX_BACKOFF_RETRIES):
        try:
            res = fn()
            if delay_s > 0:
                time.sleep(delay_s)
            return res
        except Exception as exc:
            last_exc = exc
            if not _is_retryable_garmin_error(exc) or attempt == MAX_BACKOFF_RETRIES - 1:
                raise
            wait = max(1.0, (2.0 ** attempt) * 1.5)
            logger.warning(f"Errore Garmin retryable ({type(exc).__name__}), attendo {wait:.1f}s...")
            time.sleep(wait)
    if last_exc:
        raise last_exc
    return None


def _tokens_exist(tokens_dir: Path | None = None) -> bool:
    tdir = tokens_dir or GARMIN_TOKENS_DIR
    return tdir.exists() and any(p.is_file() for p in tdir.iterdir())


def _create_garmin_client(tokens_dir: Path | None = None):
    tdir = tokens_dir or GARMIN_TOKENS_DIR
    if not _tokens_exist(tdir):
        raise FileNotFoundError(
            f"Token Garmin non trovati in {tdir}. Esegui prima garmin_auth_setup.py."
        )
    try:
        from garminconnect import Garmin
    except ImportError as exc:
        raise RuntimeError(
            "Libreria 'garminconnect' non installata. Esegui pip install garminconnect."
        ) from exc

    client = Garmin()
    client.login(str(tdir))
    if os.name != "nt":
        try:
            os.chmod(tdir, 0o700)
            for item in tdir.iterdir():
                if item.is_file():
                    os.chmod(item, 0o600)
        except OSError:
            pass
    return client


def _normalize_zones(raw_zones: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    if not isinstance(raw_zones, list):
        return out
    for idx, entry in enumerate(raw_zones, start=1):
        if not isinstance(entry, dict):
            continue
        znum = entry.get("zoneNumber") or idx
        secs = entry.get("secsInZone") or entry.get("timeInZone") or 0.0
        out[f"Z{znum}"] = round(float(secs) / 60.0, 1)
    return out


def _normalize_laps(raw_splits: Any) -> list[dict[str, Any]]:
    laps_raw = []
    if isinstance(raw_splits, dict):
        laps_raw = raw_splits.get("lapDTOs") or raw_splits.get("laps") or []
    elif isinstance(raw_splits, list):
        laps_raw = raw_splits
    out: list[dict[str, Any]] = []
    for lap in laps_raw:
        if not isinstance(lap, dict):
            continue
        dist_m = lap.get("distance")
        out.append({
            "distance_km": (float(dist_m) / 1000.0) if dist_m is not None else None,
            "duration_s": lap.get("duration"),
            "avg_speed_ms": lap.get("averageSpeed"),
            "avg_hr": lap.get("averageHR"),
            "max_hr": lap.get("maxHR"),
            "avg_power_w": lap.get("averagePower") or lap.get("avgPower"),
            "norm_power_w": lap.get("normalizedPower") or lap.get("normPower"),
            "avg_cadence": lap.get("averageBikeCadence") or lap.get("averageRunCadence") or lap.get("averageCadence"),
            "elev_gain_m": lap.get("elevationGain"),
        })
    return out


def _normalize_activity(
    raw: dict[str, Any],
    splits: Any = None,
    hr_zones: Any = None,
    pwr_zones: Any = None,
    cp_w: float | None = None,
) -> dict[str, Any]:
    act_id = raw.get("activityId") or raw.get("id")
    start_local = str(raw.get("startTimeLocal") or raw.get("startTimeGMT") or "")
    d_str = start_local[:10] if len(start_local) >= 10 else date.today().isoformat()
    atype = raw.get("activityType") or {}
    type_key = atype.get("typeKey") if isinstance(atype, dict) else str(atype or "other")
    parent_key = atype.get("parentTypeId") if isinstance(atype, dict) else None
    sport = str(type_key or "other").lower()
    sub_sport = str(raw.get("eventType", {}).get("typeKey") if isinstance(raw.get("eventType"), dict) else (parent_key or "generic")).lower()

    dist_m = raw.get("distance")
    spd_ms = raw.get("averageSpeed")
    gear_name = raw.get("gearName") or (raw.get("gear") or {}).get("displayName") if isinstance(raw.get("gear"), dict) else raw.get("gearName")

    norm: dict[str, Any] = {
        "garmin_id": str(act_id),
        "date": d_str,
        "start_local": start_local.replace(" ", "T"),
        "sport": sport,
        "sub_sport": sub_sport,
        "title": sanitize_garmin_text(raw.get("activityName"), fallback="Attivita Garmin"),
        "location": sanitize_garmin_text(raw.get("locationName"), fallback="-"),
        "distance_km": (float(dist_m) / 1000.0) if dist_m is not None else None,
        "duration_s": raw.get("duration"),
        "moving_s": raw.get("movingDuration") or raw.get("elapsedDuration") or raw.get("duration"),
        "elev_gain_m": raw.get("elevationGain"),
        "elev_loss_m": raw.get("elevationLoss"),
        "avg_hr": raw.get("averageHR"),
        "max_hr": raw.get("maxHR"),
        "avg_power_w": raw.get("avgPower") or raw.get("averagePower"),
        "norm_power_w": raw.get("normPower") or raw.get("normalizedPower"),
        "max_power_w": raw.get("maxPower"),
        "avg_cadence": raw.get("averageBikingCadenceInRevPerMinute") or raw.get("averageRunningCadenceInStepsPerMinute") or raw.get("avgCadence"),
        "avg_speed_ms": spd_ms,
        "avg_speed_kmh": (float(spd_ms) * 3.6) if spd_ms is not None else None,
        "calories": raw.get("calories"),
        "aerobic_te": raw.get("aerobicTrainingEffect"),
        "anaerobic_te": raw.get("anaerobicTrainingEffect"),
        "training_load": raw.get("activityTrainingLoad") or raw.get("trainingLoad"),
        "gear": sanitize_garmin_text(gear_name, fallback="-"),
        "laps": _normalize_laps(splits),
        "hr_zones_min": _normalize_zones(hr_zones),
        "power_zones_min": _normalize_zones(pwr_zones),
    }
    tss, ri, tss_src = compute_activity_tss(norm, cp_w=cp_w)
    norm["tss"] = tss
    norm["intensity_factor"] = ri
    norm["tss_source"] = tss_src
    return norm


def _normalize_wellness_day(
    d_str: str,
    stats: dict[str, Any] | None = None,
    sleep: dict[str, Any] | None = None,
    hrv: dict[str, Any] | None = None,
) -> dict[str, Any]:
    st = stats if isinstance(stats, dict) else {}
    sl_root = sleep if isinstance(sleep, dict) else {}
    sl = sl_root.get("dailySleepDTO") if isinstance(sl_root.get("dailySleepDTO"), dict) else sl_root
    hrv_root = hrv if isinstance(hrv, dict) else {}
    hrv_sum = hrv_root.get("hrvSummary") if isinstance(hrv_root.get("hrvSummary"), dict) else hrv_root

    sleep_s = sl.get("sleepTimeSeconds")
    deep_s = sl.get("deepSleepSeconds")
    light_s = sl.get("lightSleepSeconds")
    rem_s = sl.get("remSleepSeconds")
    awake_s = sl.get("awakeSleepSeconds")
    scores = sl.get("sleepScores") if isinstance(sl.get("sleepScores"), dict) else {}
    overall_score = (scores.get("overall") or {}).get("value") if isinstance(scores.get("overall"), dict) else sl.get("sleepScore")

    bb_min = st.get("bodyBatteryLowestValue")
    bb_max = st.get("bodyBatteryHighestValue")
    if bb_min is None and isinstance(st.get("bodyBatteryMinValue"), (int, float)):
        bb_min = st.get("bodyBatteryMinValue")
    if bb_max is None and isinstance(st.get("bodyBatteryMaxValue"), (int, float)):
        bb_max = st.get("bodyBatteryMaxValue")

    return {
        "date": d_str,
        "sleep_h": round(float(sleep_s) / 3600.0, 2) if sleep_s else None,
        "sleep_phases": {
            "deep": round(float(deep_s) / 60.0) if deep_s is not None else None,
            "light": round(float(light_s) / 60.0) if light_s is not None else None,
            "rem": round(float(rem_s) / 60.0) if rem_s is not None else None,
            "awake": round(float(awake_s) / 60.0) if awake_s is not None else None,
        },
        "sleep_score": overall_score,
        "hrv_ms": hrv_sum.get("lastNightAvg") or hrv_sum.get("lastNight5MinHigh") or hrv_sum.get("hrvValue"),
        "hrv_status": sanitize_garmin_text(hrv_sum.get("status"), fallback="-"),
        "rhr": st.get("restingHeartRate") or sl_root.get("restingHeartRate"),
        "bb_min": bb_min,
        "bb_max": bb_max,
        "stress_avg": st.get("averageStressLevel"),
        "steps": st.get("totalSteps"),
    }


def _try_fetch_cp_from_garmin(client: Any) -> float | None:
    if ATHLETE_CP_W and ATHLETE_CP_W > 0:
        return ATHLETE_CP_W
    for method_name in ("get_cycling_ftp", "get_user_profile"):
        fn = getattr(client, method_name, None)
        if not callable(fn):
            continue
        try:
            res = fn()
            if isinstance(res, dict):
                for key in ("functionalThresholdPower", "ftp", "cyclingFtp"):
                    val = res.get(key)
                    if isinstance(val, (int, float)) and val > 0:
                        return float(val)
        except Exception:
            continue
    return None


def _has_meaningful_wellness(rec: dict[str, Any]) -> bool:
    return any(
        rec.get(k) is not None
        for k in ("sleep_h", "sleep_score", "hrv_ms", "rhr", "bb_min", "bb_max", "stress_avg", "steps")
    )


def recompute_pmc_and_write_wellness(
    cache: dict[str, Any] | None = None,
    repo_dir: Path | None = None,
    cache_file: Path | None = None,
    dates_to_write: list[str] | None = None,
) -> dict[str, Any]:
    """Ricalcola in ordine cronologico l'intera serie PMC e aggiorna i file mensili wellness."""
    data = cache if cache is not None else load_pmc_cache(cache_file)
    daily_tss: dict[str, float] = data.get("daily_tss") or {}
    wellness: dict[str, dict[str, Any]] = data.get("wellness") or {}

    all_dates = sorted(set(daily_tss.keys()) | set(wellness.keys()))
    if not all_dates:
        data["pmc"] = {}
        save_pmc_cache(data, cache_file)
        update_garmin_index(repo_dir)
        return {"days": 0, "latest_date": None}

    pmc = compute_pmc_series(daily_tss, start_date=all_dates[0], end_date=all_dates[-1])
    data["pmc"] = pmc
    save_pmc_cache(data, cache_file)

    target_dates = sorted(set(dates_to_write)) if dates_to_write is not None else all_dates
    for d_str in target_dates:
        if d_str not in wellness and d_str not in daily_tss:
            continue
        w_rec = wellness.get(d_str) or {}
        p_rec = pmc.get(d_str) or {}
        snap = compute_hrv_snapshot(wellness, d_str)
        write_wellness_month_row(d_str, w_rec, p_rec, snap, repo_dir=repo_dir)

    update_garmin_index(repo_dir)
    return {"days": len(pmc), "latest_date": all_dates[-1], "pmc": pmc}


def sync_recent_days(
    days_back: int = 2,
    client: Any = None,
    repo_dir: Path | None = None,
    cache_file: Path | None = None,
    request_delay_s: float = DEFAULT_REQUEST_DELAY_S,
    today_date: date | None = None,
) -> dict[str, Any]:
    """Sincronizza attività e wellness degli ultimi N giorni e ricalcola la serie PMC."""
    api = client if client is not None else _create_garmin_client()
    today = today_date or datetime.now(LOCAL_TZ).date()
    start_d = today - timedelta(days=max(0, int(days_back) - 1))
    cache = load_pmc_cache(cache_file)
    cp_w = _try_fetch_cp_from_garmin(api)
    if cp_w:
        cache["cp_w"] = cp_w

    # 1. Attività nel range
    raw_acts = _call_with_backoff(
        lambda: api.get_activities_by_date(start_d.isoformat(), today.isoformat()),
        delay_s=request_delay_s,
    ) or []

    new_act_ids: list[str] = []
    # Ricalcola la somma TSS dei giorni nel range coperto dal sync
    day_tss_accum: dict[str, float] = {}
    sorted_acts = sorted(
        [a for a in raw_acts if isinstance(a, dict)],
        key=lambda x: str(x.get("startTimeLocal") or x.get("startTimeGMT") or ""),
    )
    for raw in sorted_acts:
        act_id = str(raw.get("activityId") or raw.get("id") or "")
        if not act_id:
            continue
        splits = None
        hr_zones = None
        pwr_zones = None
        if hasattr(api, "get_activity_splits"):
            try:
                splits = _call_with_backoff(lambda aid=act_id: api.get_activity_splits(aid), delay_s=request_delay_s)
            except Exception:
                splits = None
        if hasattr(api, "get_activity_hr_in_timezones"):
            try:
                hr_zones = _call_with_backoff(lambda aid=act_id: api.get_activity_hr_in_timezones(aid), delay_s=request_delay_s)
            except Exception:
                hr_zones = None
        if hasattr(api, "get_activity_power_in_timezones") and (raw.get("avgPower") or raw.get("normPower")):
            try:
                pwr_zones = _call_with_backoff(lambda aid=act_id: api.get_activity_power_in_timezones(aid), delay_s=request_delay_s)
            except Exception:
                pwr_zones = None

        act = _normalize_activity(raw, splits=splits, hr_zones=hr_zones, pwr_zones=pwr_zones, cp_w=cp_w)
        write_activity_files(act, repo_dir=repo_dir)
        new_act_ids.append(act_id)
        d_key = act["date"]
        day_tss_accum[d_key] = round(day_tss_accum.get(d_key, 0.0) + float(act.get("tss") or 0.0), 2)

    cur = start_d
    touched_dates: list[str] = []
    while cur <= today:
        d_str = cur.isoformat()
        touched_dates.append(d_str)
        cache["daily_tss"][d_str] = day_tss_accum.get(d_str, 0.0)

        stats = None
        sleep = None
        hrv = None
        if hasattr(api, "get_stats"):
            try:
                stats = _call_with_backoff(lambda ds=d_str: api.get_stats(ds), delay_s=request_delay_s)
            except Exception:
                stats = None
        if hasattr(api, "get_sleep_data"):
            try:
                sleep = _call_with_backoff(lambda ds=d_str: api.get_sleep_data(ds), delay_s=request_delay_s)
            except Exception:
                sleep = None
        if hasattr(api, "get_hrv_data"):
            try:
                hrv = _call_with_backoff(lambda ds=d_str: api.get_hrv_data(ds), delay_s=request_delay_s)
            except Exception:
                hrv = None

        w_rec = _normalize_wellness_day(d_str, stats=stats, sleep=sleep, hrv=hrv)
        if _has_meaningful_wellness(w_rec):
            cache["wellness"][d_str] = w_rec
        cur += timedelta(days=1)

    if new_act_ids:
        cache["last_activity_id"] = new_act_ids[-1]
    cache["last_sync_at"] = datetime.now(LOCAL_TZ).isoformat(timespec="seconds")

    recompute_pmc_and_write_wellness(
        cache=cache,
        repo_dir=repo_dir,
        cache_file=cache_file,
        dates_to_write=touched_dates,
    )
    return {
        "ok": True,
        "synced_days": len(touched_dates),
        "activities_count": len(new_act_ids),
        "new_activity_ids": new_act_ids,
        "latest_date": today.isoformat(),
    }


def _month_ranges(start_d: date, end_d: date) -> list[tuple[date, date]]:
    ranges: list[tuple[date, date]] = []
    cur = start_d.replace(day=1)
    while cur <= end_d:
        next_month = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        m_start = max(cur, start_d)
        m_end = min(next_month - timedelta(days=1), end_d)
        ranges.append((m_start, m_end))
        cur = next_month
    return ranges


def run_backfill(
    years: int = 5,
    start_date: str | None = None,
    end_date: str | None = None,
    reset_checkpoint: bool = False,
    dry_run: bool = False,
    client: Any = None,
    repo_dir: Path | None = None,
    cache_file: Path | None = None,
    checkpoint_file: Path | None = None,
    request_delay_s: float = DEFAULT_REQUEST_DELAY_S,
) -> dict[str, Any]:
    """Backfill cronologico mensile (default 5 anni) con checkpoint riprendibile e salto mesi pre-dispositivo."""
    end_d = _parse_iso_date(end_date) if end_date else datetime.now(LOCAL_TZ).date()
    start_d = (
        _parse_iso_date(start_date)
        if start_date
        else (end_d - timedelta(days=max(1, int(years)) * 365))
    )
    if start_d > end_d:
        raise ValueError("start_date deve essere precedente o uguale a end_date.")

    cp_state = {"completed_months": [], "last_updated": None} if reset_checkpoint else load_backfill_state(checkpoint_file)
    completed = set(cp_state.get("completed_months") or [])
    months = _month_ranges(start_d, end_d)

    if dry_run:
        pending = [f"{m0.strftime('%Y-%m')}" for m0, _ in months if m0.strftime("%Y-%m") not in completed]
        return {"ok": True, "dry_run": True, "total_months": len(months), "pending_months": pending}

    api = client if client is not None else _create_garmin_client()
    cache = load_pmc_cache(cache_file)
    cp_w = _try_fetch_cp_from_garmin(api)
    if cp_w:
        cache["cp_w"] = cp_w

    total_activities = 0
    processed_months: list[str] = []
    skipped_months: list[str] = []

    # Elaborazione strettamente cronologica dal mese più vecchio al più recente
    for m_start, m_end in months:
        ym = m_start.strftime("%Y-%m")
        if ym in completed:
            skipped_months.append(ym)
            continue

        logger.info(f"Backfill mese {ym} ({m_start.isoformat()} -> {m_end.isoformat()})...")
        raw_acts = _call_with_backoff(
            lambda s=m_start.isoformat(), e=m_end.isoformat(): api.get_activities_by_date(s, e),
            delay_s=request_delay_s,
        ) or []

        # Se non ci sono attività nel mese e nemmeno statistiche a metà/fine mese, salta pulitamente
        probe_has_data = bool(raw_acts)
        if not probe_has_data and hasattr(api, "get_stats"):
            for probe_dt in (m_start, m_end):
                try:
                    probe_stats = _call_with_backoff(
                        lambda ds=probe_dt.isoformat(): api.get_stats(ds),
                        delay_s=request_delay_s,
                    )
                    if isinstance(probe_stats, dict) and (
                        probe_stats.get("totalSteps") or probe_stats.get("restingHeartRate")
                    ):
                        probe_has_data = True
                        break
                except Exception:
                    continue

        if not probe_has_data:
            logger.info(f"Mese {ym} vuoto (pre-dispositivo o inattivo): saltato.")
            completed.add(ym)
            cp_state["completed_months"] = sorted(completed)
            save_backfill_state(cp_state, checkpoint_file)
            processed_months.append(ym)
            continue

        # Processa attività del mese in ordine cronologico
        day_tss_accum: dict[str, float] = {}
        sorted_acts = sorted(
            [a for a in raw_acts if isinstance(a, dict)],
            key=lambda x: str(x.get("startTimeLocal") or x.get("startTimeGMT") or ""),
        )
        for raw in sorted_acts:
            act_id = str(raw.get("activityId") or raw.get("id") or "")
            if not act_id:
                continue
            splits = None
            hr_zones = None
            pwr_zones = None
            if hasattr(api, "get_activity_splits"):
                try:
                    splits = _call_with_backoff(lambda aid=act_id: api.get_activity_splits(aid), delay_s=request_delay_s)
                except Exception:
                    splits = None
            if hasattr(api, "get_activity_hr_in_timezones"):
                try:
                    hr_zones = _call_with_backoff(lambda aid=act_id: api.get_activity_hr_in_timezones(aid), delay_s=request_delay_s)
                except Exception:
                    hr_zones = None
            if hasattr(api, "get_activity_power_in_timezones") and (raw.get("avgPower") or raw.get("normPower")):
                try:
                    pwr_zones = _call_with_backoff(lambda aid=act_id: api.get_activity_power_in_timezones(aid), delay_s=request_delay_s)
                except Exception:
                    pwr_zones = None

            act = _normalize_activity(raw, splits=splits, hr_zones=hr_zones, pwr_zones=pwr_zones, cp_w=cp_w)
            write_activity_files(act, repo_dir=repo_dir)
            d_key = act["date"]
            day_tss_accum[d_key] = round(day_tss_accum.get(d_key, 0.0) + float(act.get("tss") or 0.0), 2)
            cache["last_activity_id"] = act_id
            total_activities += 1

        # Wellness giornaliero del mese
        cur = m_start
        while cur <= m_end:
            d_str = cur.isoformat()
            cache["daily_tss"][d_str] = day_tss_accum.get(d_str, 0.0)
            stats = None
            sleep = None
            hrv = None
            if hasattr(api, "get_stats"):
                try:
                    stats = _call_with_backoff(lambda ds=d_str: api.get_stats(ds), delay_s=request_delay_s)
                except Exception:
                    stats = None
            if hasattr(api, "get_sleep_data"):
                try:
                    sleep = _call_with_backoff(lambda ds=d_str: api.get_sleep_data(ds), delay_s=request_delay_s)
                except Exception:
                    sleep = None
            if hasattr(api, "get_hrv_data"):
                try:
                    hrv = _call_with_backoff(lambda ds=d_str: api.get_hrv_data(ds), delay_s=request_delay_s)
                except Exception:
                    hrv = None
            w_rec = _normalize_wellness_day(d_str, stats=stats, sleep=sleep, hrv=hrv)
            if _has_meaningful_wellness(w_rec):
                cache["wellness"][d_str] = w_rec
            cur += timedelta(days=1)

        save_pmc_cache(cache, cache_file)
        completed.add(ym)
        cp_state["completed_months"] = sorted(completed)
        save_backfill_state(cp_state, checkpoint_file)
        processed_months.append(ym)

    cache["last_sync_at"] = datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
    recompute_pmc_and_write_wellness(cache=cache, repo_dir=repo_dir, cache_file=cache_file)
    return {
        "ok": True,
        "processed_months": processed_months,
        "skipped_months": skipped_months,
        "total_activities": total_activities,
    }


# ---------------------------------------------------------------------------
# 6. Hook per Heartbeat & Tool Gruppo "garmin" (Cameriere + Cuoco)
# ---------------------------------------------------------------------------

def collect_fitness_signals(
    sync: bool = False,
    days_back: int = 2,
    reason: str = "heartbeat",
    cache_file: Path | None = None,
    tokens_dir: Path | None = None,
    repo_dir: Path | None = None,
) -> dict[str, Any]:
    """Hook richiamato da brain/heartbeat.py: sincronizza (se richiesto) e valuta soglie GoldenCheetah."""
    configured = _tokens_exist(tokens_dir)
    synced = False
    new_act_ids: list[str] = []
    if sync:
        if not configured:
            return {
                "ok": False,
                "configured": False,
                "synced": False,
                "latest_activity_id": None,
                "brief_line": "",
                "alerts": [],
                "positive_insights": [],
            }
        sync_res = sync_recent_days(days_back=days_back, repo_dir=repo_dir, cache_file=cache_file)
        synced = bool(sync_res.get("ok"))
        new_act_ids = list(sync_res.get("new_activity_ids") or [])

    cache = load_pmc_cache(cache_file)
    pmc = cache.get("pmc") or {}
    wellness = cache.get("wellness") or {}
    if not pmc and not wellness:
        return {
            "ok": configured,
            "configured": configured,
            "synced": synced,
            "latest_activity_id": cache.get("last_activity_id"),
            "brief_line": "",
            "alerts": [],
            "positive_insights": [],
        }

    latest_date = max(set(pmc.keys()) | set(wellness.keys()))
    alerts, insights = evaluate_goldencheetah_thresholds(pmc, wellness, latest_date)
    p_today = pmc.get(latest_date) or {}
    snap = compute_hrv_snapshot(wellness, latest_date)
    hrv_part = f"HRV {_fmt_num(snap.get('hrv_today'), 0)} ms"
    if snap.get("base28"):
        hrv_part += f" (base {snap['base28']['mean']:.0f}±{snap['base28']['std']:.0f})"
    brief_line = (
        f"[{latest_date}] CTL {_fmt_num(p_today.get('ctl'), 1)} | ATL {_fmt_num(p_today.get('atl'), 1)} | "
        f"TSB {_fmt_num(p_today.get('tsb'), 1)} | Ramp7 {_fmt_num(p_today.get('ramp7'), 1)} | {hrv_part}"
    )

    return {
        "ok": True,
        "configured": configured,
        "synced": synced,
        "reason": reason,
        "latest_date": latest_date,
        "latest_activity_id": cache.get("last_activity_id"),
        "new_activity_ids": new_act_ids,
        "pmc": p_today,
        "hrv": snap,
        "brief_line": brief_line,
        "alerts": alerts,
        "positive_insights": insights,
    }


def get_garmin_sync_summary_line(cache_file: Path | None = None, tokens_dir: Path | None = None) -> str:
    if not _tokens_exist(tokens_dir):
        return "token non configurati (esegui garmin_auth_setup.py)"
    cache = load_pmc_cache(cache_file)
    last_sync = cache.get("last_sync_at") or "mai sincronizzato"
    pmc = cache.get("pmc") or {}
    if not pmc:
        return f"ultimo sync: {last_sync}"
    latest_d = max(pmc.keys())
    p = pmc[latest_d]
    return (
        f"ultimo sync {last_sync} | [{latest_d}] CTL {_fmt_num(p.get('ctl'), 1)} / "
        f"ATL {_fmt_num(p.get('atl'), 1)} / TSB {_fmt_num(p.get('tsb'), 1)}"
    )


def garmin_sync_now(days_back: int = 2) -> str:
    """Sincronizza subito attività e metriche wellness da Garmin Connect negli ultimi N giorni e aggiorna PMC GoldenCheetah."""
    days = max(1, min(int(days_back), 30))
    res = sync_recent_days(days_back=days)
    sig = collect_fitness_signals(sync=False, reason="manual_tool")
    lines = [
        f"Sincronizzazione Garmin completata ({res['synced_days']} giorni, {res['activities_count']} attività aggiornate).",
    ]
    if sig.get("brief_line"):
        lines.append(f"Stato attuale: {sig['brief_line']}")
    alerts = sig.get("alerts") or []
    insights = sig.get("positive_insights") or []
    for a in alerts + insights:
        lines.append(f"- {a['title']}: {a['body'].splitlines()[0]}")
    return "\n".join(lines)


def garmin_get_status() -> str:
    """Legge lo stato attuale Garmin/GoldenCheetah (CTL, ATL, TSB, Ramp7, ACWR, HRV vs baseline 28g e ultimo sync)."""
    if not _tokens_exist():
        return (
            "Garmin Connect non ancora autenticato. "
            "Esegui garmin_auth_setup.py per generare i token in CONFIG_DIR/garmin_tokens/."
        )
    cache = load_pmc_cache()
    last_sync = cache.get("last_sync_at") or "mai sincronizzato"
    sig = collect_fitness_signals(sync=False, reason="status_cmd")
    if not sig.get("brief_line"):
        return f"Garmin configurato | Ultimo sync: {last_sync}\nNessun dato storico locale ancora presente."

    p = sig.get("pmc") or {}
    snap = sig.get("hrv") or {}
    lines = [
        "STATO GARMIN & GOLDENCHEETAH",
        f"• Ultimo sync: {last_sync}",
        f"• Data dati: {sig.get('latest_date')}",
        f"• CTL (Fitness): {_fmt_num(p.get('ctl'), 1)} | ATL (Fatica): {_fmt_num(p.get('atl'), 1)}",
        f"• TSB (Forma): {_fmt_num(p.get('tsb'), 1)} | Ramp7: {_fmt_num(p.get('ramp7'), 1)} | ACWR: {_fmt_num(p.get('acwr'), 2)}",
    ]
    hrv_line = f"• HRV: {_fmt_num(snap.get('hrv_today'), 0)} ms"
    if snap.get("base28"):
        b = snap["base28"]
        hrv_line += f" | Base 28g: {b['mean']:.0f}±{b['std']:.0f} (SWC {b['swc']:.1f})"
    if snap.get("win7"):
        w = snap["win7"]
        hrv_line += f" | Media 7g: {w['mean']:.0f} ms (CV7 {w['cv']:.1f}%)"
    lines.append(hrv_line)
    if snap.get("rhr_today") is not None:
        rhr_txt = f"• RHR: {snap['rhr_today']:.0f} bpm"
        if snap.get("rhr_base28"):
            rhr_txt += f" (base 28g: {snap['rhr_base28']['mean']:.0f} bpm)"
        lines.append(rhr_txt)

    active = list(sig.get("alerts") or []) + list(sig.get("positive_insights") or [])
    if active:
        lines.append("")
        lines.append("Soglie attive:")
        for item in active:
            lines.append(f"• {item['title']}")
    return "\n".join(lines)


def garmin_get_period_summary(start_date: str, end_date: str) -> str:
    """Calcola un riepilogo sintetico (TSS, CTL/ATL/TSB, HRV medio, sonno medio, RHR) per un intervallo date YYYY-MM-DD."""
    s_dt = _parse_iso_date(start_date)
    e_dt = _parse_iso_date(end_date)
    if s_dt > e_dt:
        return "Errore: start_date deve essere precedente o uguale a end_date."

    cache = load_pmc_cache()
    pmc = cache.get("pmc") or {}
    wellness = cache.get("wellness") or {}
    tss_vals: list[float] = []
    hrv_vals: list[float] = []
    rhr_vals: list[float] = []
    sleep_vals: list[float] = []

    cur = s_dt
    while cur <= e_dt:
        ds = cur.isoformat()
        if ds in pmc and pmc[ds].get("tss") is not None:
            tss_vals.append(float(pmc[ds]["tss"]))
        w = wellness.get(ds) or {}
        if w.get("hrv_ms") is not None:
            hrv_vals.append(float(w["hrv_ms"]))
        if w.get("rhr") is not None:
            rhr_vals.append(float(w["rhr"]))
        if w.get("sleep_h") is not None:
            sleep_vals.append(float(w["sleep_h"]))
        cur += timedelta(days=1)

    end_pmc = pmc.get(e_dt.isoformat()) or {}
    total_tss = sum(tss_vals)
    avg_hrv = sum(hrv_vals) / len(hrv_vals) if hrv_vals else None
    avg_rhr = sum(rhr_vals) / len(rhr_vals) if rhr_vals else None
    avg_sleep = sum(sleep_vals) / len(sleep_vals) if sleep_vals else None
    return (
        f"Riepilogo periodo {s_dt.isoformat()} -> {e_dt.isoformat()}:\n"
        f"• TSS totale: {total_tss:.0f} (giorni registrati: {len(tss_vals)})\n"
        f"• Fine periodo PMC: CTL {_fmt_num(end_pmc.get('ctl'), 1)} | ATL {_fmt_num(end_pmc.get('atl'), 1)} | "
        f"TSB {_fmt_num(end_pmc.get('tsb'), 1)}\n"
        f"• HRV medio: {_fmt_num(avg_hrv, 1)} ms | RHR medio: {_fmt_num(avg_rhr, 1)} bpm | "
        f"Sonno medio: {_fmt_num(avg_sleep, 2)} h"
    )


def garmin_get_activity_detail(activity_id: str) -> str:
    """Legge la scheda FIT-like completa (frontmatter, lap, zone HR/potenza) dato l'ID numerico Garmin."""
    clean_id = re.sub(r"[^0-9A-Za-z_-]+", "", str(activity_id).strip())
    if not clean_id:
        return "Errore: activity_id non valido."
    act_root = _garmin_dir() / "activities"
    if not act_root.exists():
        return "Archivio attività Garmin non ancora creato."
    matches = list(act_root.rglob(f"*_{clean_id}.md"))
    if not matches:
        return f"Nessuna scheda trovata per attività ID {clean_id}."
    return matches[0].read_text(encoding="utf-8", errors="replace")
