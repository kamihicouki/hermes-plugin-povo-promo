"""FastAPI backend routes for the Hermes Dashboard povo2.0 Promo plugin.

Mounted automatically by Hermes Dashboard under ``/api/plugins/povo-promo/``.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import os
from pathlib import Path
import sys
import threading
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

_POVO_ROOT = os.environ.get("POVO_AUTOMATION_ROOT") or str(Path(__file__).resolve().parent.parent / "scripts")
if _POVO_ROOT not in sys.path:
    sys.path.insert(0, _POVO_ROOT)

import povo_c2_auto as povo

router = APIRouter()

STATE_PATH = povo.DEFAULT_STATE_FILE
LOCK_PATH = povo.DEFAULT_LOCK_FILE

JOB_LOCK = threading.Lock()
JOB_STATE: dict[str, Any] = {
    "running": False,
    "name": None,
    "started_at": None,
    "finished_at": None,
    "last_result": None,
    "last_error": None,
}


class AddCodeRequest(BaseModel):
    code: str = Field(..., min_length=8, max_length=32)
    kind: str = Field(default="", max_length=16)
    expires_on: str | None = Field(default=None, max_length=32)
    source_label: str = Field(default="hermes_dashboard", max_length=120)


class StatusChangeRequest(BaseModel):
    code: str = Field(..., min_length=8, max_length=32)
    status: str = Field(..., pattern="^(pending|applied|used_or_rejected|expired)$")


class DeleteCodeRequest(BaseModel):
    code: str = Field(..., min_length=8, max_length=32)


class ConfigUpdateRequest(BaseModel):
    post_expiry_seconds: int | None = Field(default=None, ge=1, le=300)
    prewarm_seconds: int | None = Field(default=None, ge=30, le=900)
    next_apply_at: str | None = Field(default=None, max_length=64)


class JobTriggerRequest(BaseModel):
    name: str = Field(..., pattern="^(sync-queue|auto-login|dry-run|apply-now)$")


def _probe_c2_target() -> str | None:
    try:
        adb = povo.C2Adb(worker_c2=True)
        return adb.connect()
    except Exception:
        return None


def _run_job_thread(name: str) -> None:
    try:
        with povo.file_lock(LOCK_PATH, wait_seconds=60.0):
            if name == "sync-queue":
                gws_res = povo.gws_sync_state_from_gmail(STATE_PATH)
                if gws_res is not None:
                    res = gws_res
                else:
                    adb = povo.C2Adb(worker_c2=True)
                    adb.connect()
                    res = povo.inspect_c2_gmail_and_sync_state(adb, STATE_PATH)
            else:
                adb = povo.C2Adb(worker_c2=True)
                adb.connect()
                if name == "auto-login":
                    was = adb.wake_and_unlock()
                    try:
                        res = povo.ensure_povo_logged_in(adb)
                    finally:
                        adb.restore_sleep(was)
                elif name == "dry-run":
                    res = povo.apply_next_unused_code(adb, STATE_PATH, dry_run=True, force_now=True)
                elif name == "apply-now":
                    res = povo.apply_next_unused_code(adb, STATE_PATH, dry_run=False, force_now=True)
                else:
                    res = {"status": "unknown_job"}
        JOB_STATE["last_result"] = res
        JOB_STATE["last_error"] = None
    except Exception as exc:
        JOB_STATE["last_error"] = f"{exc.__class__.__name__}: {exc}"
    finally:
        JOB_STATE["running"] = False
        JOB_STATE["finished_at"] = datetime.now(povo.JST).isoformat()


@router.get("/state")
async def get_state() -> dict[str, Any]:
    state = povo.load_state(STATE_PATH)
    c2_target = await asyncio.to_thread(_probe_c2_target)
    return {
        "state": state,
        "job": JOB_STATE,
        "error_catalog": povo.ERROR_CODE_CATALOG,
        "gws_configured": povo.gws_available(),
        "c2_adb_target": c2_target,
    }


@router.post("/codes/add")
async def add_code(req: AddCodeRequest) -> dict[str, Any]:
    code = req.code.strip().upper()
    if not povo.PROMO_CODE_FORMAT_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="プロモコード形式が不正です（英数字8〜24文字）")
    kind = req.kind.strip() or povo.infer_code_kind(code)
    expires_on = (req.expires_on or "").strip() or None
    with povo.file_lock(LOCK_PATH, wait_seconds=20.0):
        state = povo.load_state(STATE_PATH)
        if any(c.get("code") == code for c in state["codes"]):
            raise HTTPException(status_code=409, detail="すでに登録済みのコードです")
        seq = max([int(c.get("sequence_in_email") or 0) for c in state["codes"]], default=0) + 1
        state["codes"].append(
            {
                "code": code,
                "kind": kind,
                "expires_on": expires_on,
                "sequence_in_email": seq,
                "source_label": req.source_label[:120],
                "status": "pending",
                "last_error_code": None,
                "last_error_message": None,
                "discovered_at": datetime.now(povo.JST).isoformat(),
            }
        )
        povo.append_event(state, "dashboard_add", {"masked_code": povo.mask_code(code), "kind": kind})
        povo.save_state(STATE_PATH, state)
    return {"ok": True, "masked_code": povo.mask_code(code)}


@router.post("/codes/status")
async def set_code_status(req: StatusChangeRequest) -> dict[str, Any]:
    code = req.code.strip().upper()
    with povo.file_lock(LOCK_PATH, wait_seconds=20.0):
        state = povo.load_state(STATE_PATH)
        hit = next((c for c in state["codes"] if c.get("code") == code), None)
        if not hit:
            raise HTTPException(status_code=404, detail="対象コードが見つかりません")
        hit["status"] = req.status
        if req.status == "pending":
            hit["last_error_code"] = None
            hit["last_error_message"] = None
        povo.append_event(state, "dashboard_status_change", {"masked_code": povo.mask_code(code), "status": req.status})
        povo.save_state(STATE_PATH, state)
    return {"ok": True}


@router.post("/codes/delete")
async def delete_code(req: DeleteCodeRequest) -> dict[str, Any]:
    code = req.code.strip().upper()
    with povo.file_lock(LOCK_PATH, wait_seconds=20.0):
        state = povo.load_state(STATE_PATH)
        before = len(state["codes"])
        state["codes"] = [c for c in state["codes"] if c.get("code") != code]
        if len(state["codes"]) == before:
            raise HTTPException(status_code=404, detail="対象コードが見つかりません")
        povo.append_event(state, "dashboard_delete", {"masked_code": povo.mask_code(code)})
        povo.save_state(STATE_PATH, state)
    return {"ok": True}


@router.post("/config")
async def update_config(req: ConfigUpdateRequest) -> dict[str, Any]:
    with povo.file_lock(LOCK_PATH, wait_seconds=20.0):
        state = povo.load_state(STATE_PATH)
        if req.post_expiry_seconds is not None:
            state["post_expiry_seconds"] = req.post_expiry_seconds
        if req.prewarm_seconds is not None:
            state["prewarm_seconds"] = req.prewarm_seconds
        if req.next_apply_at is not None:
            val = req.next_apply_at.strip()
            if val:
                state["next_apply_at"] = datetime.fromisoformat(val).astimezone(povo.JST).isoformat()
            else:
                state["next_apply_at"] = None
        povo.append_event(
            state,
            "dashboard_config_update",
            {
                "post_expiry_seconds": state.get("post_expiry_seconds"),
                "prewarm_seconds": state.get("prewarm_seconds"),
                "next_apply_at": state.get("next_apply_at"),
            },
        )
        povo.save_state(STATE_PATH, state)
    return {"ok": True}


@router.post("/clear-in-flight")
async def clear_in_flight() -> dict[str, Any]:
    with povo.file_lock(LOCK_PATH, wait_seconds=20.0):
        state = povo.load_state(STATE_PATH)
        state["in_flight"] = None
        povo.append_event(state, "dashboard_clear_in_flight", {})
        povo.save_state(STATE_PATH, state)
    return {"ok": True}


@router.post("/job")
async def trigger_job(req: JobTriggerRequest) -> dict[str, Any]:
    with JOB_LOCK:
        if JOB_STATE["running"]:
            raise HTTPException(status_code=409, detail="別のジョブが実行中です")
        JOB_STATE["running"] = True
        JOB_STATE["name"] = req.name
        JOB_STATE["started_at"] = datetime.now(povo.JST).isoformat()
        JOB_STATE["finished_at"] = None
        JOB_STATE["last_error"] = None
        threading.Thread(target=_run_job_thread, args=(req.name,), daemon=True).start()
    return {"ok": True, "started": req.name}
