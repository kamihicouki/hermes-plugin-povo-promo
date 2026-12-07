#!/usr/bin/env python3
"""Hermes cron (--no-agent) runner for povo2.0 +1s promo code automation on Android."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys

_SCRIPT_DIR = os.environ.get("POVO_AUTOMATION_ROOT") or str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import povo_c2_auto as povo

STATE_PATH = povo.DEFAULT_STATE_FILE
LOCK_PATH = povo.DEFAULT_LOCK_FILE


def main() -> int:
    now = datetime.now(povo.JST)
    with povo.file_lock(LOCK_PATH, wait_seconds=30.0):
        state = povo.load_state(STATE_PATH)
        prewarm_s = int(state.get("prewarm_seconds", 210))
        next_raw = state.get("next_apply_at")
        rem = None
        if isinstance(next_raw, str) and next_raw:
            rem = (datetime.fromisoformat(next_raw).astimezone(povo.JST) - now).total_seconds()

        in_prewarm = rem is None or rem <= prewarm_s

        # Periodic Gmail sync (every 6h, only outside prewarm window; uses Hermes GWS API if authenticated)
        last_sync_raw = state.get("last_sync_at")
        need_sync = True
        if isinstance(last_sync_raw, str) and last_sync_raw:
            elapsed_h = (now - datetime.fromisoformat(last_sync_raw).astimezone(povo.JST)).total_seconds() / 3600.0
            need_sync = elapsed_h >= 6.0

        adb = povo.C2Adb(worker_c2=True)
        if need_sync and not in_prewarm:
            gws_res = povo.gws_sync_state_from_gmail(STATE_PATH)
            if gws_res is not None:
                state = povo.load_state(STATE_PATH)

        pending_cnt = sum(1 for c in state.get("codes", []) if c.get("status") == "pending")
        if pending_cnt == 0 or not in_prewarm:
            return 0  # Silent no-op tick

        adb.connect()
        res = povo.apply_next_unused_code(
            adb,
            STATE_PATH,
            account_email=state.get("account_email", povo.DEFAULT_EMAIL),
            stage_until_due=True,
        )
        if res.get("status") in ("not_in_prewarm_window", "not_due_yet"):
            return 0
        err_meta = povo.explain_error_code(res.get("error_code")) if res.get("error_code") else None
        out = {"at": now.isoformat(), "result": res}
        if err_meta:
            out["error_meaning"] = err_meta
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if res.get("status") in ("applied", "active_overlap_preserved_pending", "queue_empty") else 1


if __name__ == "__main__":
    raise SystemExit(main())
