"""hermes-plugin-povo-promo の環境変数・状態管理・エラー分類・安全性ロジックの単体テスト。"""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
import povo_c2_auto as povo  # noqa: E402
import povo_c2_promo_tick as tick  # noqa: E402


class PovoConfigAndStateTests(unittest.TestCase):
    def test_defaults_have_no_hardcoded_secrets(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            reloaded = importlib.reload(povo)
            self.assertEqual(reloaded.C2_SERIAL, "")
            self.assertEqual(reloaded.DEFAULT_EMAIL, "")
            self.assertTrue(str(reloaded.DEFAULT_STATE_FILE).endswith("state.json"))
        importlib.reload(povo)

    def test_env_overrides_and_configure_runtime_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "POVO_ADB_SERIAL": "EXAMPLE_SERIAL_01",
                "POVO_ACCOUNT_EMAIL": "user@example.com",
                "POVO_PROMO_STATE_FILE": str(Path(tmp) / "custom_state.json"),
                "POVO_PROMO_LOCK_FILE": str(Path(tmp) / "custom.lock"),
                "POVO_ADB_TARGET": "127.0.0.1:15409",
                "POVO_ADB_PORTS": "15401,15409",
            }
            with patch.dict(os.environ, env, clear=False):
                reloaded = importlib.reload(povo)
                self.assertEqual(reloaded.C2_SERIAL, "EXAMPLE_SERIAL_01")
                self.assertEqual(reloaded.DEFAULT_EMAIL, "user@example.com")
                self.assertEqual(reloaded.DEFAULT_STATE_FILE, Path(tmp) / "custom_state.json")
                adb = reloaded.C2Adb(worker_c2=True)
                self.assertEqual(adb.endpoint, "127.0.0.1:15409")
                self.assertEqual(adb.serial, "EXAMPLE_SERIAL_01")

                reloaded.configure_runtime_paths(
                    state_file=Path(tmp) / "plugin_state.json",
                    lock_file=Path(tmp) / "plugin.lock",
                )
                sp, lp, _ = reloaded.resolve_runtime_paths()
                self.assertEqual(sp, Path(tmp) / "plugin_state.json")
                self.assertEqual(lp, Path(tmp) / "plugin.lock")
                reloaded._RUNTIME_OVERRIDES.clear()
        importlib.reload(povo)

    def test_validate_expires_on_rejects_invalid_calendar_dates(self) -> None:
        self.assertIsNone(povo.validate_expires_on(None))
        self.assertIsNone(povo.validate_expires_on("   "))
        self.assertEqual(povo.validate_expires_on("2027-03-15"), "2027-03-15")
        with self.assertRaises(ValueError):
            povo.validate_expires_on("2027-02-30")
        with self.assertRaises(ValueError):
            povo.validate_expires_on("not-a-date")

    def test_point_in_bounds_blocks_entire_button_area(self) -> None:
        wide_button = "[100,1000][700,1150]"
        # 中心 (400, 1075) から 250px 離れた端のタップも確実に拒否されること
        self.assertTrue(povo.C2Adb.point_in_bounds(150, 1075, wide_button))
        self.assertTrue(povo.C2Adb.point_in_bounds(690, 1140, wide_button))
        self.assertFalse(povo.C2Adb.point_in_bounds(150, 500, wide_button))

    def test_save_and_load_state_roundtrip_and_mask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            state = povo.load_state(state_file)
            state["codes"].append(
                {
                    "code": "EXAMPLECODE1234",
                    "kind": "24h",
                    "expires_on": "2027-03-31",
                    "sequence_in_email": 1,
                    "source_label": "unit_test",
                    "status": "pending",
                }
            )
            povo.save_state(state_file, state)
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(loaded["codes"][0]["code"], "EXAMPLECODE1234")
            self.assertEqual(povo.mask_code("EXAMPLECODE1234"), "EXAMP***234")

    def test_error_code_classification(self) -> None:
        used_res = povo.classify_povo_promo_result("コードが正しくありません（6007）")
        self.assertEqual(used_res["category"], "used_or_invalid")
        self.assertEqual(used_res["error_code"], "6007")

        overlap_res = povo.classify_povo_promo_result("現在ご利用中のため終了した後にご利用ください")
        self.assertEqual(overlap_res["category"], "active_overlap")
        self.assertEqual(overlap_res["error_code"], "ACTIVE_OVERLAP")

    def test_cron_tick_runs_initial_sync_when_next_apply_is_none(self) -> None:
        class _DummyAdb:
            def connect(self) -> str:
                return "127.0.0.1:15401"

        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "state.json"
            lf = Path(tmp) / "povo.lock"
            povo.save_state(sf, povo.load_state(sf))
            sync_calls: list[Path] = []

            def fake_sync(path: Path, **kw: object) -> dict[str, object]:
                sync_calls.append(path)
                return {"added": 0}

            with patch.object(povo, "gws_sync_state_from_gmail", side_effect=fake_sync):
                rc, out = tick.run_tick(state_path=sf, lock_path=lf, adb_factory=_DummyAdb)
            self.assertEqual(rc, 0)
            self.assertIsNone(out)
            self.assertEqual(sync_calls, [sf])


if __name__ == "__main__":
    unittest.main()
