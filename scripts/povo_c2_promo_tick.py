#!/usr/bin/env python3
"""Hermes cron (--no-agent) runner for povo2.0 +1s promo code automation on Android."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
from typing import Any

_SCRIPT_DIR = os.environ.get("POVO_AUTOMATION_ROOT") or str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import povo_c2_auto as povo


def run_tick(
    *,
    now: datetime | None = None,
    state_path: Path | None = None,
    lock_path: Path | None = None,
    account_email: str | None = None,
    adb_factory: Any = None,
) -> tuple[int, dict[str, Any] | None]:
    """Execute one cron tick: sync Gmail when due (outside prewarm) and apply code if due."""
    resolved_state, resolved_lock, resolved_email = povo.resolve_runtime_paths(
        state_file=state_path,
        lock_file=lock_path,
        account_email=account_email,
    )
    current_now = (now or datetime.now(povo.JST)).astimezone(povo.JST)
    with povo.file_lock(resolved_lock, wait_seconds=30.0):
        state = povo.load_state(resolved_state)
        prewarm_s = int(state.get("prewarm_seconds", 210))
        next_raw = state.get("next_apply_at")
        rem: float | None = None
        if isinstance(next_raw, str) and next_raw.strip():
            rem = (datetime.fromisoformat(next_raw).astimezone(povo.JST) - current_now).total_seconds()

        pending_cnt = sum(1 for c in state.get("codes", []) if c.get("status") == "pending")
        # 予定未設定 (rem is None) またはキュー空のときは事前準備ウィンドウとみなさず、初回同期を許可する
        in_prewarm = pending_cnt > 0 and rem is not None and rem <= prewarm_s

        # Periodic Gmail sync (every 6h, only outside prewarm window; prefers GWS API and falls back to device Gmail)
        last_sync_raw = state.get("last_sync_at")
        need_sync = True
        if isinstance(last_sync_raw, str) and last_sync_raw.strip():
            elapsed_h = (current_now - datetime.fromisoformat(last_sync_raw).astimezone(povo.JST)).total_seconds() / 3600.0
            need_sync = elapsed_h >= 6.0

        adb = adb_factory() if adb_factory is not None else povo.C2Adb(worker_c2=True)
        if need_sync and not in_prewarm:
            sync_res = povo.gws_sync_state_from_gmail(resolved_state)
            if sync_res is None:
                try:
                    adb.connect()
                    sync_res = povo.inspect_c2_gmail_and_sync_state(adb, resolved_state)
                except Exception as exc:
                    return 1, {
                        "at": current_now.isoformat(),
                        "error": f"gmail_sync_failed:{exc.__class__.__name__}:{exc}",
                    }
            state = povo.load_state(resolved_state)
            pending_cnt = sum(1 for c in state.get("codes", []) if c.get("status") == "pending")
            next_raw = state.get("next_apply_at")
            rem = (
                (datetime.fromisoformat(next_raw).astimezone(povo.JST) - current_now).total_seconds()
                if isinstance(next_raw, str) and next_raw.strip()
                else None
            )
            in_prewarm = pending_cnt > 0 and rem is not None and rem <= prewarm_s

        # キューに未使用コードがあり、予定時刻が未設定または事前準備ウィンドウ内の場合のみ適用を試行する
        should_apply = pending_cnt > 0 and (rem is None or in_prewarm)
        if not should_apply:
            return 0, None

        adb.connect()
        eff_email = (resolved_email or str(state.get("account_email") or "")).strip()
        res = povo.apply_next_unused_code(
            adb,
            resolved_state,
            account_email=eff_email,
            stage_until_due=True,
        )
        if res.get("status") in ("not_in_prewarm_window", "not_due_yet"):
            return 0, None
        err_meta = povo.explain_error_code(res.get("error_code")) if res.get("error_code") else None
        out: dict[str, Any] = {"at": current_now.isoformat(), "result": res}
        if err_meta:
            out["error_meaning"] = err_meta
        rc = 0 if res.get("status") in ("applied", "active_overlap_preserved_pending", "queue_empty") else 1
        return rc, out


def main() -> int:
    rc, out = run_tick()
    if out is not None:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
