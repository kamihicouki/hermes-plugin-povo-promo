#!/usr/bin/env python3
"""Local web management board for povo2.0 promo code queue & schedule (127.0.0.1:8787)."""
from __future__ import annotations

import argparse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any
from urllib.parse import urlparse

import povo_c2_auto as povo

STATE_PATH = povo.DEFAULT_STATE_FILE
LOCK_PATH = povo.DEFAULT_LOCK_FILE
TASK_MUTEX = threading.Lock()
TASK_INFO: dict[str, Any] = {"running": False, "name": None, "last_result": None}

HTML_DOCUMENT = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>povo2.0 プロモコード管理ボード</title>
<style>
  :root {
    --bg: #f4f3ef; --surface: #ffffff; --ink: #1b1b19; --muted: #6c6b66;
    --line: #dfddd6; --accent: #ea5b0c; --ok: #1e6f43; --err: #b42318;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Helvetica Neue", -apple-system, BlinkMacSystemFont, sans-serif; background: var(--bg); color: var(--ink); }
  .wrap { max-width: 1120px; margin: 0 auto; padding: 28px 24px 56px; }
  header { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 12px; margin-bottom: 22px; border-bottom: 1px solid var(--line); padding-bottom: 14px; }
  h1 { font-size: 19px; margin: 0; font-weight: 600; letter-spacing: -0.01em; }
  .sub { font-size: 12px; color: var(--muted); }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 20px; }
  .card { background: var(--surface); border: 1px solid var(--line); border-radius: 6px; padding: 14px 16px; }
  .k { font-size: 11px; color: var(--muted); margin-bottom: 6px; }
  .v { font-size: 20px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .v.sm { font-size: 14px; font-weight: 500; }
  .bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; align-items: center; }
  button {
    border: 1px solid var(--line); background: var(--surface); color: var(--ink);
    padding: 8px 13px; border-radius: 4px; font-size: 12px; font-weight: 500; cursor: pointer;
  }
  button.primary { background: var(--ink); color: #fff; border-color: var(--ink); }
  button.accent { background: var(--accent); color: #fff; border-color: var(--accent); }
  button.danger { color: var(--err); border-color: #ecc8c5; }
  input, select {
    border: 1px solid var(--line); border-radius: 4px; padding: 7px 10px; font-size: 13px; background: #fff; color: var(--ink);
  }
  table { width: 100%; border-collapse: collapse; background: var(--surface); border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
  th, td { padding: 10px 12px; border-bottom: 1px solid var(--line); font-size: 13px; text-align: left; }
  th { background: #faf9f6; color: var(--muted); font-weight: 600; font-size: 11px; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-variant-numeric: tabular-nums; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 3px; font-size: 11px; font-weight: 600; }
  .st-pending { background: #eef2f6; color: #1d4ed8; }
  .st-applied { background: #e8f5ee; color: var(--ok); }
  .st-used_or_rejected { background: #efeeea; color: var(--muted); }
  .st-expired { background: #fdecea; color: var(--err); }
  .row-actions { display: flex; gap: 6px; flex-wrap: wrap; }
  .row-actions button { padding: 4px 8px; font-size: 11px; }
  .section-title { font-size: 13px; font-weight: 600; margin: 24px 0 10px; color: var(--muted); }
  pre { background: #191918; color: #e7e5df; padding: 14px; border-radius: 6px; font-size: 12px; overflow-x: auto; max-height: 240px; margin: 0; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>povo2.0 プロモコード管理ダッシュボード</h1>
      <div class="sub" id="metaLine">読込中...</div>
    </div>
    <div class="sub mono" id="jobStatus">IDLE</div>
  </header>

  <div class="grid">
    <div class="card"><div class="k">現在適用中の終了時刻</div><div class="v sm mono" id="activeEnd">-</div></div>
    <div class="card"><div class="k">次回 +1秒 適用予定時刻</div><div class="v sm mono" id="nextApply">-</div></div>
    <div class="card"><div class="k">次回適用カウントダウン</div><div class="v mono" id="countdown">-</div></div>
    <div class="card"><div class="k">未使用 / 適用済 / 使用済・期限切</div><div class="v mono" id="counts">-</div></div>
  </div>

  <div class="bar">
    <button class="primary" onclick="triggerJob('sync-queue')">Gmail同期</button>
    <button onclick="triggerJob('auto-login')">ログイン状態確認</button>
    <button onclick="triggerJob('dry-run')">Dry-Run（入力検証）</button>
    <button onclick="triggerJob('verify-dual-path')">2経路検証（新規＋既存）</button>
    <button class="accent" onclick="triggerJob('apply-now')">今すぐ1件試行</button>
    <button onclick="clearInFlight()" id="btnClearInFlight" style="display:none" class="danger">in_flight解除</button>
    <label style="margin-left:auto;font-size:12px;color:var(--muted);cursor:pointer">
      <input type="checkbox" id="toggleReveal" onchange="render()" /> コード全文を表示
    </label>
  </div>

  <div class="card" style="margin-bottom:16px">
    <div class="k" style="margin-bottom:8px">タイミング設定（終了前の事前ログイン・入力待機 → 終了+N秒タップ）</div>
    <div class="bar" style="margin:0">
      <label class="sub">終了後オフセット(秒): <input id="cfgOffset" type="number" min="1" max="300" style="width:72px" class="mono" /></label>
      <label class="sub">事前準備開始(秒前): <input id="cfgPrewarm" type="number" min="30" max="600" style="width:82px" class="mono" /></label>
      <label class="sub">次回適用ISO時刻: <input id="cfgNextApply" type="text" style="width:240px" class="mono" /></label>
      <button onclick="saveConfig()">設定保存</button>
    </div>
  </div>

  <div class="card" style="margin-bottom:18px">
    <div class="k" style="margin-bottom:8px">プロモコード・プリペイドコード追加</div>
    <div class="bar" style="margin:0">
      <input id="newCode" placeholder="EXAMPLECODE..." class="mono" style="width:210px" />
      <select id="newKind">
        <option value="7d">7日間使い放題 (7d)</option>
        <option value="24h">24時間使い放題 (24h)</option>
        <option value="3d">3日間使い放題 (3d)</option>
        <option value="6h">6時間使い放題 (6h)</option>
      </select>
      <input id="newExp" type="date" class="mono" />
      <button class="primary" onclick="addCode()">追加</button>
    </div>
  </div>

  <table>
    <thead>
      <tr>
        <th>#</th>
        <th>コード</th>
        <th>種別</th>
        <th>入力期限</th>
        <th>状態</th>
        <th>エラーコード / 判定メモ</th>
        <th>操作</th>
      </tr>
    </thead>
    <tbody id="codeRows"></tbody>
  </table>

  <div class="section-title">エラーコード意味・自動対処ルール</div>
  <table style="margin-bottom:18px">
    <thead><tr><th>コード</th><th>意味</th><th>詳細</th><th>自動対処</th></tr></thead>
    <tbody id="errorCatalogRows"></tbody>
  </table>

  <div class="section-title">イベント履歴（最新50件）</div>
  <pre id="eventsBox">[]</pre>
</div>

<script>
let STATE = null;
let ERROR_CATALOG = {};

function mask(c) {
  if (!c || c.length <= 7) return "***";
  if (c.length <= 10) return c.slice(0, 2) + "***" + c.slice(-2);
  return c.slice(0, 4) + "***" + c.slice(-3);
}

async function fetchState() {
  const r = await fetch("/api/state");
  const data = await r.json();
  STATE = data.state;
  ERROR_CATALOG = data.error_catalog || {};
  const job = data.job;
  document.getElementById("jobStatus").textContent = job.running
    ? `RUNNING: ${job.name}`
    : (job.last_result ? `LAST: ${job.name} (${job.last_result.status || "OK"})` : "IDLE");
  render();
}

function render() {
  if (!STATE) return;
  const reveal = document.getElementById("toggleReveal").checked;
  document.getElementById("metaLine").textContent =
    `${STATE.account_email} · Serial ${STATE.device_serial} · 最終同期: ${STATE.last_sync_at || "-"}`;
  document.getElementById("activeEnd").textContent = STATE.active_data_ends_at || "-";
  document.getElementById("nextApply").textContent = STATE.next_apply_at || "-";
  if (document.activeElement.id !== "cfgOffset") document.getElementById("cfgOffset").value = STATE.post_expiry_seconds ?? 1;
  if (document.activeElement.id !== "cfgPrewarm") document.getElementById("cfgPrewarm").value = STATE.prewarm_seconds ?? 120;
  if (document.activeElement.id !== "cfgNextApply") document.getElementById("cfgNextApply").value = STATE.next_apply_at || "";
  document.getElementById("btnClearInFlight").style.display = STATE.in_flight ? "inline-block" : "none";

  const codes = STATE.codes || [];
  const cnt = (s) => codes.filter(c => c.status === s).length;
  document.getElementById("counts").textContent =
    `${cnt("pending")} / ${cnt("applied")} / ${cnt("used_or_rejected") + cnt("expired")}`;

  const tbody = document.getElementById("codeRows");
  tbody.innerHTML = "";
  const allowedStatuses = new Set(["pending", "applied", "used_or_rejected", "expired"]);
  codes.forEach((c, idx) => {
    const tr = document.createElement("tr");
    const meta = c.last_error_code ? ERROR_CATALOG[String(c.last_error_code).toUpperCase()] : null;
    const errSummary = c.last_error_code
      ? `${c.last_error_code}${meta ? ' (' + meta.label + ')' : ''}`
      : "";
    const errFull = [errSummary, c.last_error_message].filter(Boolean).join(" — ");

    const tdSeq = document.createElement("td");
    tdSeq.className = "mono";
    tdSeq.textContent = String(c.sequence_in_email ?? (idx + 1));

    const tdCode = document.createElement("td");
    tdCode.className = "mono";
    tdCode.textContent = reveal ? String(c.code || "") : mask(String(c.code || ""));

    const tdKind = document.createElement("td");
    tdKind.className = "mono";
    tdKind.textContent = String(c.kind || "-");

    const tdExp = document.createElement("td");
    tdExp.className = "mono";
    tdExp.textContent = String(c.expires_on || "-");

    const tdStatus = document.createElement("td");
    const badge = document.createElement("span");
    const st = allowedStatuses.has(c.status) ? c.status : "used_or_rejected";
    badge.className = `badge st-${st}`;
    badge.textContent = String(c.status || "-");
    tdStatus.appendChild(badge);

    const tdErr = document.createElement("td");
    tdErr.style.cssText = "max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap";
    const errDisplay = errFull || (c.applied_at || "-");
    tdErr.title = String(errDisplay);
    tdErr.textContent = String(errDisplay);

    const tdActions = document.createElement("td");
    tdActions.className = "row-actions";
    const btnPending = document.createElement("button");
    btnPending.textContent = "未使用へ";
    btnPending.addEventListener("click", () => setStatus(String(c.code || ""), "pending"));
    const btnUsed = document.createElement("button");
    btnUsed.textContent = "使用済へ";
    btnUsed.addEventListener("click", () => setStatus(String(c.code || ""), "used_or_rejected"));
    const btnDel = document.createElement("button");
    btnDel.className = "danger";
    btnDel.textContent = "削除";
    btnDel.addEventListener("click", () => deleteCode(String(c.code || "")));
    tdActions.append(btnPending, btnUsed, btnDel);

    tr.append(tdSeq, tdCode, tdKind, tdExp, tdStatus, tdErr, tdActions);
    tbody.appendChild(tr);
  });
  const catBody = document.getElementById("errorCatalogRows");
  if (catBody) {
    catBody.innerHTML = "";
    Object.entries(ERROR_CATALOG).forEach(([k, v]) => {
      const tr = document.createElement("tr");
      const tdCode = document.createElement("td");
      tdCode.className = "mono";
      const strong = document.createElement("strong");
      strong.textContent = String(k);
      tdCode.appendChild(strong);
      const tdLabel = document.createElement("td");
      tdLabel.textContent = String(v.label || "-");
      const tdMeaning = document.createElement("td");
      tdMeaning.textContent = String(v.meaning || "-");
      const tdAction = document.createElement("td");
      tdAction.textContent = String(v.action || "-");
      tr.append(tdCode, tdLabel, tdMeaning, tdAction);
      catBody.appendChild(tr);
    });
  }
  document.getElementById("eventsBox").textContent = JSON.stringify(STATE.events || [], null, 2);
  updateCountdown();
}

function updateCountdown() {
  const el = document.getElementById("countdown");
  if (!STATE || !STATE.next_apply_at) { el.textContent = "-"; return; }
  const diff = Math.floor((new Date(STATE.next_apply_at).getTime() - Date.now()) / 1000);
  const prewarm = Number(STATE.prewarm_seconds || 120);
  if (diff <= 0) { el.textContent = "00:00:00 (期限到来)"; return; }
  const h = Math.floor(diff / 3600), m = Math.floor((diff % 3600) / 60), s = diff % 60;
  const tag = diff <= prewarm ? " [事前準備枠]" : "";
  el.textContent = `${String(h).padStart(2,'0')}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}${tag}`;
}

async function postJson(url, body) {
  const r = await fetch(url, { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {}) });
  const data = await r.json();
  if (!r.ok) alert(data.error || "エラーが発生しました");
  await fetchState();
}

function addCode() {
  const code = document.getElementById("newCode").value.trim().toUpperCase();
  if (!code) return;
  postJson("/api/codes/add", {
    code,
    kind: document.getElementById("newKind").value,
    expires_on: document.getElementById("newExp").value || null,
  });
  document.getElementById("newCode").value = "";
}

function setStatus(code, status) { postJson("/api/codes/status", { code, status }); }
function deleteCode(code) { if (confirm("このコードを削除しますか？")) postJson("/api/codes/delete", { code }); }
function clearInFlight() { if (confirm("in_flightロックを解除しますか？")) postJson("/api/in_flight/clear", {}); }
function saveConfig() {
  postJson("/api/config", {
    post_expiry_seconds: Number(document.getElementById("cfgOffset").value || 1),
    prewarm_seconds: Number(document.getElementById("cfgPrewarm").value || 120),
    next_apply_at: document.getElementById("cfgNextApply").value.trim() || null,
  });
}
function triggerJob(name) { postJson("/api/job", { name }); }

fetchState();
setInterval(updateCountdown, 1000);
setInterval(fetchState, 4000);
</script>
</body>
</html>
"""


def _scheduler_worker() -> None:
    adb = povo.C2Adb()
    povo.run_daemon(adb, STATE_PATH, LOCK_PATH)


def _run_background_job(name: str) -> None:
    try:
        adb = povo.C2Adb()
        with povo.file_lock(LOCK_PATH):
            adb.connect()
            if name == "sync-queue":
                res = povo.inspect_c2_gmail_and_sync_state(adb, STATE_PATH)
            elif name == "auto-login":
                was = adb.wake_and_unlock()
                try:
                    res = povo.ensure_povo_logged_in(adb)
                finally:
                    adb.restore_sleep(was)
            elif name == "dry-run":
                res = povo.apply_next_unused_code(adb, STATE_PATH, dry_run=True, force_now=True)
            elif name == "verify-dual-path":
                res = povo.verify_dual_login_paths(adb, STATE_PATH)
            elif name == "apply-now":
                res = povo.apply_next_unused_code(adb, STATE_PATH, dry_run=False, force_now=True)
            else:
                res = {"status": "unknown_job"}
        TASK_INFO["last_result"] = res
    except Exception as exc:
        TASK_INFO["last_result"] = {"status": "error", "error": f"{exc.__class__.__name__}:{exc}"}
    finally:
        TASK_INFO["running"] = False


class BoardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            raw = HTML_DOCUMENT.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/api/state":
            state = povo.load_state(STATE_PATH)
            self._send_json({"state": state, "job": TASK_INFO, "error_catalog": povo.ERROR_CODE_CATALOG})
            return
        self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

    def _verify_post_security(self) -> bool:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json({"error": "unsupported_media_type"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            if not host or urlparse(origin).netloc.lower() != host:
                self._send_json({"error": "cross_origin_forbidden"}, HTTPStatus.FORBIDDEN)
                return False
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            if not host or urlparse(referer).netloc.lower() != host:
                self._send_json({"error": "cross_origin_forbidden"}, HTTPStatus.FORBIDDEN)
                return False
        return True

    def do_POST(self) -> None:
        if not self._verify_post_security():
            return
        parsed = urlparse(self.path)
        try:
            body = self._read_json()
        except Exception:
            self._send_json({"error": "invalid_json"}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/job":
            name = str(body.get("name", ""))
            if name not in ("sync-queue", "auto-login", "dry-run", "verify-dual-path", "apply-now"):
                self._send_json({"error": "invalid_job"}, HTTPStatus.BAD_REQUEST)
                return
            with TASK_MUTEX:
                if TASK_INFO["running"]:
                    self._send_json({"error": "another_job_running"}, HTTPStatus.CONFLICT)
                    return
                TASK_INFO["running"] = True
                TASK_INFO["name"] = name
            threading.Thread(target=_run_background_job, args=(name,), daemon=True).start()
            self._send_json({"status": "started", "name": name})
            return

        with povo.file_lock(LOCK_PATH, wait_seconds=20.0):
            state = povo.load_state(STATE_PATH)
            if parsed.path == "/api/codes/add":
                code = str(body.get("code", "")).strip().upper()
                if not povo.PROMO_CODE_FORMAT_RE.fullmatch(code):
                    self._send_json({"error": "invalid_code_format"}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    expires_on = povo.validate_expires_on(body.get("expires_on"))
                except ValueError:
                    self._send_json({"error": "invalid_expires_on"}, HTTPStatus.BAD_REQUEST)
                    return
                if any(c.get("code") == code for c in state["codes"]):
                    self._send_json({"error": "duplicate_code"}, HTTPStatus.CONFLICT)
                    return
                state["codes"].append(
                    {
                        "code": code,
                        "kind": body.get("kind") or povo.infer_code_kind(code),
                        "expires_on": expires_on,
                        "sequence_in_email": len(state["codes"]) + 1,
                        "source_label": "dashboard_manual",
                        "status": "pending",
                        "last_error_code": None,
                        "last_error_message": None,
                        "discovered_at": datetime.now(povo.JST).isoformat(),
                    }
                )
                povo.append_event(state, "manual_add", {"masked_code": povo.mask_code(code)})
                povo.save_state(STATE_PATH, state)
                self._send_json({"status": "added"})
                return

            if parsed.path == "/api/codes/status":
                code = str(body.get("code", "")).strip().upper()
                new_st = str(body.get("status", ""))
                if new_st not in ("pending", "applied", "used_or_rejected", "expired"):
                    self._send_json({"error": "invalid_status"}, HTTPStatus.BAD_REQUEST)
                    return
                for c in state["codes"]:
                    if c.get("code") == code:
                        c["status"] = new_st
                        if new_st == "pending":
                            c["last_error_code"] = None
                            c["last_error_message"] = None
                povo.save_state(STATE_PATH, state)
                self._send_json({"status": "updated"})
                return

            if parsed.path == "/api/codes/delete":
                code = str(body.get("code", "")).strip().upper()
                state["codes"] = [c for c in state["codes"] if c.get("code") != code]
                povo.save_state(STATE_PATH, state)
                self._send_json({"status": "deleted"})
                return

            if parsed.path == "/api/in_flight/clear":
                state["in_flight"] = None
                povo.append_event(state, "in_flight_cleared", {})
                povo.save_state(STATE_PATH, state)
                self._send_json({"status": "cleared"})
                return

            if parsed.path == "/api/config":
                if "post_expiry_seconds" in body:
                    state["post_expiry_seconds"] = max(1, int(body["post_expiry_seconds"]))
                if "prewarm_seconds" in body:
                    state["prewarm_seconds"] = max(30, int(body["prewarm_seconds"]))
                if "next_apply_at" in body:
                    val = body["next_apply_at"]
                    if val:
                        datetime.fromisoformat(val)
                    state["next_apply_at"] = val
                povo.save_state(STATE_PATH, state)
                self._send_json({"status": "saved"})
                return

        self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)


def main() -> int:
    global STATE_PATH, LOCK_PATH
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--state-file", type=Path, default=povo.DEFAULT_STATE_FILE)
    ap.add_argument("--lock-file", type=Path, default=povo.DEFAULT_LOCK_FILE)
    ap.add_argument("--no-scheduler", action="store_true")
    args = ap.parse_args()
    STATE_PATH = args.state_file.expanduser()
    LOCK_PATH = args.lock_file.expanduser()

    if not args.no_scheduler:
        threading.Thread(target=_scheduler_worker, daemon=True).start()

    server = ThreadingHTTPServer((args.host, args.port), BoardHandler)
    print(f"povo2.0 Board listening on http://{args.host}:{args.port} (scheduler={'off' if args.no_scheduler else 'on'})", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
