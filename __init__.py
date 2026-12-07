"""Hermes Agent plugin for povo2.0 promo code queue & +1s ADB automation."""
from __future__ import annotations

import json
from datetime import datetime
import os
from pathlib import Path
import sys
from typing import Any

_POVO_ROOT = os.environ.get("POVO_AUTOMATION_ROOT") or str(Path(__file__).resolve().parent / "scripts")
if _POVO_ROOT not in sys.path:
    sys.path.insert(0, _POVO_ROOT)

import povo_c2_auto as povo


def _paths_from_ctx(ctx: Any) -> tuple[Path, Path, str]:
    state_raw = ctx.get_config("state_file", None)
    lock_raw = ctx.get_config("lock_file", None)
    email_raw = ctx.get_config("account_email", None)
    return povo.resolve_runtime_paths(
        state_file=state_raw if state_raw is not None and str(state_raw).strip() else None,
        lock_file=lock_raw if lock_raw is not None and str(lock_raw).strip() else None,
        account_email=str(email_raw).strip() if email_raw is not None and str(email_raw).strip() else None,
    )


def _status_payload(state_file: Path) -> dict[str, Any]:
    summary = povo.build_status_summary(state_file)
    state = povo.load_state(state_file)
    summary["gws_configured"] = povo.gws_available()
    summary["last_event"] = state.get("last_event")
    summary["error_catalog"] = povo.ERROR_CODE_CATALOG
    return summary


def register(ctx: Any) -> None:
    """Register povo2.0 promo tools, /povo slash command, and CLI subcommand."""
    state_file, lock_file, account_email = _paths_from_ctx(ctx)
    povo.configure_runtime_paths(state_file=state_file, lock_file=lock_file, account_email=account_email)

    def tool_status(args: dict[str, Any], **_kw: Any) -> str:
        return json.dumps(_status_payload(state_file), ensure_ascii=False, indent=2)

    def tool_add_code(args: dict[str, Any], **_kw: Any) -> str:
        code = str(args.get("code", "") or "").strip().upper()
        if not povo.PROMO_CODE_FORMAT_RE.fullmatch(code):
            return json.dumps({"ok": False, "error": "invalid_code_format"}, ensure_ascii=False)
        kind = str(args.get("kind") or povo.infer_code_kind(code)).strip()
        try:
            expires_on = povo.validate_expires_on(args.get("expires_on"))
        except ValueError:
            return json.dumps({"ok": False, "error": "invalid_expires_on"}, ensure_ascii=False)
        source = str(args.get("source_label") or "hermes_plugin").strip()
        with povo.file_lock(lock_file, wait_seconds=20.0):
            state = povo.load_state(state_file)
            if any(c.get("code") == code for c in state["codes"]):
                return json.dumps({"ok": False, "error": "duplicate_code", "code": povo.mask_code(code)}, ensure_ascii=False)
            seq = max([int(c.get("sequence_in_email") or 0) for c in state["codes"]], default=0) + 1
            state["codes"].append(
                {
                    "code": code,
                    "kind": kind,
                    "expires_on": expires_on,
                    "sequence_in_email": seq,
                    "source_label": source[:120],
                    "status": "pending",
                    "last_error_code": None,
                    "last_error_message": None,
                    "discovered_at": datetime.now(povo.JST).isoformat(),
                }
            )
            povo.append_event(state, "manual_add", {"masked_code": povo.mask_code(code), "kind": kind})
            povo.save_state(state_file, state)
        return json.dumps({"ok": True, "masked_code": povo.mask_code(code), "kind": kind, "expires_on": expires_on}, ensure_ascii=False)

    def tool_set_code_status(args: dict[str, Any], **_kw: Any) -> str:
        code = str(args.get("code", "") or "").strip().upper()
        new_status = str(args.get("status", "") or "").strip()
        if new_status not in ("pending", "applied", "used_or_rejected", "expired"):
            return json.dumps({"ok": False, "error": "invalid_status"}, ensure_ascii=False)
        with povo.file_lock(lock_file, wait_seconds=20.0):
            state = povo.load_state(state_file)
            hit = next((c for c in state["codes"] if c.get("code") == code), None)
            if not hit:
                return json.dumps({"ok": False, "error": "code_not_found"}, ensure_ascii=False)
            hit["status"] = new_status
            if new_status == "pending":
                hit["last_error_code"] = None
                hit["last_error_message"] = None
            povo.append_event(state, "manual_status_change", {"masked_code": povo.mask_code(code), "status": new_status})
            povo.save_state(state_file, state)
        return json.dumps({"ok": True, "masked_code": povo.mask_code(code), "status": new_status}, ensure_ascii=False)

    def tool_sync_gmail(args: dict[str, Any], **_kw: Any) -> str:
        with povo.file_lock(lock_file, wait_seconds=60.0):
            gws_res = povo.gws_sync_state_from_gmail(state_file)
            if gws_res is not None:
                return json.dumps(gws_res, ensure_ascii=False, indent=2)
            adb = povo.C2Adb(worker_c2=True)
            adb.connect()
            res = povo.inspect_c2_gmail_and_sync_state(adb, state_file)
            return json.dumps(res, ensure_ascii=False, indent=2)

    def tool_apply_next(args: dict[str, Any], **_kw: Any) -> str:
        dry_run = bool(args.get("dry_run", True))
        force_now = bool(args.get("force_now", True))
        max_tries = int(args.get("max_tries", 11) or 11)
        with povo.file_lock(lock_file, wait_seconds=60.0):
            adb = povo.C2Adb(worker_c2=True)
            adb.connect()
            res = povo.apply_next_unused_code(
                adb,
                state_file,
                account_email=account_email,
                dry_run=dry_run,
                force_now=force_now,
                max_tries_per_cycle=max_tries,
            )
            return json.dumps(res, ensure_ascii=False, indent=2)

    ctx.register_tool(
        name="povo_status",
        toolset="povo_promo",
        schema={
            "name": "povo_status",
            "description": "Show povo2.0 promo code queue counts, next +1s scheduled apply time, last event, and error code meanings.",
            "parameters": {"type": "object", "properties": {}},
        },
        handler=tool_status,
    )
    ctx.register_tool(
        name="povo_add_code",
        toolset="povo_promo",
        schema={
            "name": "povo_add_code",
            "description": "Add a promo/prepaid code to the povo2.0 automation queue.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Promo code (e.g. EXAMPLECODE1234)."},
                    "kind": {"type": "string", "description": "Optional kind: 7d, 24h, 3d, 6h, 2h."},
                    "expires_on": {"type": "string", "description": "Optional input deadline YYYY-MM-DD."},
                    "source_label": {"type": "string", "description": "Optional source label."},
                },
                "required": ["code"],
            },
        },
        handler=tool_add_code,
    )
    ctx.register_tool(
        name="povo_set_code_status",
        toolset="povo_promo",
        schema={
            "name": "povo_set_code_status",
            "description": "Update a queued povo2.0 promo code status (pending, applied, used_or_rejected, expired).",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Full promo code."},
                    "status": {"type": "string", "enum": ["pending", "applied", "used_or_rejected", "expired"]},
                },
                "required": ["code", "status"],
            },
        },
        handler=tool_set_code_status,
    )
    ctx.register_tool(
        name="povo_sync_gmail",
        toolset="povo_promo",
        schema={
            "name": "povo_sync_gmail",
            "description": "Sync active topping expiry and new promo codes from Gmail (prefers Hermes Google Workspace API, falls back to C2 Gmail).",
            "parameters": {"type": "object", "properties": {}},
        },
        handler=tool_sync_gmail,
    )
    ctx.register_tool(
        name="povo_apply_next",
        toolset="povo_promo",
        schema={
            "name": "povo_apply_next",
            "description": "Run povo2.0 promo code staging/application on C2 via ADB Tunnel. Defaults to dry_run=true for safety.",
            "parameters": {
                "type": "object",
                "properties": {
                    "dry_run": {"type": "boolean", "description": "If true (default), stage and verify input without tapping apply."},
                    "force_now": {"type": "boolean", "description": "If true (default), bypass next_apply_at wait."},
                    "max_tries": {"type": "integer", "description": "Max candidate codes to try in one cycle (default 11)."},
                },
            },
        },
        handler=tool_apply_next,
    )

    # --- Slash Command (/povo) ---
    def slash_handler(raw_args: str) -> str:
        parts = raw_args.strip().split()
        sub = parts[0].lower() if parts else "status"
        if sub == "add" and len(parts) >= 2:
            return tool_add_code({"code": parts[1], "expires_on": parts[2] if len(parts) >= 3 else ""})
        if sub == "errors":
            lines = [f"- {k}: {v['label']} — {v['action']}" for k, v in povo.ERROR_CODE_CATALOG.items()]
            return "\n".join(lines)
        if sub == "sync":
            return tool_sync_gmail({})
        if sub == "dry-run":
            return tool_apply_next({"dry_run": True, "force_now": True})
        s = _status_payload(state_file)
        counts = s["counts"]
        return (
            f"povo2.0 Promo ({s['account_email']})\n"
            f"- 適用中終了: {s['active_data_ends_at']}\n"
            f"- 次回+1s予定: {s['next_apply_at']} (事前準備 {s['prewarm_seconds']}s前)\n"
            f"- キュー: pending={counts['pending']} / applied={counts['applied']} / used={counts['used_or_rejected']} / expired={counts['expired']}\n"
            f"- in_flight: {s['has_in_flight']} | GWS連携: {s['gws_configured']}"
        )

    ctx.register_command("povo", slash_handler, description="povo2.0 promo status/add/errors/sync/dry-run")
