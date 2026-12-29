import math
import os
import shutil
import sys
import tempfile
import types
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

if "TELEGRAM_BOT_TOKEN" not in os.environ:
    _GM_ROOT = Path(tempfile.mkdtemp(prefix="sb_gm_env_"))
    (_GM_ROOT / "repo").mkdir(parents=True, exist_ok=True)
    (_GM_ROOT / "config").mkdir(parents=True, exist_ok=True)
    os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_SECRET_TOKEN_GM"
    os.environ["ALLOWED_USER_ID"] = "999999"
    os.environ["GEMINI_API_KEY"] = "AIzaTEST_SECRET_GEMINI_GM"
    os.environ["REPO_DIR"] = str(_GM_ROOT / "repo")
    os.environ["CONFIG_DIR"] = str(_GM_ROOT / "config")
    os.environ["WORKER_CHAT_ID"] = "-1005879650921"
    os.environ["WORKER_THREAD_ID"] = "151"
    os.environ["DRY_RUN"] = "false"

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

for _mod_name, _attrs in (
    ("fpdf", {"FPDF": object}),
    ("bs4", {"BeautifulSoup": object}),
    ("ddgs", {"DDGS": object}),
):
    if _mod_name not in sys.modules:
        try:
            __import__(_mod_name)
        except ImportError:
            _stub = types.ModuleType(_mod_name)
            for _k, _v in _attrs.items():
                setattr(_stub, _k, _v)
            sys.modules[_mod_name] = _stub

import local_worker  # noqa: E402
from brain import garmin_tools as gt  # noqa: E402
from brain import memory_tools  # noqa: E402


class TestGoldenCheetahMath(unittest.TestCase):
    def test_power_tss_and_priority_hierarchy(self):
        # 1h esattamente a CP -> IF=1.0, TSS=100
        tss, ri = gt.compute_power_tss(duration_s=3600, norm_power_w=280, cp_w=280)
        self.assertAlmostEqual(ri, 1.0, places=3)
        self.assertAlmostEqual(tss, 100.0, places=2)

        # Priorità 1: potenza
        t1, ri1, src1 = gt.compute_activity_tss(
            {"duration_s": 7200, "norm_power_w": 210, "training_load": 55, "avg_hr": 150},
            cp_w=280,
        )
        self.assertEqual(src1, "power")
        self.assertAlmostEqual(ri1, 0.75, places=3)
        self.assertAlmostEqual(t1, 112.5, places=1)

        # Priorità 2: training_load Garmin
        t2, ri2, src2 = gt.compute_activity_tss(
            {"duration_s": 3600, "training_load": 84.5, "avg_hr": 155},
            cp_w=280,
        )
        self.assertEqual(src2, "garmin_load")
        self.assertIsNone(ri2)
        self.assertAlmostEqual(t2, 84.5, places=2)

        # Priorità 3: Banister TRIMP / hrTSS -> 60 min @ LTHR == 100 TSS (sia M che F)
        t3_m, _, src3_m = gt.compute_activity_tss(
            {"duration_s": 3600, "avg_hr": 168},
            cp_w=None,
            lthr=168,
            max_hr=190,
            rest_hr=50,
            sex="M",
        )
        self.assertEqual(src3_m, "hr_trimp")
        self.assertAlmostEqual(t3_m, 100.0, places=2)

        t3_f = gt.compute_banister_trimp_hrtss(3600, 168, lthr=168, max_hr=190, rest_hr=50, sex="F")
        self.assertAlmostEqual(t3_f, 100.0, places=2)

    def test_pmc_banister_exponential_series(self):
        # 1 giorno di 100 TSS seguito da riposo
        daily = {"2026-01-01": 100.0}
        series = gt.compute_pmc_series(daily, start_date="2026-01-01", end_date="2026-01-10")
        c_ctl = 1.0 - math.exp(-1.0 / 42.0)
        c_atl = 1.0 - math.exp(-1.0 / 7.0)
        self.assertAlmostEqual(series["2026-01-01"]["ctl"], round(100.0 * c_ctl, 2), places=2)
        self.assertAlmostEqual(series["2026-01-01"]["atl"], round(100.0 * c_atl, 2), places=2)
        self.assertAlmostEqual(
            series["2026-01-01"]["tsb"],
            round(100.0 * c_ctl - 100.0 * c_atl, 2),
            places=2,
        )
        self.assertIsNone(series["2026-01-01"]["ramp7"])
        self.assertIsNotNone(series["2026-01-08"]["ramp7"])
        # CTL < 15 -> ACWR deve restare None
        self.assertIsNone(series["2026-01-01"]["acwr"])


class TestGoldenCheetahThresholds(unittest.TestCase):
    def _build_baseline_wellness(self, target_str: str, hrv_val: float = 65.0, rhr_val: float = 48.0):
        t_dt = date.fromisoformat(target_str)
        well = {}
        for i in range(30, 0, -1):
            ds = (t_dt - timedelta(days=i)).isoformat()
            well[ds] = {
                "hrv_ms": hrv_val + (2.0 if i % 2 == 0 else -2.0),
                "rhr": rhr_val,
                "sleep_h": 7.5,
                "sleep_score": 82,
            }
        return well

    def test_load_alerts_tsb_ramp_acwr(self):
        target = "2026-12-29"
        pmc = {
            "2026-12-27": {"tss": 120, "ctl": 50.0, "atl": 82.0, "tsb": -32.0, "ramp7": 5.0, "acwr": 1.64},
            "2026-12-28": {"tss": 140, "ctl": 52.0, "atl": 85.0, "tsb": -33.0, "ramp7": 6.0, "acwr": 1.63},
            "2026-12-29": {"tss": 100, "ctl": 54.0, "atl": 86.0, "tsb": -32.0, "ramp7": 8.2, "acwr": 1.59},
        }
        well = self._build_baseline_wellness(target)
        well[target] = {"hrv_ms": 64.0, "rhr": 48.0, "sleep_h": 5.0, "sleep_score": 49}
        alerts, insights = gt.evaluate_goldencheetah_thresholds(pmc, well, target)
        codes = {a["code"] for a in alerts}
        self.assertIn("tsb_critical_3d", codes)
        self.assertIn("ramp_high", codes)
        self.assertIn("acwr_high", codes)
        self.assertIn("sleep_critical_post_load", codes)
        self.assertEqual(insights, [])

    def test_hrv_acute_drop_negative_trend_and_supercompensation(self):
        target = "2026-12-29"
        well = self._build_baseline_wellness(target, hrv_val=65.0, rhr_val=46.0)
        # Abbassa HRV negli ultimi 7 giorni per attivare sia drop acuto sia trend 3gg
        for back in range(6, -1, -1):
            ds = (date.fromisoformat(target) - timedelta(days=back)).isoformat()
            well[ds] = {"hrv_ms": 50.0, "rhr": 53.0, "sleep_h": 7.0, "sleep_score": 78}
        pmc = {
            "2026-12-28": {"tss": 40, "ctl": 60.0, "atl": 58.0, "tsb": 2.0, "ramp7": 1.0, "acwr": 0.97},
            "2026-12-29": {"tss": 0, "ctl": 59.0, "atl": 55.0, "tsb": 4.0, "ramp7": 0.5, "acwr": 0.93},
        }
        alerts, _ = gt.evaluate_goldencheetah_thresholds(pmc, well, target)
        codes = {a["code"] for a in alerts}
        self.assertIn("hrv_acute_drop", codes)
        self.assertIn("hrv_negative_trend", codes)

        # Caso supercompensazione
        well_good = self._build_baseline_wellness(target, hrv_val=60.0, rhr_val=46.0)
        well_good[target] = {"hrv_ms": 68.0, "rhr": 45.0, "sleep_h": 8.0, "sleep_score": 90}
        pmc_good = {
            "2026-12-28": {"tss": 40, "ctl": 60.0, "atl": 57.0, "tsb": 3.0, "ramp7": 0.2, "acwr": 0.95},
            "2026-12-29": {"tss": 30, "ctl": 60.5, "atl": 55.0, "tsb": 5.5, "ramp7": 0.5, "acwr": 0.91},
        }
        alerts_g, insights_g = gt.evaluate_goldencheetah_thresholds(pmc_good, well_good, target)
        self.assertEqual(alerts_g, [])
        self.assertEqual([i["code"] for i in insights_g], ["supercompensation"])


class TestGarminPersistenceBackfillAndGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_gm_io_"))
        self.repo = self.tmp / "repo"
        self.cfg = self.tmp / "config"
        self.repo.mkdir()
        self.cfg.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sanitize_and_idempotent_fit_like_write(self):
        act = gt._normalize_activity(
            {
                "activityId": 18492011234,
                "startTimeLocal": "2026-12-29 09:15:00",
                "activityType": {"typeKey": "cycling"},
                "activityName": "Busto Arsizio <script>alert(1)</script> | Ciclismo\nTest",
                "locationName": "Busto Arsizio, VA",
                "distance": 64200,
                "duration": 7960,
                "movingDuration": 7810,
                "elevationGain": 540,
                "averageHR": 146,
                "maxHR": 174,
                "avgPower": 215,
                "normPower": 232,
                "averageSpeed": 8.06,
                "calories": 1580,
                "aerobicTrainingEffect": 3.4,
                "anaerobicTrainingEffect": 1.2,
                "activityTrainingLoad": 118,
            },
            splits={"lapDTOs": [{"distance": 20000, "duration": 2410, "averageSpeed": 8.3, "averageHR": 141, "maxHR": 158, "averagePower": 205, "normalizedPower": 212, "averageBikeCadence": 85, "elevationGain": 120}]},
            hr_zones=[{"zoneNumber": 1, "secsInZone": 840}, {"zoneNumber": 2, "secsInZone": 3120}],
            pwr_zones=[{"zoneNumber": 1, "secsInZone": 1320}],
            cp_w=280,
        )
        self.assertNotIn("<", act["title"])
        self.assertNotIn("|", act["title"])
        m_path, c_path = gt.write_activity_files(act, repo_dir=self.repo)
        # Seconda scrittura idempotente: nessuna riga duplicata
        gt.write_activity_files(act, repo_dir=self.repo)
        m_lines = [ln for ln in m_path.read_text(encoding="utf-8").splitlines() if "18492011234" in ln]
        self.assertEqual(len(m_lines), 1)
        card_txt = c_path.read_text(encoding="utf-8")
        self.assertIn("garmin_id: 18492011234", card_txt)
        self.assertIn("## Laps", card_txt)
        self.assertIn("HR: Z1:14 | Z2:52", card_txt)

    def test_backfill_chronological_checkpoint_and_empty_month_skip(self):
        class FakeGarmin:
            def __init__(self):
                self.calls = []

            def get_activities_by_date(self, start_s, end_s):
                self.calls.append((start_s, end_s))
                if start_s.startswith("2026-11"):
                    return []
                return [{
                    "activityId": 777,
                    "startTimeLocal": "2026-12-05 08:00:00",
                    "activityType": {"typeKey": "running"},
                    "activityName": "Corsa Parco",
                    "distance": 10000,
                    "duration": 3000,
                    "averageHR": 152,
                    "activityTrainingLoad": 65,
                }]

            def get_stats(self, ds):
                if ds.startswith("2026-11"):
                    return {"totalSteps": 0, "restingHeartRate": None}
                return {"totalSteps": 9000, "restingHeartRate": 47, "bodyBatteryLowestValue": 25, "bodyBatteryHighestValue": 90}

            def get_sleep_data(self, ds):
                return {"dailySleepDTO": {"sleepTimeSeconds": 27000, "sleepScores": {"overall": {"value": 85}}}}

            def get_hrv_data(self, ds):
                return {"hrvSummary": {"lastNightAvg": 66, "status": "BALANCED"}}

        fake = FakeGarmin()
        cp_file = self.cfg / "backfill.json"
        cache_file = self.cfg / "pmc.json"

        res1 = gt.run_backfill(
            start_date="2026-11-01",
            end_date="2026-12-06",
            client=fake,
            repo_dir=self.repo,
            cache_file=cache_file,
            checkpoint_file=cp_file,
            request_delay_s=0.0,
        )
        self.assertEqual(res1["processed_months"], ["2026-11", "2026-12"])
        self.assertEqual(res1["total_activities"], 1)
        self.assertTrue((self.repo / "garmin_data" / "wellness" / "2026-12.md").exists())
        self.assertTrue((self.repo / "garmin_data" / "_INDEX.md").exists())

        # Riesecuzione con checkpoint: deve saltare entrambi i mesi
        res2 = gt.run_backfill(
            start_date="2026-11-01",
            end_date="2026-12-06",
            client=fake,
            repo_dir=self.repo,
            cache_file=cache_file,
            checkpoint_file=cp_file,
            request_delay_s=0.0,
        )
        self.assertEqual(res2["skipped_months"], ["2026-11", "2026-12"])
        self.assertEqual(res2["processed_months"], [])

    def test_backoff_retries_on_429(self):
        attempts = {"n": 0}

        def flaky():
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise RuntimeError("HTTP 429 Too Many Requests")
            return "ok"

        with patch("brain.garmin_tools.time.sleep"):
            out = gt._call_with_backoff(flaky, delay_s=0.0)
        self.assertEqual(out, "ok")
        self.assertEqual(attempts["n"], 3)

    def test_worker_garmin_group_and_memory_protection(self):
        explicit = local_worker.select_tools_for_task({"title": "X", "instructions": "Y", "tool_groups": "garmin"})
        names = {t["function"]["name"] for t in explicit}
        self.assertIn("garmin_sync_now", names)
        self.assertIn("garmin_get_status", names)

        inferred = local_worker.select_tools_for_task({"title": "Analisi HRV", "instructions": "Controlla TSB e CTL"})
        self.assertIn("garmin_get_period_summary", {t["function"]["name"] for t in inferred})

        # Protezione scrittura LLM su garmin_data/
        with patch.object(memory_tools, "REPO_DIR", self.repo):
            with self.assertRaises(ValueError):
                memory_tools.write_file("garmin_data/wellness/2026-12.md", "bad", "hack")
            with self.assertRaises(ValueError):
                memory_tools.exec_delete_file("garmin_data/wellness/2026-12.md", "hack")


if __name__ == "__main__":
    unittest.main()
