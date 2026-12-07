"""hermes-plugin-povo-promo の環境変数・状態管理・エラー分類・安全性ロジックの単体テスト。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib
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
            # load_state() 経由で往復復元を検証する
            reloaded = povo.load_state(state_file)
            self.assertEqual(len(reloaded["codes"]), 1)
            self.assertEqual(reloaded["codes"][0]["code"], "EXAMPLECODE1234")
            self.assertEqual(reloaded["codes"][0]["status"], "pending")

            # 8文字コードでも先頭・末尾を全文露出しないこと
            self.assertEqual(povo.mask_code("1234567"), "***")
            self.assertEqual(povo.mask_code("ABCD1234"), "AB***34")
            self.assertEqual(povo.mask_code("EXAMPLECODE1234"), "EXAM***234")

    def test_error_code_classification_prioritizes_6007_and_rejects_reset_only_applied(self) -> None:
        # 背景に「利用中」の文字があっても 6007 が優先されること
        used_res = povo.classify_povo_promo_result("現在利用中の回線です\nコードが正しくありません（6007）")
        self.assertEqual(used_res["category"], "used_or_invalid")
        self.assertEqual(used_res["error_code"], "6007")

        overlap_res = povo.classify_povo_promo_result("現在ご利用中のため終了した後にご利用ください")
        self.assertEqual(overlap_res["category"], "active_overlap")
        self.assertEqual(overlap_res["error_code"], "ACTIVE_OVERLAP")

        # 6008 と「利用できません」が混在するエラーでも 6008 の重複扱いを維持すること
        overlap_with_generic = povo.classify_povo_promo_result(
            "現在別のデータ使い放題を利用中のため、6008: このプロモコードは現在利用できません"
        )
        self.assertEqual(overlap_with_generic["category"], "active_overlap")
        self.assertEqual(overlap_with_generic["error_code"], "6008")

        # 汎用的な無効文言のみの場合は used_or_invalid に分類されること
        generic_invalid = povo.classify_povo_promo_result("入力されたプロモコードは利用できません")
        self.assertEqual(generic_invalid["category"], "used_or_invalid")
        self.assertEqual(generic_invalid["error_code"], "6007")

        # 入力欄が空に戻っただけでは applied にしない（unknown -> in_flight 保持）
        fake_nodes = [
            {"pkg": povo.POVO_PKG, "id": "com.kddi.kdla.jp:id/promo_code_input_text", "text": "", "enabled": True},
        ]
        ambiguous = povo.classify_povo_promo_result("プロモコード入力", after_nodes=fake_nodes, submitted_code="EXAMPLECODE1")
        self.assertEqual(ambiguous["category"], "unknown")

    def test_30d_kind_inference_and_schedule(self) -> None:
        self.assertEqual(povo.infer_code_kind("PUL24H30DABCDE", "30日間キャンペーン案内"), "24h")
        self.assertEqual(povo.infer_code_kind("PUL30DABCDE12"), "30d")
        self.assertEqual(povo.infer_code_kind("CUSTOMCODE99", "データ使い放題（30日間）"), "30d")
        base = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone(timedelta(hours=9)))
        due = povo.compute_next_apply_after_success(base, "30d", post_expiry_seconds=1)
        self.assertEqual(due, datetime(2026, 12, 31, 10, 0, 1, tzinfo=timezone(timedelta(hours=9))))

    def test_dashboard_job_thread_resets_running_on_config_error(self) -> None:
        import importlib.util
        import types

        class _DummyRouter:
            def _decorator(self, *args: object, **kwargs: object) -> object:
                return lambda fn: fn

            get = post = delete = put = patch = _decorator

        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.APIRouter = _DummyRouter
        fake_fastapi.HTTPException = Exception
        fake_pydantic = types.ModuleType("pydantic")
        fake_pydantic.BaseModel = object
        fake_pydantic.Field = lambda *args, **kwargs: kwargs.get("default")

        api_path = Path(__file__).resolve().parent.parent / "dashboard" / "api.py"
        spec = importlib.util.spec_from_file_location("test_povo_dashboard_api", api_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"fastapi": fake_fastapi, "pydantic": fake_pydantic}):
            spec.loader.exec_module(mod)

        mod.JOB_STATE["running"] = True
        mod.JOB_STATE["last_error"] = None
        mod.JOB_STATE["finished_at"] = None
        with patch.object(mod, "_get_paths", side_effect=povo.PovoAutomationError("broken_config")):
            mod._run_job_thread("sync-queue")
        self.assertFalse(mod.JOB_STATE["running"])
        self.assertIn("broken_config", str(mod.JOB_STATE["last_error"]))
        self.assertIsNotNone(mod.JOB_STATE["finished_at"])

    def test_reconcile_does_not_overwrite_next_apply_from_older_notice(self) -> None:
        jst = timezone(timedelta(hours=9))
        now = datetime(2026, 12, 7, 10, 0, 0, tzinfo=jst)
        state = povo.load_state(Path("/tmp/nonexistent-povo-test.json"))
        state["active_data_ends_at"] = datetime(2026, 12, 7, 18, 0, 0, tzinfo=jst).isoformat()
        state["next_apply_at"] = datetime(2026, 12, 7, 18, 0, 1, tzinfo=jst).isoformat()
        older_notice = datetime(2026, 12, 7, 12, 0, 0, tzinfo=jst)
        povo.reconcile_gmail_findings_into_state(
            state,
            extracted_entries=[],
            active_ends_at=older_notice,
            now=now,
        )
        self.assertEqual(state["next_apply_at"], datetime(2026, 12, 7, 18, 0, 1, tzinfo=jst).isoformat())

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
