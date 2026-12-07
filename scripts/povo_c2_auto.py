#!/usr/bin/env python3
"""Standalone Android ADB automation for povo2.0 promo code management.

Key features:
- IME-safe ASCII input (`ime_ascii_guard` + `type_ascii_verified` with XML readback).
- +1s precision Pre-Warm & Stage: wakes device before expiry, ensures login,
  navigates to promo screen, pre-fills code, verifies readback, and taps "利用する"
  at `active_ends_at + 1s`.
- Error-code classification: distinguishes `active_overlap` (previous promo still active ->
  keep pending & retry), `expired`, `used_or_invalid` (6007 -> skip to next), and `temporary_error`.
- Full unattended login for both Fresh Login (Terms/Privacy/Permission/bLogin/Gmail OTP)
  and Existing Session paths.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import date, datetime, time as dt_time, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator
import xml.etree.ElementTree as ET

JST = timezone(timedelta(hours=9))
C2_SERIAL = os.environ.get("POVO_ADB_SERIAL", "").strip()
DEFAULT_EMAIL = os.environ.get("POVO_ACCOUNT_EMAIL", "").strip()
POVO_PKG = "com.kddi.kdla.jp"
POVO_ACT = "com.kddi.kdla.jp/com.circles.selfcare.v2.splash.LaunchActivity"
GMAIL_PKG = "com.google.android.gm"
GMAIL_ACT = "com.google.android.gm/.ConversationListActivityGmail"

GBOARD_IME = "com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME"
VOICE_IME = (
    "com.google.android.tts/"
    "com.google.android.apps.speech.tts.googletts.settings.asr.voiceime.VoiceInputMethodService"
)

BASE_DIR = Path(__file__).resolve().parent
USER_HOME = Path.home()
HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(USER_HOME / ".hermes"))).expanduser()
DEFAULT_STATE_FILE = Path(
    os.environ.get("POVO_PROMO_STATE_FILE", str(HERMES_HOME / "state" / "povo-promo" / "state.json"))
).expanduser()
DEFAULT_LOCK_FILE = Path(
    os.environ.get("POVO_PROMO_LOCK_FILE", str(HERMES_HOME / "state" / "povo-promo" / "povo.lock"))
).expanduser()
LAUNCHD_LABEL = "dev.povo.c2-promo-daemon"
LAUNCHD_PLIST_PATH = USER_HOME / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
GWS_PYTHON = HERMES_HOME / "google-workspace-venv" / "bin" / "python"
GWS_API_SCRIPT = HERMES_HOME / "skills" / "productivity" / "google-workspace" / "scripts" / "google_api.py"
GWS_TOKEN_FILE = HERMES_HOME / "google_token.json"

PROMO_CODE_FORMAT_RE = re.compile(r"^[A-Z0-9-]{8,24}$")
NUMBERED_CODE_RE = re.compile(r"(\d+)\s*個目[\s|：:\n\r]*([A-Z0-9-]{8,24})\b")
LABELED_CODE_RE = re.compile(
    r"(?:プロモコード|プリペイドコード|トレードコード|特典コード|コード)"
    r"\s*(?:は[、,\s]*|[：:]\s*)([A-Z0-9-]{8,24})(?=\s*(?:です|となります|\||$|\n|\r))"
)
PREFIXED_CODE_RE = re.compile(r"\b(P?UL(?:24H|6H|2H|3D|7D|30D)[A-Z0-9]{5,16})\b")
EXPIRY_DATE_RE = re.compile(
    r"(?:入力期限|利用期限)[^0-9]{0,30}(\d{4})\s*[年/-]\s*(\d{1,2})\s*[月/-]\s*(\d{1,2})"
)
ACTIVE_END_RE = re.compile(
    r"有効期限が\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})時(\d{1,2})分\s*に終了"
)
OTP_6DIGIT_RE = re.compile(r"\b(\d{6})\b")
ERROR_CODE_RE = re.compile(r"[（(]\s*([A-Z0-9_-]{3,16})\s*[)）]")


class PovoAutomationError(RuntimeError):
    """Base exception for C2 povo2.0 automation."""


def mask_code(code: str) -> str:
    cleaned = code.strip()
    if len(cleaned) <= 7:
        return "***"
    if len(cleaned) <= 10:
        return f"{cleaned[:2]}***{cleaned[-2:]}"
    return f"{cleaned[:4]}***{cleaned[-3:]}"


def validate_expires_on(raw: str | None) -> str | None:
    """Validate optional YYYY-MM-DD expiry date string as an existing calendar date."""
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        raise ValueError(f"invalid_expires_on_format:{cleaned}")
    # date.fromisoformat validates real calendar dates (rejects e.g. 2027-02-30)
    parsed = date.fromisoformat(cleaned)
    return parsed.isoformat()


_RUNTIME_OVERRIDES: dict[str, str] = {}


def configure_runtime_paths(
    *,
    state_file: str | Path | None = None,
    lock_file: str | Path | None = None,
    account_email: str | None = None,
) -> None:
    """Register plugin-configured runtime paths so Dashboard and tools share the same store."""
    if state_file is not None and str(state_file).strip():
        _RUNTIME_OVERRIDES["state_file"] = str(state_file).strip()
    if lock_file is not None and str(lock_file).strip():
        _RUNTIME_OVERRIDES["lock_file"] = str(lock_file).strip()
    if account_email is not None and str(account_email).strip():
        _RUNTIME_OVERRIDES["account_email"] = str(account_email).strip()


def _read_hermes_plugin_config() -> dict[str, Any]:
    cfg_path = HERMES_HOME / "config.yaml"
    if not cfg_path.is_file():
        return {}
    try:
        import yaml  # type: ignore[import-untyped]

        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PovoAutomationError(f"failed_reading_hermes_config:{cfg_path}:{exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise PovoAutomationError(f"invalid_hermes_config_root:{cfg_path}")
    plugins = loaded.get("plugins") or {}
    if not isinstance(plugins, dict):
        return {}
    entries = plugins.get("entries") if isinstance(plugins.get("entries"), dict) else {}
    if isinstance(entries.get("povo-promo"), dict):
        sub = entries["povo-promo"].get("config") or entries["povo-promo"]
        return sub if isinstance(sub, dict) else {}
    if isinstance(plugins.get("povo-promo"), dict):
        sub = plugins["povo-promo"].get("config") or plugins["povo-promo"]
        return sub if isinstance(sub, dict) else {}
    return {}


def resolve_runtime_paths(
    *,
    state_file: str | Path | None = None,
    lock_file: str | Path | None = None,
    account_email: str | None = None,
) -> tuple[Path, Path, str]:
    """Resolve (state_path, lock_path, account_email) consistently across plugin, Dashboard, and cron."""
    plugin_cfg = _read_hermes_plugin_config()
    eff_state = (
        str(state_file).strip()
        if state_file is not None and str(state_file).strip()
        else _RUNTIME_OVERRIDES.get("state_file")
        or os.environ.get("POVO_PROMO_STATE_FILE", "").strip()
        or str(plugin_cfg.get("state_file") or "").strip()
        or str(DEFAULT_STATE_FILE)
    )
    eff_lock = (
        str(lock_file).strip()
        if lock_file is not None and str(lock_file).strip()
        else _RUNTIME_OVERRIDES.get("lock_file")
        or os.environ.get("POVO_PROMO_LOCK_FILE", "").strip()
        or str(plugin_cfg.get("lock_file") or "").strip()
        or str(DEFAULT_LOCK_FILE)
    )
    eff_email = (
        str(account_email).strip()
        if account_email is not None and str(account_email).strip()
        else _RUNTIME_OVERRIDES.get("account_email")
        or os.environ.get("POVO_ACCOUNT_EMAIL", "").strip()
        or str(plugin_cfg.get("account_email") or "").strip()
        or DEFAULT_EMAIL
    )
    return Path(eff_state).expanduser(), Path(eff_lock).expanduser(), eff_email


def extract_error_code(text: str) -> str | None:
    m = ERROR_CODE_RE.search(text)
    if m:
        return m.group(1)
    m2 = re.search(r"\b(60\d{2}|50\d{2}|40\d{2})\b", text)
    return m2.group(1) if m2 else None


ERROR_CODE_CATALOG: dict[str, dict[str, str]] = {
    "6007": {
        "label": "使用済み・無効なコード",
        "meaning": "すでに利用済み、または対象外・誤入力のプロモコードです。",
        "action": "used_or_rejected として記録し、次の未使用コードへ自動スキップ",
    },
    "6008": {
        "label": "別のデータ使い放題が適用中（重複不可）",
        "meaning": "現在有効なデータ使い放題トッピングと併用できないため適用できません。",
        "action": "コードは未使用(pending)のまま保護し、65秒後にリトライ",
    },
    "6009": {
        "label": "トッピング重複・併用不可",
        "meaning": "現在の契約状態または適用中トッピングと重複しています。",
        "action": "コードは未使用(pending)のまま保護し、リトライ",
    },
    "6010": {
        "label": "トッピング重複・適用中制限",
        "meaning": "既存のデータ使い放題期間中のため新規適用が制限されています。",
        "action": "コードは未使用(pending)のまま保護し、リトライ",
    },
    "6011": {
        "label": "利用条件・重複制限",
        "meaning": "適用中トッピングとの重複条件により適用できません。",
        "action": "コードは未使用(pending)のまま保護し、リトライ",
    },
    "ACTIVE_OVERLAP": {
        "label": "既存使い放題の適用中（重複）",
        "meaning": "前のデータ使い放題がまだ終了していないため適用できません。",
        "action": "コードは未使用(pending)のまま保護し、65秒後にリトライ",
    },
    "EXPIRED": {
        "label": "入力期限切れ",
        "meaning": "プロモコードの入力有効期限を過ぎています。",
        "action": "expired として記録し、次の未使用コードへ自動スキップ",
    },
    "TEMPORARY": {
        "label": "通信・メンテナンス一時エラー",
        "meaning": "povo側のメンテナンスまたは一時的な通信エラーです。",
        "action": "コードは未使用(pending)のまま保護し、3分後にリトライ",
    },
    "RATE_LIMITED": {
        "label": "入力回数制限・クールダウン中",
        "meaning": "短時間に複数回コードを入力したため、一時的な入力制限に達しました。",
        "action": "コードは未使用(pending)のまま保護し、クールダウン後に自動再開",
    },
}


def explain_error_code(code: str | None) -> dict[str, str] | None:
    if not code:
        return None
    info = ERROR_CODE_CATALOG.get(str(code).strip().upper())
    if info:
        return {"code": str(code), **info}
    return {
        "code": str(code),
        "label": f"未分類エラー ({code})",
        "meaning": "アプリから返されたエラーコードです。詳細はメッセージを確認してください。",
        "action": "安全のため手動確認または再試行",
    }


def classify_povo_promo_result(
    after_text: str,
    *,
    after_nodes: list[dict[str, Any]] | None = None,
    submitted_code: str | None = None,
) -> dict[str, Any]:
    """Classify post-submit povo2.0 UI text & node state into exact outcome & error category."""
    err_code = extract_error_code(after_text)
    compact = after_text.replace("\n", " ").strip()

    def _ret(category: str, code_key: str | None) -> dict[str, Any]:
        meta = explain_error_code(code_key) if code_key else None
        return {
            "category": category,
            "error_code": code_key,
            "error_label": meta["label"] if meta else None,
            "error_meaning": meta["meaning"] if meta else None,
            "recommended_action": meta["action"] if meta else None,
            "message": compact[:240],
        }

    if any(k in compact for k in ("プロモコードが適用されました", "適用が完了しました", "適用されました")):
        return _ret("applied", None)

    # 明示的な使用済み/無効コード (6007) のみ最優先で確定させ、汎用文言は重複/一時エラーより後で評価する
    if err_code == "6007":
        return _ret("used_or_invalid", "6007")

    overlap_keywords = (
        "適用中",
        "利用中",
        "使い放題中",
        "併用",
        "重複",
        "終了した後",
        "同時に利用",
        "すでにデータ使い放題",
        "別のデータ使い放題",
        "現在ご利用中",
    )
    if any(k in compact for k in overlap_keywords) or err_code in {"6008", "6009", "6010", "6011"}:
        if not any(k in compact for k in ("期限が切れ", "有効期限切れ", "入力期限")):
            return _ret("active_overlap", err_code or "ACTIVE_OVERLAP")

    if any(k in compact for k in ("期限が切れ", "有効期限切れ", "入力期限を過ぎ", "期限外")):
        return _ret("expired", err_code or "EXPIRED")

    rate_limit_keywords = (
        "入力回数",
        "回数上限",
        "上限に達",
        "しばらく時間をおいて",
        "時間をおいて",
        "ロック",
        "制限",
        "連続して",
        "多すぎます",
        "too many",
        "429",
    )
    if any(k in compact.lower() for k in rate_limit_keywords):
        return _ret("rate_limited", err_code or "RATE_LIMITED")

    if any(k in compact for k in ("メンテナンス", "通信エラー", "ネットワーク", "しばらくしてから", "アクセスが集中")):
        return _ret("temporary_error", err_code or "TEMPORARY")

    if any(k in compact for k in ("使用済み", "利用済み", "ご入力内容を確認の上", "利用できません", "正しくありません", "無効")):
        return _ret("used_or_invalid", err_code or "6007")

    if any(k in compact for k in ("完了", "データボーナス")) and "エラー" not in compact:
        return _ret("applied", None)

    # 入力欄のリセットだけでは適用成功とみなさない（誤爆によるキュー喪失防止のため unknown -> in_flight 保持）
    return _ret("unknown", err_code)


@contextlib.contextmanager
def file_lock(path: Path, wait_seconds: float = 120.0) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                handle.seek(0)
                handle.truncate()
                handle.write(f"pid={os.getpid()} at={time.time()}\n")
                handle.flush()
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PovoAutomationError(f"lock_timeout:{path}")
                time.sleep(min(1.0, remaining))
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "version": 2,
            "account_email": DEFAULT_EMAIL,
            "device_serial": C2_SERIAL,
            "post_expiry_seconds": 1,
            "prewarm_seconds": 120,
            "active_data_ends_at": None,
            "next_apply_at": None,
            "last_sync_at": None,
            "last_applied_at": None,
            "last_event": None,
            "in_flight": None,
            "codes": [],
            "events": [],
        }
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise PovoAutomationError("state_corrupted_not_dict")
    data.setdefault("version", 2)
    data.setdefault("account_email", DEFAULT_EMAIL)
    data.setdefault("device_serial", C2_SERIAL)
    data.setdefault("post_expiry_seconds", 1)
    data.setdefault("prewarm_seconds", 120)
    data.setdefault("codes", [])
    data.setdefault("events", [])
    return data


def append_event(state: dict[str, Any], event_type: str, detail: dict[str, Any]) -> None:
    rec = {"at": datetime.now(JST).isoformat(), "type": event_type, **detail}
    state["last_event"] = rec
    events = list(state.get("events") or [])
    events.insert(0, rec)
    state["events"] = events[:50]


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def infer_code_kind(code: str, context_text: str = "") -> str:
    upper = code.strip().upper()
    prefix_match = re.fullmatch(r"P?UL(24H|6H|2H|3D|7D|30D)[A-Z0-9]{5,16}", upper)
    if prefix_match:
        return prefix_match.group(1).lower()
    if "30日間" in context_text:
        return "30d"
    if "7日間" in context_text:
        return "7d"
    if "24時間" in context_text:
        return "24h"
    if "3日間" in context_text:
        return "3d"
    if "6時間" in context_text:
        return "6h"
    if "2時間" in context_text:
        return "2h"
    return "24h"


def compute_next_apply_after_success(
    completed_at: datetime,
    kind: str,
    *,
    post_expiry_seconds: int = 1,
    maximize_24h_window: bool = True,
    override_interval_hours: float | None = None,
) -> datetime:
    completed_jst = completed_at.astimezone(JST)
    offset = timedelta(seconds=max(1, int(post_expiry_seconds)))
    if override_interval_hours is not None:
        return completed_jst + timedelta(hours=override_interval_hours)
    if kind == "30d":
        return completed_jst + timedelta(days=30) + offset
    if kind == "7d":
        return completed_jst + timedelta(days=7) + offset
    if kind == "3d":
        return completed_jst + timedelta(days=3) + offset
    if kind == "6h":
        return completed_jst + timedelta(hours=6) + offset
    if kind == "2h":
        return completed_jst + timedelta(hours=2) + offset
    if kind == "24h" and maximize_24h_window:
        return datetime.combine(
            completed_jst.date() + timedelta(days=2),
            dt_time(hour=0, minute=0, second=0),
            tzinfo=JST,
        ) + offset
    return completed_jst + timedelta(hours=24) + offset


def parse_active_end_jst(text: str) -> datetime | None:
    match = ACTIVE_END_RE.search(text)
    if not match:
        return None
    try:
        return datetime(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4)),
            int(match.group(5)),
            0,
            tzinfo=JST,
        )
    except ValueError:
        return None


def parse_code_pack_text(full_text: str, *, pack_label: str = "") -> dict[str, Any]:
    exp_match = EXPIRY_DATE_RE.search(full_text)
    expires_on: str | None = None
    if exp_match:
        with contextlib.suppress(ValueError):
            expires_on = date(
                int(exp_match.group(1)),
                int(exp_match.group(2)),
                int(exp_match.group(3)),
            ).isoformat()

    ordered_codes: list[tuple[int, str]] = []
    seen: set[str] = set()

    for num_str, raw_code in NUMBERED_CODE_RE.findall(full_text):
        code = raw_code.strip().upper()
        if (
            PROMO_CODE_FORMAT_RE.fullmatch(code)
            and any(c.isalpha() for c in code)
            and any(c.isdigit() for c in code)
            and code not in seen
        ):
            seen.add(code)
            ordered_codes.append((int(num_str), code))

    for regex in (LABELED_CODE_RE, PREFIXED_CODE_RE):
        for match in regex.finditer(full_text):
            code = match.group(1).strip().upper()
            if (
                PROMO_CODE_FORMAT_RE.fullmatch(code)
                and any(c.isalpha() for c in code)
                and any(c.isdigit() for c in code)
                and code not in seen
            ):
                seen.add(code)
                ordered_codes.append((len(ordered_codes) + 1, code))

    entries = [
        {
            "code": code,
            "kind": infer_code_kind(code, f"{pack_label}\n{full_text}"),
            "expires_on": expires_on,
            "sequence_in_email": seq,
            "source_label": pack_label[:120],
            "status": "pending",
            "last_error_code": None,
            "last_error_message": None,
        }
        for seq, code in ordered_codes
    ]
    return {"expires_on": expires_on, "entries": entries}


def reconcile_gmail_findings_into_state(
    state: dict[str, Any],
    *,
    extracted_entries: list[dict[str, Any]],
    active_ends_at: datetime | None,
    now: datetime,
    post_expiry_seconds: int | None = None,
) -> dict[str, Any]:
    today = now.astimezone(JST).date()
    eff_offset = int(
        post_expiry_seconds
        if post_expiry_seconds is not None
        else state.get("post_expiry_seconds", 1)
    )
    by_code = {c["code"]: c for c in state["codes"] if isinstance(c, dict) and "code" in c}
    added = 0
    duplicates = 0
    expired_skipped = 0

    for item in extracted_entries:
        code = item["code"]
        exp_raw = item.get("expires_on")
        is_exp = bool(exp_raw and date.fromisoformat(exp_raw) < today)
        if code in by_code:
            existing = by_code[code]
            if not existing.get("expires_on") and exp_raw:
                existing["expires_on"] = exp_raw
            if existing.get("status") == "pending" and is_exp:
                existing["status"] = "expired"
            duplicates += 1
            continue
        if is_exp:
            expired_skipped += 1
            continue
        item_copy = dict(item)
        item_copy["discovered_at"] = now.astimezone(JST).isoformat()
        state["codes"].append(item_copy)
        by_code[code] = item_copy
        added += 1

    for entry in state["codes"]:
        exp_raw = entry.get("expires_on")
        if entry.get("status") == "pending" and exp_raw and date.fromisoformat(exp_raw) < today:
            entry["status"] = "expired"

    if active_ends_at is not None:
        ends_jst = active_ends_at.astimezone(JST)
        existing_end_raw = state.get("active_data_ends_at")
        existing_end_dt = (
            datetime.fromisoformat(existing_end_raw).astimezone(JST)
            if isinstance(existing_end_raw, str) and existing_end_raw
            else None
        )
        if existing_end_dt is None or ends_jst >= existing_end_dt:
            state["active_data_ends_at"] = ends_jst.isoformat()
            last_applied_raw = state.get("last_applied_at")
            last_applied_dt = (
                datetime.fromisoformat(last_applied_raw).astimezone(JST)
                if isinstance(last_applied_raw, str) and last_applied_raw
                else None
            )
            if last_applied_dt is None or last_applied_dt < (ends_jst - timedelta(hours=6)):
                state["next_apply_at"] = (ends_jst + timedelta(seconds=max(1, eff_offset))).isoformat()

    state["last_sync_at"] = now.astimezone(JST).isoformat()
    summary = {
        "added": added,
        "duplicates": duplicates,
        "expired_skipped": expired_skipped,
        "pending_codes": sum(1 for c in state["codes"] if c.get("status") == "pending"),
        "active_data_ends_at": state.get("active_data_ends_at"),
        "next_apply_at": state.get("next_apply_at"),
    }
    append_event(state, "gmail_sync", summary)
    return summary


def select_pending_candidates(state: dict[str, Any], *, today: date) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    for entry in state.get("codes", []):
        if entry.get("status") != "pending":
            continue
        exp_raw = entry.get("expires_on")
        if exp_raw and date.fromisoformat(exp_raw) < today:
            entry["status"] = "expired"
            continue
        pending.append(entry)
    pending.sort(
        key=lambda c: (
            c.get("expires_on") or "9999-12-31",
            int(c.get("sequence_in_email", 0) or 0),
        )
    )
    return pending


def find_node(
    nodes: list[dict[str, Any]],
    *,
    pkg: str | None = None,
    text: str | None = None,
    text_contains: str | None = None,
    desc_contains: str | None = None,
    rid: str | None = None,
    cls: str | None = None,
) -> dict[str, Any] | None:
    for n in nodes:
        if pkg and n["pkg"] != pkg:
            continue
        if not n["bounds"] or n["bounds"] == "[0,0][0,0]":
            continue
        if rid and n["id"] != rid:
            continue
        if cls and cls not in n["cls"]:
            continue
        if text is not None and n["text"].strip() != text:
            continue
        if text_contains and text_contains not in n["text"]:
            continue
        if desc_contains and desc_contains not in n["desc"]:
            continue
        return n
    return None


def collect_texts(nodes: list[dict[str, Any]], pkg: str | None = None, limit: int = 80) -> list[str]:
    return [
        (n["text"] or n["desc"]).strip()[:240]
        for n in nodes
        if (pkg is None or n["pkg"] == pkg) and (n["text"].strip() or n["desc"].strip())
    ][:limit]


def screen_dimensions(nodes: list[dict[str, Any]]) -> tuple[int, int]:
    max_x, max_y = 1080, 1920
    for n in nodes[:15]:
        nums = [int(x) for x in re.findall(r"\d+", n.get("bounds", ""))]
        if len(nums) == 4:
            max_x = max(max_x, nums[2])
            max_y = max(max_y, nums[3])
    return max_x, max_y


class C2Adb:
    def __init__(
        self,
        adb_port: int = 5038,
        endpoint: str | None = None,
        worker_c2: bool = False,
        serial: str | None = None,
    ) -> None:
        self.worker_c2 = worker_c2
        env_port = os.environ.get("POVO_ADB_SERVER_PORT", "").strip()
        if env_port.isdigit():
            self.adb_port = env_port
        else:
            self.adb_port = "15037" if worker_c2 else str(adb_port)
        self.endpoint = (endpoint or os.environ.get("POVO_ADB_TARGET", "")).strip() or None
        self.serial = (serial if serial is not None else C2_SERIAL).strip()
        self.transport: str | None = None

    def _adb(self, *args: str, timeout: float = 25.0) -> str:
        sdk_bins: list[str] = []
        for env_key in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
            sdk_root = os.environ.get(env_key, "").strip()
            if sdk_root:
                sdk_bins.append(str(Path(sdk_root) / "platform-tools"))
        path_parts = [*sdk_bins, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
        if os.environ.get("PATH"):
            path_parts.append(os.environ["PATH"])
        env = {
            **os.environ,
            "ADB_MDNS_AUTO_CONNECT": "",
            "PATH": ":".join(path_parts),
        }
        return subprocess.check_output(
            ["adb", "-P", self.adb_port, *args], text=True, timeout=timeout, env=env
        )

    def _worker_c2_candidates(self) -> list[str]:
        candidates: list[str] = []
        # 1. Already-attached ADB devices on this server
        with contextlib.suppress(Exception):
            for line in self._adb("devices", "-l").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "device" and parts[0] not in candidates:
                    candidates.append(parts[0])
        # 2. Hermes adb-tunnel Reverse SSH ports (configurable via POVO_ADB_PORTS)
        ports_raw = os.environ.get("POVO_ADB_PORTS", "15401,15402,15403,15404,15405")
        for tok in ports_raw.split(","):
            tok = tok.strip()
            if not tok.isdigit():
                continue
            ep = f"127.0.0.1:{tok}"
            if ep not in candidates:
                candidates.append(ep)
        return candidates

    def connect(self) -> str:
        with contextlib.suppress(Exception):
            self._adb("start-server", timeout=10.0)
        target_serial = self.serial
        if self.endpoint:
            if ":" in self.endpoint:
                with contextlib.suppress(Exception):
                    self._adb("connect", self.endpoint, timeout=12.0)
            candidates = [self.endpoint]
        elif self.worker_c2:
            candidates = self._worker_c2_candidates()
            for ep in candidates:
                if ep.startswith("127.0.0.1:"):
                    with contextlib.suppress(Exception):
                        self._adb("connect", ep, timeout=6.0)
        else:
            candidates = []
            for attempt in range(2):
                for line in self._adb("devices", "-l").splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == "device" and parts[0] not in candidates:
                        candidates.append(parts[0])
                if target_serial:
                    with contextlib.suppress(Exception):
                        mdns = self._adb("mdns", "services", timeout=8.0)
                        for m in re.finditer(
                            rf"adb-{re.escape(target_serial)}[^\s]*\s+_adb(?:-tls-connect)?\._tcp[^\n]*?\s+(\d+\.\d+\.\d+\.\d+:\d+)",
                            mdns,
                        ):
                            ep = m.group(1)
                            if ep not in candidates:
                                self._adb("connect", ep, timeout=12.0)
                                candidates.append(ep)
                if candidates or attempt == 1:
                    break
                time.sleep(1.8)

        for cand in candidates:
            with contextlib.suppress(Exception):
                if target_serial:
                    serial = self._adb("-s", cand, "shell", "getprop", "ro.serialno", timeout=8.0).strip()
                    if serial != target_serial:
                        continue
                else:
                    pkg_path = self._adb("-s", cand, "shell", "pm", "path", POVO_PKG, timeout=8.0).strip()
                    if not pkg_path:
                        continue
                self.transport = cand
                with contextlib.suppress(Exception):
                    self._adb("-s", cand, "shell", "settings put global wifi_sleep_policy 2", timeout=6.0)
                return cand
        raise PovoAutomationError("c2_device_not_found")

    def sh(self, cmd: str, timeout: float = 25.0) -> str:
        t = self.transport or self.connect()
        try:
            return self._adb("-s", t, "shell", cmd, timeout=timeout)
        except subprocess.CalledProcessError:
            self.transport = None
            raise

    def is_awake(self) -> bool:
        return "mWakefulness=Awake" in self.sh("dumpsys power | grep -E 'mWakefulness=' | head -n 3")

    def wake_and_unlock(self) -> bool:
        was_awake = self.is_awake()
        if not was_awake:
            self.sh("input keyevent KEYCODE_WAKEUP")
            time.sleep(1.0)
        policy = self.sh("dumpsys window policy | grep -E 'showing=|isStatusBarKeyguard' | head -n 5 || true")
        if "showing=true" in policy or "isStatusBarKeyguard=true" in policy:
            self.sh("input keyevent KEYCODE_MENU")
            time.sleep(0.6)
            self.swipe(540, 1600, 540, 450, ms=250, sleep_s=0.8)
        return was_awake

    def restore_sleep(self, was_awake: bool) -> None:
        if not was_awake and self.is_awake():
            self.sh("input keyevent KEYCODE_HOME")
            time.sleep(0.4)
            self.sh("input keyevent KEYCODE_SLEEP")

    @contextlib.contextmanager
    def ime_ascii_guard(self) -> Iterator[None]:
        orig_ime = self.sh("settings get secure default_input_method").strip()
        try:
            self.sh(f"ime enable {VOICE_IME} >/dev/null 2>&1 || true")
            self.sh(f"ime set {VOICE_IME} >/dev/null 2>&1 || true")
            self.sh(f"ime disable {GBOARD_IME} >/dev/null 2>&1 || true")
            time.sleep(0.6)
            yield
        finally:
            target_ime = (
                orig_ime
                if orig_ime and orig_ime != "null" and orig_ime != VOICE_IME
                else GBOARD_IME
            )
            self.sh(f"ime enable {GBOARD_IME} >/dev/null 2>&1 || true")
            self.sh(f"ime enable {target_ime} >/dev/null 2>&1 || true")
            self.sh(f"ime set {target_ime} >/dev/null 2>&1 || true")

    def dump_nodes(self, retries: int = 4) -> list[dict[str, Any]]:
        for attempt in range(retries):
            try:
                raw = self.sh(
                    "uiautomator dump /data/local/tmp/povo_ui.xml >/dev/null 2>&1 "
                    "&& cat /data/local/tmp/povo_ui.xml && rm -f /data/local/tmp/povo_ui.xml",
                    timeout=20.0,
                )
                s, e = raw.find("<hierarchy"), raw.find("</hierarchy>")
                if s != -1 and e != -1:
                    root = ET.fromstring(raw[s : e + len("</hierarchy>")])
                    return [
                        {
                            "pkg": el.attrib.get("package", ""),
                            "cls": el.attrib.get("class", "").split(".")[-1],
                            "id": el.attrib.get("resource-id", ""),
                            "text": el.attrib.get("text", ""),
                            "desc": el.attrib.get("content-desc", ""),
                            "click": el.attrib.get("clickable") == "true",
                            "enabled": el.attrib.get("enabled") == "true",
                            "focused": el.attrib.get("focused") == "true",
                            "bounds": el.attrib.get("bounds", ""),
                        }
                        for el in root.iter("node")
                    ]
            except Exception:
                if attempt == retries - 1:
                    raise
            time.sleep(0.9)
        return []

    @staticmethod
    def bounds_rect(bounds: str) -> tuple[int, int, int, int] | None:
        nums = [int(x) for x in re.findall(r"-?\d+", bounds)]
        if len(nums) != 4:
            return None
        x1, y1, x2, y2 = nums
        return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))

    @staticmethod
    def point_in_bounds(x: int, y: int, bounds: str, *, margin: int = 8) -> bool:
        rect = C2Adb.bounds_rect(bounds)
        if rect is None:
            return False
        x1, y1, x2, y2 = rect
        return (x1 - margin) <= x <= (x2 + margin) and (y1 - margin) <= y <= (y2 + margin)

    @staticmethod
    def center(bounds: str) -> tuple[int, int]:
        n = [int(x) for x in re.findall(r"\d+", bounds)]
        return (n[0] + n[2]) // 2, (n[1] + n[3]) // 2

    def tap_xy(self, x: int, y: int, sleep_s: float = 1.2) -> None:
        self.sh(f"input tap {int(x)} {int(y)}")
        if sleep_s > 0:
            time.sleep(sleep_s)

    def tap_node(self, node: dict[str, Any], sleep_s: float = 1.2) -> None:
        x, y = self.center(node["bounds"])
        self.tap_xy(x, y, sleep_s=sleep_s)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 350, sleep_s: float = 1.0) -> None:
        self.sh(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}")
        time.sleep(sleep_s)

    def clear_focused_edit_text(self) -> None:
        self.sh("input keycombination 113 29")  # Ctrl+A
        time.sleep(0.2)
        self.sh("input keyevent 67")  # KEYCODE_DEL
        time.sleep(0.3)

    def type_ascii_verified(
        self,
        *,
        text: str,
        node_finder: Callable[[list[dict[str, Any]]], dict[str, Any] | None],
        clear_button_rid: str | None = None,
        placeholders: tuple[str, ...] = ("メールを検索", "メールアドレス", "プロモコードを入力", "コードの入力はこちら", ""),
        max_attempts: int = 3,
    ) -> str:
        escaped = text.replace(" ", "%s")
        last_readback = ""
        with self.ime_ascii_guard():
            for _ in range(max_attempts):
                nodes = self.dump_nodes()
                if clear_button_rid:
                    clear_btn = find_node(nodes, rid=clear_button_rid)
                    if clear_btn:
                        self.tap_node(clear_btn, sleep_s=0.6)
                        nodes = self.dump_nodes()

                field = node_finder(nodes)
                if not field:
                    raise PovoAutomationError("input_target_field_not_found")

                self.tap_node(field, sleep_s=0.8)
                cur_val = (field.get("text") or "").strip()
                if cur_val and cur_val not in placeholders:
                    self.clear_focused_edit_text()

                self.sh(f"input text '{escaped}'")
                time.sleep(0.9)

                after_nodes = self.dump_nodes()
                after_field = node_finder(after_nodes)
                last_readback = (after_field.get("text") if after_field else "") or ""
                if last_readback.strip() == text.strip():
                    return last_readback.strip()
                if any(
                    text.strip().lower() == (n.get("text") or "").strip().lower()
                    for n in after_nodes
                ):
                    return text.strip()
        raise PovoAutomationError(f"ime_readback_mismatch: expected={text!r}, got={last_readback!r}")


def gmail_execute_search(adb: C2Adb, query: str) -> list[dict[str, Any]]:
    adb.sh(f"am start -W -n {GMAIL_ACT}")
    time.sleep(2.5)
    nodes = adb.dump_nodes()

    for _ in range(3):
        if find_node(nodes, pkg=GMAIL_PKG, rid="com.google.android.gm:id/open_search_view_edit_text"):
            break
        sb = (
            find_node(nodes, pkg=GMAIL_PKG, rid="com.google.android.gm:id/open_search_bar_text_view")
            or find_node(nodes, pkg=GMAIL_PKG, rid="com.google.android.gm:id/open_search")
            or find_node(nodes, pkg=GMAIL_PKG, desc_contains="検索テキストを消去")
        )
        if sb:
            adb.tap_node(sb, sleep_s=1.2)
            nodes = adb.dump_nodes()
            if find_node(nodes, pkg=GMAIL_PKG, rid="com.google.android.gm:id/open_search_view_edit_text"):
                break
        adb.sh("input keyevent KEYCODE_BACK")
        time.sleep(1.0)
        nodes = adb.dump_nodes()

    adb.type_ascii_verified(
        text=query,
        node_finder=lambda ns: find_node(ns, pkg=GMAIL_PKG, rid="com.google.android.gm:id/open_search_view_edit_text"),
        clear_button_rid="com.google.android.gm:id/open_search_view_clear_button",
    )
    adb.sh("input keyevent 66")
    time.sleep(3.5)
    res_nodes = adb.dump_nodes()

    if find_node(res_nodes, pkg=GMAIL_PKG, rid="com.google.android.gm:id/open_search_view_edit_text"):
        sugg = next(
            (
                n for n in res_nodes
                if n["pkg"] == GMAIL_PKG and n["click"] and n["bounds"] != "[0,0][0,0]"
                and ("検索" in (n["text"] + n["desc"]) or query in n["text"])
                and n["id"] != "com.google.android.gm:id/open_search_view_edit_text"
            ),
            None,
        )
        if sugg:
            adb.tap_node(sugg, sleep_s=3.5)
            res_nodes = adb.dump_nodes()
    return res_nodes


def read_gmail_open_message_pane(adb: C2Adb, scroll_pages: int = 5) -> list[str]:
    collected: list[str] = []
    for _ in range(scroll_pages):
        all_nodes = adb.dump_nodes()
        w, h = screen_dimensions(all_nodes)
        has_split_pane = any(n.get("desc") == "ドラッグ可能な分割線ハンドラ" for n in all_nodes)
        for n in all_nodes:
            val = (n["text"] or n["desc"]).strip()
            if not val:
                continue
            nums = [int(x) for x in re.findall(r"\d+", n["bounds"])] if n["bounds"] else []
            if has_split_pane:
                if len(nums) == 4 and nums[2] > 955 and val not in collected:
                    collected.append(val)
            elif val not in collected:
                collected.append(val)
        swipe_x = int(w * 0.75) if has_split_pane else (w // 2)
        adb.swipe(swipe_x, int(h * 0.78), swipe_x, int(h * 0.22), ms=350, sleep_s=1.2)
    return collected


def gws_available() -> bool:
    return GWS_PYTHON.exists() and GWS_API_SCRIPT.exists() and GWS_TOKEN_FILE.exists()


def _gws_run(*args: str, timeout: float = 25.0) -> Any:
    raw = subprocess.check_output(
        [str(GWS_PYTHON), str(GWS_API_SCRIPT), *args],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
    ).strip()
    if not raw or raw.startswith("No messages found"):
        return []
    return json.loads(raw)


def gws_fetch_fresh_otp(*, ignore_otps: set[str], wait_seconds: int = 45) -> str | None:
    """Fetch fresh 6-digit povo2.0 OTP directly via Hermes Google Workspace Gmail API."""
    if not gws_available():
        return None
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        with contextlib.suppress(Exception):
            res = _gws_run("gmail", "search", "from:povo.jp 認証コード newer_than:1d", "--max", "3")
            msgs = res.get("messages") if isinstance(res, dict) else (res if isinstance(res, list) else [])
            for m in msgs[:3]:
                mid = m.get("id") if isinstance(m, dict) else None
                blob = json.dumps(m, ensure_ascii=False)
                if mid:
                    with contextlib.suppress(Exception):
                        detail = _gws_run("gmail", "get", str(mid))
                        blob += "\n" + json.dumps(detail, ensure_ascii=False)
                for cand in OTP_6DIGIT_RE.findall(blob):
                    if cand not in ignore_otps:
                        return cand
        time.sleep(3.0)
    return None


def gws_sync_state_from_gmail(
    state_path: Path,
    *,
    post_expiry_seconds: int | None = None,
) -> dict[str, Any] | None:
    """Sync active expiry & promo code packs directly via Hermes Google Workspace Gmail API."""
    if not gws_available():
        return None
    try:
        active_end_dt: datetime | None = None
        expiry_history: list[str] = []
        info_res = _gws_run("gmail", "search", "from:info@povo.jp 有効期限となります", "--max", "8")
        info_msgs = info_res.get("messages") if isinstance(info_res, dict) else (info_res if isinstance(info_res, list) else [])
        for m in info_msgs[:8]:
            mid = m.get("id") if isinstance(m, dict) else None
            text_blob = json.dumps(m, ensure_ascii=False)
            if mid:
                with contextlib.suppress(Exception):
                    detail = _gws_run("gmail", "get", str(mid))
                    text_blob = f"{detail.get('subject', '')}\n{detail.get('snippet', '')}\n{detail.get('body', '')}"
            parsed = parse_active_end_jst(text_blob)
            if parsed:
                iso = parsed.isoformat()
                if iso not in expiry_history:
                    expiry_history.append(iso)
                if active_end_dt is None or parsed > active_end_dt:
                    active_end_dt = parsed

        extracted_entries: list[dict[str, Any]] = []
        matched_headers: list[str] = []
        seen_mids: set[str] = set()
        for q in ("from:povo.jp プリペイドコード", "from:povo.jp プロモコード", "from:povo.jp 回分のご案内"):
            c_res = _gws_run("gmail", "search", q, "--max", "5")
            c_msgs = c_res.get("messages") if isinstance(c_res, dict) else (c_res if isinstance(c_res, list) else [])
            for m in c_msgs[:5]:
                mid = m.get("id") if isinstance(m, dict) else None
                if not mid or str(mid) in seen_mids:
                    continue
                seen_mids.add(str(mid))
                detail = _gws_run("gmail", "get", str(mid))
                subj = str(detail.get("subject") or "")
                body = str(detail.get("body") or detail.get("snippet") or "")
                if any(skip in subj for skip in ("有効期限となります", "ご請求", "お支払いが完了", "認証コード")):
                    continue
                if subj and subj not in matched_headers:
                    matched_headers.append(subj[:160])
                parsed_pack = parse_code_pack_text(f"{subj}\n{body}", pack_label=subj or str(mid))
                extracted_entries.extend(parsed_pack["entries"])

        state = load_state(state_path)
        sync_summary = reconcile_gmail_findings_into_state(
            state,
            extracted_entries=extracted_entries,
            active_ends_at=active_end_dt,
            now=datetime.now(JST),
            post_expiry_seconds=post_expiry_seconds,
        )
        save_state(state_path, state)
        return {
            "gmail_backend": "hermes_google_workspace",
            "matched_code_emails": matched_headers,
            "recent_expiry_notices": expiry_history[:8],
            **sync_summary,
        }
    except Exception:
        return None


def inspect_c2_gmail_and_sync_state(
    adb: C2Adb,
    state_path: Path,
    *,
    post_expiry_seconds: int | None = None,
) -> dict[str, Any]:
    gws_res = gws_sync_state_from_gmail(state_path, post_expiry_seconds=post_expiry_seconds)
    if gws_res is not None:
        return gws_res
    was_awake = adb.wake_and_unlock()
    try:
        res_info = gmail_execute_search(adb, "from:info@povo.jp")
        active_end_dt: datetime | None = None
        expiry_history: list[str] = []
        for _ in range(3):
            for n in res_info:
                if n["pkg"] == GMAIL_PKG and n["cls"] == "FrameLayout" and "有効期限となります" in n["text"]:
                    parsed = parse_active_end_jst(n["text"])
                    if parsed:
                        iso = parsed.isoformat()
                        if iso not in expiry_history:
                            expiry_history.append(iso)
                        if active_end_dt is None or parsed > active_end_dt:
                            active_end_dt = parsed
            adb.swipe(480, 920, 480, 250, ms=350, sleep_s=1.0)
            res_info = adb.dump_nodes()

        extracted_entries: list[dict[str, Any]] = []
        matched_headers: list[str] = []
        for q in ("from:povo.jp PUL", "from:povo.jp UL24H", "from:povo.jp reward"):
            opened_in_query = 0
            while opened_in_query < 3:
                s_nodes = gmail_execute_search(adb, q)
                rows = [
                    n for n in s_nodes
                    if n["pkg"] == GMAIL_PKG and n["cls"] == "FrameLayout" and n["click"] and n["text"]
                    and any(k in n["text"] for k in ("回分のご案内", "プリペイドコード", "プロモコード", "トレードコード", "お届けします"))
                    and "有効期限となります" not in n["text"]
                    and "ご請求" not in n["text"]
                    and "お支払いが完了" not in n["text"]
                    and "認証コード" not in n["text"]
                ]
                next_row = next((r for r in rows if r["text"][:160] not in matched_headers), None)
                if next_row is None:
                    break
                header = next_row["text"][:160]
                adb.tap_node(next_row, sleep_s=3.2)
                pane_lines = read_gmail_open_message_pane(adb, scroll_pages=5)
                if pane_lines:
                    matched_headers.append(header)
                    parsed_pack = parse_code_pack_text("\n".join(pane_lines), pack_label=header)
                    extracted_entries.extend(parsed_pack["entries"])
                else:
                    matched_headers.append(header)
                opened_in_query += 1
                adb.sh("input keyevent KEYCODE_BACK")
                time.sleep(1.0)

        state = load_state(state_path)
        sync_summary = reconcile_gmail_findings_into_state(
            state,
            extracted_entries=extracted_entries,
            active_ends_at=active_end_dt,
            now=datetime.now(JST),
            post_expiry_seconds=post_expiry_seconds,
        )
        save_state(state_path, state)
        return {
            "matched_code_emails": matched_headers,
            "recent_expiry_notices": expiry_history[:8],
            **sync_summary,
        }
    finally:
        adb.restore_sleep(was_awake)


def snapshot_existing_gmail_otps(adb: C2Adb) -> set[str]:
    adb.sh(f"am start -W -n {GMAIL_ACT}")
    time.sleep(2.0)
    for _ in range(4):
        nodes = adb.dump_nodes()
        if find_node(nodes, pkg=GMAIL_PKG, rid="com.google.android.gm:id/selected_account_disc_gmail"):
            break
        adb.sh("input keyevent KEYCODE_BACK")
        time.sleep(0.8)
    nodes = adb.dump_nodes()
    stale: set[str] = {"104370"}
    for n in nodes:
        if n["pkg"] == GMAIL_PKG and "認証コード" in n["text"]:
            stale.update(OTP_6DIGIT_RE.findall(n["text"]))
    return stale


def fetch_fresh_povo_otp_from_gmail(
    adb: C2Adb,
    *,
    ignore_otps: set[str],
    wait_seconds: int = 55,
) -> str | None:
    adb.sh(f"am start -W -n {GMAIL_ACT}")
    time.sleep(2.0)
    for _ in range(4):
        nodes = adb.dump_nodes()
        if find_node(nodes, pkg=GMAIL_PKG, rid="com.google.android.gm:id/selected_account_disc_gmail"):
            break
        adb.sh("input keyevent KEYCODE_BACK")
        time.sleep(0.8)

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        adb.swipe(480, 340, 480, 980, ms=300, sleep_s=2.5)
        nodes = adb.dump_nodes()
        otp_rows = [
            n for n in nodes
            if n["pkg"] == GMAIL_PKG and n["cls"] == "FrameLayout" and "認証コードをご確認ください" in n["text"]
        ]
        for row in otp_rows[:2]:
            for cand in OTP_6DIGIT_RE.findall(row["text"]):
                if cand not in ignore_otps:
                    return cand
            if "未読" in row["text"]:
                adb.tap_node(row, sleep_s=2.5)
                pane_text = "\n".join(read_gmail_open_message_pane(adb, scroll_pages=1))
                for cand in OTP_6DIGIT_RE.findall(pane_text):
                    if cand not in ignore_otps:
                        return cand
        time.sleep(3.0)
    return None


def ensure_povo_logged_in(adb: C2Adb, account_email: str = DEFAULT_EMAIL) -> dict[str, Any]:
    """Handle both Existing Session and Fresh Login (Terms -> Privacy -> Permission -> bLogin -> Gmail OTP)."""
    log: list[str] = []
    adb.sh(f"am start -W -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n {POVO_ACT}")
    time.sleep(4.5)

    for _ in range(30):
        nodes = adb.dump_nodes()
        allow = find_node(nodes, rid="com.android.permissioncontroller:id/permission_allow_button")
        if allow:
            adb.tap_node(allow, sleep_s=2.0)
            log.append("permission_allowed")
            continue

        all_texts = [n["text"] for n in nodes if n["pkg"] == POVO_PKG and n["text"].strip()]
        joined = "\n".join(all_texts)
        btn = find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/btnPrimary")

        if ("利用規約" in joined or "プライバシーポリシー" in joined or "最後までスクロール" in joined) and btn:
            if btn["enabled"] and btn["text"].strip() not in ("続きを見る", ""):
                adb.tap_node(btn, sleep_s=2.5)
                log.append(f"onboarding_primary:{btn['text']}")
                after_tap = "\n".join(collect_texts(adb.dump_nodes(), POVO_PKG, 40))
                if "最後までスクロール" not in after_tap:
                    continue
            w, h = screen_dimensions(nodes)
            for _ in range(5):
                adb.swipe(w // 2, int(h * 0.72), w // 2, int(h * 0.18), ms=180, sleep_s=0.3)
            continue

        if not any(n["pkg"] in (POVO_PKG, "com.android.chrome") for n in nodes):
            adb.sh(f"am start -W -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n {POVO_ACT}")
            time.sleep(3.0)
            continue
        break

    nodes = adb.dump_nodes()
    if find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/promo_code_input_text"):
        return {"status": "existing_session_ready", "log": log}
    btn_login = find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/bLogin")
    joined = "\n".join(collect_texts(nodes, POVO_PKG, 60))
    if (
        btn_login is None
        and "初めての方はこちら" not in joined
        and "利用規約" not in joined
        and "プライバシーポリシー" not in joined
        and "認証コード" not in joined
        and not find_node(nodes, cls="EditText")
    ):
        for _ in range(6):
            dismiss = (
                find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/btnPos", text="了解")
                or find_node(nodes, pkg=POVO_PKG, text="了解")
                or find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/close")
                or find_node(nodes, pkg=POVO_PKG, text="閉じる")
                or find_node(nodes, pkg=POVO_PKG, desc_contains="閉じる")
                or find_node(nodes, pkg=POVO_PKG, text="あとで")
            )
            if dismiss:
                adb.tap_node(dismiss, sleep_s=1.4)
                nodes = adb.dump_nodes()
                continue
            break
        return {"status": "existing_session_ready", "log": log}

    stale_otps = snapshot_existing_gmail_otps(adb)
    log.append(f"stale_otps_snapshotted:{len(stale_otps)}")
    adb.sh(f"am start -W -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n {POVO_ACT}")
    time.sleep(2.5)

    def _form_edit(ns: list[dict[str, Any]]) -> dict[str, Any] | None:
        return next(
            (
                n for n in ns
                if "EditText" in n["cls"]
                and n["bounds"]
                and n["bounds"] != "[0,0][0,0]"
                and "url_bar" not in n.get("id", "")
                and "promo_code_input_text" not in n.get("id", "")
            ),
            None,
        )

    for _ in range(6):
        nodes = adb.dump_nodes()
        edit = _form_edit(nodes)
        if edit:
            if not account_email.strip():
                raise PovoAutomationError("account_email_required: set POVO_ACCOUNT_EMAIL or configure account_email")
            _, edit_y = C2Adb.center(edit["bounds"])
            adb.type_ascii_verified(text=account_email, node_finder=_form_edit)
            log.append(f"email_verified:{account_email}")
            nodes2 = adb.dump_nodes()
            submit = (
                find_node(nodes2, text="続ける")
                or find_node(nodes2, desc_contains="続ける")
                or find_node(nodes2, text="次へ")
                or find_node(nodes2, desc_contains="次へ")
                or find_node(nodes2, text="送信")
                or find_node(nodes2, text="ログイン")
                or find_node(nodes2, rid="com.kddi.kdla.jp:id/btnPrimary")
                or next(
                    (
                        n for n in nodes2
                        if "Button" in n["cls"]
                        and n["bounds"]
                        and n["bounds"] != "[0,0][0,0]"
                        and C2Adb.center(n["bounds"])[1] > edit_y
                    ),
                    None,
                )
            )
            if submit:
                adb.tap_node(submit, sleep_s=4.5)
                log.append(f"email_submitted:{submit['text'] or submit['desc'] or submit['id']}")
            else:
                adb.sh("input keyevent 66")
                time.sleep(4.5)
                log.append("email_submitted:KEYCODE_ENTER")
            break

        b_login = find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/bLogin") or find_node(nodes, pkg=POVO_PKG, text="ログイン")
        if b_login:
            adb.tap_node(b_login, sleep_s=3.5)
            log.append("tapped_bLogin")
            continue
        break

    nodes = adb.dump_nodes()
    joined = "\n".join(collect_texts(nodes, None, 60))
    if "認証コード" in joined or "6桁" in joined or "ワンタイム" in joined or find_node(nodes, cls="EditText"):
        otp = gws_fetch_fresh_otp(ignore_otps=stale_otps, wait_seconds=25)
        if otp:
            log.append("fresh_otp_via_hermes_gws")
        else:
            otp = fetch_fresh_povo_otp_from_gmail(adb, ignore_otps=stale_otps, wait_seconds=55)
            if not otp:
                raise PovoAutomationError("fresh_otp_not_received_within_timeout")
            log.append("fresh_otp_via_c2_gmail")
            adb.sh(f"am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -f 0x10200000 -n {POVO_ACT}")
            time.sleep(2.5)
        with adb.ime_ascii_guard():
            pn = adb.dump_nodes()
            boxes = sorted(
                [n for n in pn if "EditText" in n["cls"] and n["bounds"] != "[0,0][0,0]"],
                key=lambda n: C2Adb.center(n["bounds"])[0],
            )
            if boxes:
                adb.tap_node(boxes[0], sleep_s=0.6)
            adb.sh(f"input text '{otp}'")
            time.sleep(4.0)

            check_nodes = adb.dump_nodes()
            post_boxes = sorted(
                [n for n in check_nodes if "EditText" in n["cls"] and n["bounds"] != "[0,0][0,0]"],
                key=lambda n: C2Adb.center(n["bounds"])[0],
            )
            if len(post_boxes) == 6 and sum(1 for b in post_boxes if b["text"].strip()) < 6:
                for idx, box in enumerate(post_boxes):
                    adb.tap_node(box, sleep_s=0.3)
                    adb.sh(f"input text '{otp[idx]}'")
                    time.sleep(0.3)
                time.sleep(3.5)

        # Tap explicit OTP confirm button if still on OTP screen
        after_otp = adb.dump_nodes()
        otp_submit = (
            find_node(after_otp, text="次へ")
            or find_node(after_otp, text="続ける")
            or find_node(after_otp, text="確認")
            or find_node(after_otp, rid="com.kddi.kdla.jp:id/btnPrimary")
        )
        if otp_submit and otp_submit["enabled"]:
            adb.tap_node(otp_submit, sleep_s=4.0)

        for _ in range(8):
            after = adb.dump_nodes()
            allow = find_node(after, rid="com.android.permissioncontroller:id/permission_allow_button")
            if allow:
                adb.tap_node(allow, sleep_s=1.5)
                continue
            skip = (
                find_node(after, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/btnPos", text="了解")
                or find_node(after, pkg=POVO_PKG, text="了解")
                or find_node(after, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/close")
                or find_node(after, pkg=POVO_PKG, text="あとで")
                or find_node(after, pkg=POVO_PKG, text="スキップ")
                or find_node(after, pkg=POVO_PKG, text="閉じる")
                or find_node(after, pkg=POVO_PKG, text="OK")
            )
            if skip:
                adb.tap_node(skip, sleep_s=1.5)
                continue
            break
        return {"status": "fresh_login_completed", "log": log}

    raise PovoAutomationError(f"unexpected_login_state:{collect_texts(nodes, None, 15)}")


def _dismiss_common_povo_overlays(adb: C2Adb, nodes: list[dict[str, Any]]) -> bool:
    for finder in (
        lambda ns: find_node(ns, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/btnPos", text="了解"),
        lambda ns: find_node(ns, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/close"),
        lambda ns: find_node(ns, pkg=POVO_PKG, text="閉じる"),
        lambda ns: find_node(ns, pkg=POVO_PKG, desc_contains="閉じる"),
        lambda ns: find_node(ns, pkg=POVO_PKG, text="スキップ"),
        lambda ns: find_node(ns, pkg=POVO_PKG, text="あとで"),
        lambda ns: find_node(ns, pkg=POVO_PKG, text="今はしない"),
        lambda ns: find_node(ns, pkg=POVO_PKG, text="了解"),
        lambda ns: next(
            (
                n for n in ns
                if n["pkg"] == POVO_PKG
                and n["click"]
                and n["bounds"]
                and n["bounds"] != "[0,0][0,0]"
                and any(tok in n["id"].lower() for tok in ("close", "dismiss", "cancel"))
            ),
            None,
        ),
    ):
        hit = finder(nodes)
        if hit:
            adb.tap_node(hit, sleep_s=1.4)
            return True
    return False


def agentic_ui_recover_to_promo(adb: C2Adb, max_steps: int = 6) -> list[dict[str, Any]] | None:
    """Preparation-only agentic fallback for unexpected campaign popups or UI shifts.

    Strictly restricted to reaching `com.kddi.kdla.jp:id/promo_code_input_text`.
    Never permitted to tap purchase/submit buttons (`validate_button`, `利用する`, `購入`, `申し込む`).
    """
    agent_cmd = os.environ.get("POVO_AGENTIC_CMD", "").strip()
    if not agent_cmd:
        hermes_bin = Path.home() / ".local" / "bin" / "hermes"
        if hermes_bin.exists():
            agent_cmd = f"{hermes_bin} chat -q"
        else:
            return None

    forbidden_labels = ("利用する", "購入", "申し込む", "スワイプで購入", "トッピングを購入", "validate_button")
    for _ in range(max_steps):
        nodes = adb.dump_nodes()
        if find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/promo_code_input_text"):
            return nodes
        if _dismiss_common_povo_overlays(adb, nodes):
            continue
        summary = [
            {
                "cls": n["cls"],
                "id": n["id"],
                "text": n["text"][:80],
                "desc": n["desc"][:80],
                "bounds": n["bounds"],
                "click": n["click"],
            }
            for n in nodes
            if n["pkg"] == POVO_PKG and n["bounds"] and n["bounds"] != "[0,0][0,0]" and (n["text"] or n["desc"] or n["click"])
        ][:45]
        prompt = (
            "You are recovering an Android povo2.0 app screen to reach the promo code input screen "
            "(id: com.kddi.kdla.jp:id/promo_code_input_text). "
            "Dismiss any campaign popup/modal or scroll/navigate to the 'プロモコード' tile. "
            "NEVER tap purchase or promo-apply buttons. "
            "Reply ONLY with one JSON object: "
            '{"action":"tap","x":int,"y":int} or {"action":"swipe","x1":int,"y1":int,"x2":int,"y2":int} '
            'or {"action":"back"} or {"action":"abort"}. '
            f"Nodes: {json.dumps(summary, ensure_ascii=False)}"
        )
        try:
            raw = subprocess.check_output(
                [*agent_cmd.split(), prompt],
                text=True,
                timeout=35.0,
            )
            m = re.search(r"\{[^{}]*\"action\"[^{}]*\}", raw)
            if not m:
                return None
            plan = json.loads(m.group(0))
        except Exception:
            return None

        act = plan.get("action")
        if act == "tap":
            tx, ty = int(plan.get("x", 0)), int(plan.get("y", 0))
            blocked = any(
                any(bad in (n["text"] + n["desc"] + n["id"]) for bad in forbidden_labels)
                and C2Adb.point_in_bounds(tx, ty, n["bounds"])
                for n in nodes
                if n["bounds"] and n["bounds"] != "[0,0][0,0]"
            )
            if blocked:
                return None
            adb.tap_xy(tx, ty, sleep_s=2.0)
        elif act == "swipe":
            adb.swipe(
                int(plan.get("x1", 540)),
                int(plan.get("y1", 1400)),
                int(plan.get("x2", 540)),
                int(plan.get("y2", 450)),
                ms=350,
                sleep_s=1.4,
            )
        elif act == "back":
            adb.sh("input keyevent KEYCODE_BACK")
            time.sleep(1.5)
        else:
            return None
    final_nodes = adb.dump_nodes()
    if find_node(final_nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/promo_code_input_text"):
        return final_nodes
    return None


def navigate_to_povo_promo_screen(adb: C2Adb, account_email: str = DEFAULT_EMAIL) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    login_info = ensure_povo_logged_in(adb, account_email=account_email)
    time.sleep(1.8)

    for _ in range(10):
        nodes = adb.dump_nodes()
        if find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/promo_code_input_text"):
            return login_info, nodes
        if _dismiss_common_povo_overlays(adb, nodes):
            continue
        w, h = screen_dimensions(nodes)
        promo_btn = (
            find_node(nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/manageTileTitle", text="プロモコード")
            or find_node(nodes, pkg=POVO_PKG, text="プロモコード")
            or find_node(nodes, pkg=POVO_PKG, text_contains="プロモコード")
            or find_node(nodes, pkg=POVO_PKG, desc_contains="プロモコード")
        )
        if promo_btn:
            adb.tap_node(promo_btn, sleep_s=2.5)
            after = adb.dump_nodes()
            if find_node(after, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/promo_code_input_text") or find_node(after, pkg=POVO_PKG, cls="EditText"):
                return login_info, after
        adb.swipe(w // 2, int(h * 0.78), w // 2, int(h * 0.25), ms=350, sleep_s=1.2)

    recovered = agentic_ui_recover_to_promo(adb)
    if recovered is not None:
        login_info = {**login_info, "agentic_recovery": True}
        return login_info, recovered

    raise PovoAutomationError("promo_button_not_found_on_povo_home")


def stage_promo_code_on_screen(adb: C2Adb, code: str) -> dict[str, Any]:
    adb.type_ascii_verified(
        text=code,
        node_finder=lambda ns: (
            find_node(ns, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/promo_code_input_text")
            or find_node(ns, pkg=POVO_PKG, cls="EditText")
            or find_node(ns, pkg=POVO_PKG, text_contains="コードの入力はこちら")
            or find_node(ns, pkg=POVO_PKG, text_contains="プロモコードを入力")
            or find_node(ns, pkg=POVO_PKG, desc_contains="プロモコードを入力")
        ),
    )
    time.sleep(0.5)
    verify_nodes = adb.dump_nodes()
    submit_btn = (
        find_node(verify_nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/validate_button")
        or find_node(verify_nodes, pkg=POVO_PKG, text="利用する")
        or find_node(verify_nodes, pkg=POVO_PKG, text_contains="利用する")
        or find_node(verify_nodes, pkg=POVO_PKG, desc_contains="利用する")
        or find_node(verify_nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/btnPrimary")
    )
    if not submit_btn:
        adb.sh("input keyevent KEYCODE_BACK")
        time.sleep(0.7)
        verify_nodes = adb.dump_nodes()
        submit_btn = (
            find_node(verify_nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/validate_button")
            or find_node(verify_nodes, pkg=POVO_PKG, text="利用する")
            or find_node(verify_nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/btnPrimary")
        )
    if not submit_btn:
        raise PovoAutomationError("promo_submit_button_not_found")
    if not submit_btn.get("enabled", True):
        raise PovoAutomationError("promo_submit_button_disabled_after_input")
    return submit_btn


def apply_next_unused_code(
    adb: C2Adb,
    state_path: Path,
    *,
    account_email: str = DEFAULT_EMAIL,
    dry_run: bool = False,
    force_now: bool = False,
    stage_until_due: bool = True,
    post_expiry_seconds: int | None = None,
    prewarm_seconds: int | None = None,
    maximize_24h_window: bool = True,
    override_interval_hours: float | None = None,
    max_tries_per_cycle: int = 25,
    now: datetime | None = None,
) -> dict[str, Any]:
    current_now = (now or datetime.now(JST)).astimezone(JST)
    state = load_state(state_path)
    eff_post_sec = int(post_expiry_seconds if post_expiry_seconds is not None else state.get("post_expiry_seconds", 1))
    eff_prewarm = int(prewarm_seconds if prewarm_seconds is not None else state.get("prewarm_seconds", 120))

    if state.get("in_flight") is not None:
        raise PovoAutomationError("blocked_by_unverified_in_flight")

    due_dt: datetime | None = None
    next_apply_raw = state.get("next_apply_at")
    if isinstance(next_apply_raw, str) and next_apply_raw:
        due_dt = datetime.fromisoformat(next_apply_raw).astimezone(JST)

    if not force_now and due_dt is not None:
        seconds_until_due = (due_dt - current_now).total_seconds()
        if not stage_until_due and seconds_until_due > 0:
            return {
                "status": "not_due_yet",
                "next_apply_at": due_dt.isoformat(),
                "seconds_until_due": int(seconds_until_due),
            }
        if stage_until_due and seconds_until_due > eff_prewarm:
            return {
                "status": "not_in_prewarm_window",
                "next_apply_at": due_dt.isoformat(),
                "prewarm_at": (due_dt - timedelta(seconds=eff_prewarm)).isoformat(),
                "seconds_until_prewarm": int(seconds_until_due - eff_prewarm),
            }

    candidates = select_pending_candidates(state, today=current_now.date())
    save_state(state_path, state)
    if not candidates:
        return {"status": "queue_empty", "pending_codes": 0}

    was_awake = adb.wake_and_unlock()
    skipped: list[dict[str, Any]] = []
    try:
        login_info, _ = navigate_to_povo_promo_screen(adb, account_email=account_email)

        for idx, target in enumerate(candidates[:max_tries_per_cycle]):
            code = str(target["code"]).strip().upper()
            submit_btn = stage_promo_code_on_screen(adb, code)

            if dry_run:
                res = {
                    "status": "dry_run_staged_ready",
                    "login_path": login_info["status"],
                    "masked_code": mask_code(code),
                    "kind": target.get("kind"),
                    "expires_on": target.get("expires_on"),
                    "submit_bounds": submit_btn["bounds"],
                }
                append_event(state, "dry_run", res)
                save_state(state_path, state)
                return res

            if idx == 0 and not force_now and stage_until_due and due_dt is not None and now is None:
                while True:
                    rem = (due_dt - datetime.now(JST)).total_seconds()
                    if rem <= 0:
                        break
                    if rem > 15:
                        adb.sh("input keyevent KEYCODE_WAKEUP >/dev/null 2>&1 || true")
                        time.sleep(min(10.0, rem - 5.0))
                    elif rem > 1.0:
                        time.sleep(0.5)
                    else:
                        time.sleep(min(0.1, rem))

            state["in_flight"] = {"code": code, "started_at": datetime.now(JST).isoformat()}
            save_state(state_path, state)

            adb.tap_node(submit_btn, sleep_s=4.5)
            after_nodes = adb.dump_nodes()
            after_text = "\n".join(collect_texts(after_nodes, POVO_PKG, 50))
            verdict = classify_povo_promo_result(after_text, after_nodes=after_nodes, submitted_code=code)
            cat = verdict["category"]

            if cat == "applied":
                completed_at = now.astimezone(JST) if now is not None else datetime.now(JST)
                kind = str(target.get("kind") or "7d")
                next_due = compute_next_apply_after_success(
                    completed_at,
                    kind,
                    post_expiry_seconds=eff_post_sec,
                    maximize_24h_window=maximize_24h_window,
                    override_interval_hours=override_interval_hours,
                )
                target["status"] = "applied"
                target["applied_at"] = completed_at.isoformat()
                target["last_error_code"] = None
                target["last_error_message"] = None
                state["in_flight"] = None
                state["last_applied_at"] = completed_at.isoformat()
                state["active_data_ends_at"] = (next_due - timedelta(seconds=eff_post_sec)).isoformat()
                state["next_apply_at"] = next_due.isoformat()
                res = {
                    "status": "applied",
                    "login_path": login_info["status"],
                    "masked_code": mask_code(code),
                    "kind": kind,
                    "skipped": skipped,
                    "next_apply_at": next_due.isoformat(),
                    "remaining_pending": sum(1 for c in state["codes"] if c.get("status") == "pending"),
                }
                append_event(state, "applied", res)
                save_state(state_path, state)
                return res

            if cat == "active_overlap":
                retry_at = (now.astimezone(JST) if now is not None else datetime.now(JST)) + timedelta(seconds=65)
                target["status"] = "pending"
                target["last_error_code"] = verdict["error_code"]
                target["last_error_message"] = verdict["message"]
                state["in_flight"] = None
                if not force_now:
                    state["next_apply_at"] = retry_at.isoformat()
                res = {
                    "status": "active_overlap_preserved_pending",
                    "login_path": login_info["status"],
                    "masked_code": mask_code(code),
                    "error_code": verdict["error_code"],
                    "error_message": verdict["message"],
                    "next_apply_at": state.get("next_apply_at"),
                }
                append_event(state, "active_overlap", res)
                save_state(state_path, state)
                return res

            if cat in ("temporary_error", "rate_limited"):
                cooldown_min = 5 if cat == "rate_limited" else 3
                retry_at = (now.astimezone(JST) if now is not None else datetime.now(JST)) + timedelta(minutes=cooldown_min)
                target["status"] = "pending"
                target["last_error_code"] = verdict["error_code"]
                target["last_error_message"] = verdict["message"]
                state["in_flight"] = None
                state["next_apply_at"] = retry_at.isoformat()
                res_status = "rate_limited_retry_scheduled" if cat == "rate_limited" else "temporary_error_retry_scheduled"
                res = {
                    "status": res_status,
                    "masked_code": mask_code(code),
                    "error_code": verdict["error_code"],
                    "retry_at": state.get("next_apply_at"),
                }
                append_event(state, cat, res)
                save_state(state_path, state)
                return res

            if cat in ("expired", "used_or_invalid"):
                target["status"] = "expired" if cat == "expired" else "used_or_rejected"
                target["checked_at"] = datetime.now(JST).isoformat()
                target["last_error_code"] = verdict["error_code"]
                target["last_error_message"] = verdict["message"]
                state["in_flight"] = None
                save_state(state_path, state)
                skipped.append({"code": mask_code(code), "category": cat, "error_code": verdict["error_code"]})

                ok_close = (
                    find_node(after_nodes, pkg=POVO_PKG, text="OK")
                    or find_node(after_nodes, pkg=POVO_PKG, text="閉じる")
                    or find_node(after_nodes, pkg=POVO_PKG, text="戻る")
                )
                if ok_close:
                    adb.tap_node(ok_close, sleep_s=1.5)
                time.sleep(1.5)
                promo_nodes = adb.dump_nodes()
                if not find_node(promo_nodes, pkg=POVO_PKG, cls="EditText"):
                    navigate_to_povo_promo_screen(adb, account_email=account_email)
                continue

            res = {
                "status": "submit_unverified_in_flight_retained",
                "masked_code": mask_code(code),
                "error_code": verdict["error_code"],
                "message": verdict["message"],
            }
            append_event(state, "submit_unverified", res)
            save_state(state_path, state)
            return res

        return {"status": "all_candidates_skipped", "skipped": skipped}
    finally:
        adb.restore_sleep(was_awake)


def run_daemon(
    adb: C2Adb,
    state_path: Path,
    lock_path: Path,
    *,
    account_email: str = DEFAULT_EMAIL,
    poll_seconds: int = 20,
    sync_interval_hours: float = 6.0,
    maximize_24h_window: bool = True,
    override_interval_hours: float | None = None,
) -> int:
    while True:
        now = datetime.now(JST)
        try:
            with file_lock(lock_path):
                state = load_state(state_path)
                prewarm_s = int(state.get("prewarm_seconds", 120))
                last_sync_raw = state.get("last_sync_at")
                need_sync = True
                if isinstance(last_sync_raw, str) and last_sync_raw:
                    elapsed_h = (now - datetime.fromisoformat(last_sync_raw).astimezone(JST)).total_seconds() / 3600.0
                    need_sync = elapsed_h >= sync_interval_hours

                pending_cnt = sum(1 for c in state["codes"] if c.get("status") == "pending")
                next_raw = state.get("next_apply_at")
                in_prewarm = False
                if pending_cnt > 0 and isinstance(next_raw, str) and next_raw.strip():
                    rem = (datetime.fromisoformat(next_raw).astimezone(JST) - now).total_seconds()
                    in_prewarm = rem <= prewarm_s

                if need_sync and not in_prewarm:
                    adb.connect()
                    sync_res = inspect_c2_gmail_and_sync_state(adb, state_path)
                    print(json.dumps({"event": "gmail_synced", "at": now.isoformat(), **sync_res}, ensure_ascii=False), flush=True)
                    state = load_state(state_path)
                    pending_cnt = sum(1 for c in state["codes"] if c.get("status") == "pending")
                    next_raw = state.get("next_apply_at")
                should_stage = pending_cnt > 0 and (
                    not next_raw
                    or (datetime.fromisoformat(next_raw).astimezone(JST) - now).total_seconds() <= prewarm_s
                )
                if should_stage:
                    adb.connect()
                    apply_res = apply_next_unused_code(
                        adb,
                        state_path,
                        account_email=account_email,
                        stage_until_due=True,
                        maximize_24h_window=maximize_24h_window,
                        override_interval_hours=override_interval_hours,
                    )
                    print(json.dumps({"event": "apply_cycle", "at": now.isoformat(), **apply_res}, ensure_ascii=False), flush=True)
        except Exception as exc:
            print(
                json.dumps({"event": "daemon_cycle_error", "at": now.isoformat(), "error": f"{exc.__class__.__name__}:{exc}"}, ensure_ascii=False),
                file=sys.stderr,
                flush=True,
            )
        time.sleep(max(10, poll_seconds))


def install_macos_launchd(
    script_path: Path,
    state_path: Path,
    email_addr: str,
    *,
    lock_path: Path | None = None,
    adb_port: int = 5038,
    endpoint: str | None = None,
    worker_c2: bool = False,
) -> dict[str, str]:
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    LAUNCHD_PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    prog_args = [
        sys.executable,
        str(script_path.resolve()),
        "--state-file",
        str(state_path.expanduser().resolve()),
    ]
    if lock_path is not None:
        prog_args.extend(["--lock-file", str(lock_path.expanduser().resolve())])
    if email_addr:
        prog_args.extend(["--email", email_addr])
    if worker_c2:
        prog_args.append("--worker-c2")
    elif adb_port != 5038:
        prog_args.extend(["--adb-port", str(adb_port)])
    if endpoint:
        prog_args.extend(["--endpoint", endpoint])
    prog_args.append("daemon")

    plist_obj = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": prog_args,
        "WorkingDirectory": str(script_path.resolve().parent),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_dir / "povo-c2-promo-daemon.out.log"),
        "StandardErrorPath": str(log_dir / "povo-c2-promo-daemon.err.log"),
        "EnvironmentVariables": {
            "ADB_MDNS_AUTO_CONNECT": "",
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        },
    }
    with LAUNCHD_PLIST_PATH.open("wb") as fp:
        plistlib.dump(plist_obj, fp)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(LAUNCHD_PLIST_PATH)], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(LAUNCHD_PLIST_PATH)], check=True)
    return {"status": "installed_and_started", "plist": str(LAUNCHD_PLIST_PATH), "label": LAUNCHD_LABEL}


def build_status_summary(state_path: Path) -> dict[str, Any]:
    state = load_state(state_path)
    return {
        "account_email": state.get("account_email"),
        "device_serial": state.get("device_serial"),
        "post_expiry_seconds": state.get("post_expiry_seconds", 1),
        "prewarm_seconds": state.get("prewarm_seconds", 120),
        "active_data_ends_at": state.get("active_data_ends_at"),
        "next_apply_at": state.get("next_apply_at"),
        "last_sync_at": state.get("last_sync_at"),
        "last_applied_at": state.get("last_applied_at"),
        "has_in_flight": state.get("in_flight") is not None,
        "counts": {
            st: sum(1 for c in state["codes"] if c.get("status") == st)
            for st in ("pending", "applied", "used_or_rejected", "expired")
        },
        "pending_queue": [
            {
                "seq": c.get("sequence_in_email"),
                "masked_code": mask_code(c["code"]),
                "kind": c.get("kind"),
                "expires_on": c.get("expires_on"),
                "last_error_code": c.get("last_error_code"),
            }
            for c in state["codes"]
            if c.get("status") == "pending"
        ],
    }


def verify_dual_login_paths(
    adb: C2Adb,
    state_path: Path,
    *,
    account_email: str = DEFAULT_EMAIL,
) -> dict[str, Any]:
    """Verify both initial login staging and cold-restart saved-session promo flow on device."""
    step1 = apply_next_unused_code(
        adb,
        state_path,
        account_email=account_email,
        dry_run=True,
        force_now=True,
    )
    adb.sh(f"am force-stop {POVO_PKG}")
    time.sleep(2.0)
    step2 = apply_next_unused_code(
        adb,
        state_path,
        account_email=account_email,
        dry_run=False,
        force_now=True,
    )
    state = load_state(state_path)
    out = {"step1_initial_stage": step1, "step2_saved_session_apply": step2}
    append_event(state, "verify_dual_path", out)
    save_state(state_path, state)
    return out


def check_expiring_codes(
    adb: C2Adb,
    state_path: Path,
    *,
    expires_on: str,
    account_email: str = DEFAULT_EMAIL,
    pace_seconds: float = 4.0,
    cooldown_seconds: int = 300,
    max_cooldown_rounds: int = 2,
) -> dict[str, Any]:
    """Sequentially verify whether pending codes with a given `expires_on` are used or still valid."""
    state = load_state(state_path)
    if state.get("in_flight") is not None:
        raise PovoAutomationError("blocked_by_unverified_in_flight")

    targets = [
        c for c in state.get("codes", [])
        if c.get("status") == "pending" and c.get("expires_on") == expires_on
    ]
    targets.sort(key=lambda c: int(c.get("sequence_in_email", 0) or 0))
    if not targets:
        return {"status": "no_matching_pending_codes", "expires_on": expires_on, "results": []}

    results: list[dict[str, Any]] = []
    cooldowns_used = 0
    was_awake = adb.wake_and_unlock()
    try:
        login_info, _ = navigate_to_povo_promo_screen(adb, account_email=account_email)
        idx = 0
        while idx < len(targets):
            target = targets[idx]
            code = str(target["code"]).strip().upper()
            submit_btn = stage_promo_code_on_screen(adb, code)
            state["in_flight"] = {"code": code, "started_at": datetime.now(JST).isoformat(), "source": "check_expiring"}
            save_state(state_path, state)
            adb.tap_node(submit_btn, sleep_s=4.5)
            after_nodes = adb.dump_nodes()
            after_text = "\n".join(collect_texts(after_nodes, POVO_PKG, 50))
            verdict = classify_povo_promo_result(after_text, after_nodes=after_nodes, submitted_code=code)
            cat = verdict["category"]

            ok_close = (
                find_node(after_nodes, pkg=POVO_PKG, text="OK")
                or find_node(after_nodes, pkg=POVO_PKG, text="閉じる")
                or find_node(after_nodes, pkg=POVO_PKG, text="戻る")
            )
            if ok_close:
                adb.tap_node(ok_close, sleep_s=1.2)

            if cat in ("rate_limited", "temporary_error"):
                state["in_flight"] = None
                target["last_error_code"] = verdict["error_code"]
                target["last_error_message"] = verdict["message"]
                append_event(state, "check_expiring_cooldown", {
                    "masked_code": mask_code(code),
                    "category": cat,
                    "error_code": verdict["error_code"],
                    "message": verdict["message"],
                    "cooldown_seconds": cooldown_seconds,
                })
                save_state(state_path, state)
                if cooldowns_used >= max_cooldown_rounds:
                    return {
                        "status": "paused_for_rate_limit",
                        "login_path": login_info["status"],
                        "expires_on": expires_on,
                        "cooldowns_used": cooldowns_used,
                        "paused_at_code": mask_code(code),
                        "error_code": verdict["error_code"],
                        "message": verdict["message"],
                        "results": results,
                        "remaining": len(targets) - idx,
                    }
                cooldowns_used += 1
                print(
                    json.dumps(
                        {
                            "event": "cooldown_wait",
                            "code": mask_code(code),
                            "category": cat,
                            "sleep_seconds": cooldown_seconds,
                            "round": cooldowns_used,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                time.sleep(cooldown_seconds)
                adb.wake_and_unlock()
                promo_nodes = adb.dump_nodes()
                if not find_node(promo_nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/promo_code_input_text"):
                    navigate_to_povo_promo_screen(adb, account_email=account_email)
                continue

            if cat in ("used_or_invalid", "expired"):
                state["in_flight"] = None
                target["status"] = "expired" if cat == "expired" else "used_or_rejected"
                target["checked_at"] = datetime.now(JST).isoformat()
                target["last_error_code"] = verdict["error_code"]
                target["last_error_message"] = verdict["message"]
                save_state(state_path, state)
                results.append({
                    "seq": target.get("sequence_in_email"),
                    "masked_code": mask_code(code),
                    "outcome": target["status"],
                    "error_code": verdict["error_code"],
                    "message": verdict["message"],
                })
            elif cat == "active_overlap":
                state["in_flight"] = None
                target["status"] = "pending"
                target["checked_at"] = datetime.now(JST).isoformat()
                target["last_error_code"] = verdict["error_code"]
                target["last_error_message"] = f"未使用確認済み（適用中重複）: {verdict['message']}"
                save_state(state_path, state)
                results.append({
                    "seq": target.get("sequence_in_email"),
                    "masked_code": mask_code(code),
                    "outcome": "verified_unused_active_overlap",
                    "error_code": verdict["error_code"],
                    "message": verdict["message"],
                })
            elif cat == "applied":
                now_dt = datetime.now(JST)
                eff_post_sec = int(state.get("post_expiry_seconds", 1))
                kind = str(target.get("kind") or "7d")
                next_due = compute_next_apply_after_success(
                    now_dt,
                    kind,
                    post_expiry_seconds=eff_post_sec,
                )
                state["in_flight"] = None
                target["status"] = "applied"
                target["applied_at"] = now_dt.isoformat()
                target["last_error_code"] = None
                target["last_error_message"] = None
                state["last_applied_at"] = now_dt.isoformat()
                state["active_data_ends_at"] = (next_due - timedelta(seconds=eff_post_sec)).isoformat()
                state["next_apply_at"] = next_due.isoformat()
                save_state(state_path, state)
                results.append({
                    "seq": target.get("sequence_in_email"),
                    "masked_code": mask_code(code),
                    "outcome": "applied",
                    "error_code": None,
                    "message": verdict["message"],
                    "next_apply_at": next_due.isoformat(),
                })
                return {
                    "status": "stopped_on_applied",
                    "login_path": login_info["status"],
                    "expires_on": expires_on,
                    "next_apply_at": next_due.isoformat(),
                    "results": results,
                }
            else:
                target["last_error_code"] = verdict["error_code"]
                target["last_error_message"] = verdict["message"]
                save_state(state_path, state)
                results.append({
                    "seq": target.get("sequence_in_email"),
                    "masked_code": mask_code(code),
                    "outcome": "unknown",
                    "error_code": verdict["error_code"],
                    "message": verdict["message"],
                })
                return {
                    "status": "stopped_on_unknown_dialog",
                    "login_path": login_info["status"],
                    "expires_on": expires_on,
                    "results": results,
                }

            idx += 1
            if idx < len(targets):
                time.sleep(max(1.0, pace_seconds))
                promo_nodes = adb.dump_nodes()
                if not find_node(promo_nodes, pkg=POVO_PKG, rid="com.kddi.kdla.jp:id/promo_code_input_text"):
                    navigate_to_povo_promo_screen(adb, account_email=account_email)

        append_event(state, "check_expiring_done", {"expires_on": expires_on, "checked": len(results)})
        save_state(state_path, state)
        return {
            "status": "completed",
            "login_path": login_info["status"],
            "expires_on": expires_on,
            "cooldowns_used": cooldowns_used,
            "results": results,
        }
    finally:
        adb.restore_sleep(was_awake)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--adb-port", type=int, default=5038)
    ap.add_argument("--endpoint", default=None)
    ap.add_argument("--worker-c2", action="store_true")
    ap.add_argument("--email", default=None)
    ap.add_argument("--state-file", type=Path, default=None)
    ap.add_argument("--lock-file", type=Path, default=None)
    ap.add_argument("--post-expiry-seconds", type=int, default=None)
    ap.add_argument("--prewarm-seconds", type=int, default=None)
    ap.add_argument("--interval-hours", type=float, default=None)
    ap.add_argument("--no-maximize-24h", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-now", action="store_true")
    ap.add_argument("--max-tries", type=int, default=25)
    ap.add_argument("--expires-on", default="2026-12-21")
    ap.add_argument("--pace-seconds", type=float, default=4.0)
    ap.add_argument("--cooldown-seconds", type=int, default=300)
    ap.add_argument("--max-cooldown-rounds", type=int, default=2)
    ap.add_argument("--poll-seconds", type=int, default=20)
    ap.add_argument("--sync-interval-hours", type=float, default=6.0)
    ap.add_argument(
        "command",
        choices=(
            "bootstrap",
            "sync-queue",
            "auto-login",
            "apply-next",
            "check-expiring",
            "verify-dual-path",
            "status",
            "daemon",
            "install-launchd",
        ),
    )
    args = ap.parse_args(argv)
    state_path, lock_path, account_email = resolve_runtime_paths(
        state_file=args.state_file,
        lock_file=args.lock_file,
        account_email=args.email,
    )

    if args.command == "status":
        print(json.dumps(build_status_summary(state_path), ensure_ascii=False, indent=2))
        return 0

    if args.command == "install-launchd":
        res = install_macos_launchd(
            Path(__file__),
            state_path,
            account_email,
            lock_path=lock_path,
            adb_port=args.adb_port,
            endpoint=args.endpoint,
            worker_c2=args.worker_c2,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    adb = C2Adb(adb_port=args.adb_port, endpoint=args.endpoint, worker_c2=args.worker_c2)

    if args.command == "daemon":
        return run_daemon(
            adb,
            state_path,
            lock_path,
            account_email=account_email,
            poll_seconds=args.poll_seconds,
            sync_interval_hours=args.sync_interval_hours,
            maximize_24h_window=not args.no_maximize_24h,
            override_interval_hours=args.interval_hours,
        )

    with file_lock(lock_path):
        adb.connect()
        if args.command == "sync-queue":
            res = inspect_c2_gmail_and_sync_state(adb, state_path, post_expiry_seconds=args.post_expiry_seconds)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "auto-login":
            was_awake = adb.wake_and_unlock()
            try:
                res = ensure_povo_logged_in(adb, account_email=account_email)
            finally:
                adb.restore_sleep(was_awake)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "bootstrap":
            sync_res = inspect_c2_gmail_and_sync_state(adb, state_path, post_expiry_seconds=args.post_expiry_seconds)
            was_awake = adb.wake_and_unlock()
            try:
                login_res = ensure_povo_logged_in(adb, account_email=account_email)
            finally:
                adb.restore_sleep(was_awake)
            print(
                json.dumps(
                    {"sync": sync_res, "login": login_res, "status": build_status_summary(state_path)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.command == "verify-dual-path":
            res = verify_dual_login_paths(adb, state_path, account_email=account_email)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "check-expiring":
            res = check_expiring_codes(
                adb,
                state_path,
                expires_on=args.expires_on,
                account_email=account_email,
                pace_seconds=args.pace_seconds,
                cooldown_seconds=args.cooldown_seconds,
                max_cooldown_rounds=args.max_cooldown_rounds,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "apply-next":
            res = apply_next_unused_code(
                adb,
                state_path,
                account_email=account_email,
                dry_run=args.dry_run,
                force_now=args.force_now,
                post_expiry_seconds=args.post_expiry_seconds,
                prewarm_seconds=args.prewarm_seconds,
                maximize_24h_window=not args.no_maximize_24h,
                override_interval_hours=args.interval_hours,
                max_tries_per_cycle=args.max_tries,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["status"] in (
                "applied",
                "dry_run_staged_ready",
                "not_due_yet",
                "not_in_prewarm_window",
                "active_overlap_preserved_pending",
                "queue_empty",
            ) else 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
