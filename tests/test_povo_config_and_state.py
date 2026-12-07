"""hermes-plugin-povo-promo の環境変数・状態管理・エラー分類の単体テスト。"""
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


class PovoConfigAndStateTests(unittest.TestCase):
    def test_defaults_have_no_hardcoded_secrets(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            reloaded = importlib.reload(povo)
            self.assertEqual(reloaded.C2_SERIAL, "")
            self.assertEqual(reloaded.DEFAULT_EMAIL, "")
            self.assertTrue(str(reloaded.DEFAULT_STATE_FILE).endswith("state.json"))
        importlib.reload(povo)

    def test_env_overrides_are_respected(self) -> None:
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
        importlib.reload(povo)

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


if __name__ == "__main__":
    unittest.main()
