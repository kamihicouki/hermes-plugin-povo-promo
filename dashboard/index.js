// Zero-build Hermes Dashboard plugin UI for povo2.0 Promo Automation.
(function () {
  const sdk = window.__HERMES_PLUGIN_SDK__;
  const registry = window.__HERMES_PLUGINS__;
  if (!sdk || !registry) {
    return;
  }

  const React = sdk.React;
  const h = React.createElement;
  const { useState, useEffect, useCallback } = sdk.hooks;
  const { Card, CardHeader, CardTitle, CardContent, Badge, Button, Input, Label } = sdk.components;
  const authedFetch = sdk.authedFetch || window.fetch.bind(window);
  const API_BASE = "/api/plugins/povo-promo";

  function maskCode(code) {
    const s = String(code || "").trim();
    if (s.length <= 7) return "***";
    if (s.length <= 10) return s.slice(0, 2) + "***" + s.slice(-2);
    return s.slice(0, 4) + "***" + s.slice(-3);
  }

  function fmtDate(iso) {
    if (!iso) return "-";
    try {
      return new Date(iso).toLocaleString("ja-JP", { timeZone: "Asia/Tokyo" });
    } catch (_) {
      return String(iso);
    }
  }

  function fmtCountdown(iso) {
    if (!iso) return "-";
    const diff = Math.floor((new Date(iso).getTime() - Date.now()) / 1000);
    if (isNaN(diff)) return "-";
    if (diff <= 0) return "適用可能";
    const d = Math.floor(diff / 86400);
    const hr = Math.floor((diff % 86400) / 3600);
    const m = Math.floor((diff % 3600) / 60);
    const s = diff % 60;
    return (d > 0 ? d + "日 " : "") + String(hr).padStart(2, "0") + ":" + String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
  }

  async function apiJson(path, opts) {
    const res = await authedFetch(API_BASE + path, Object.assign({
      headers: { "Content-Type": "application/json" },
    }, opts || {}));
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch (_) {
      data = { detail: text };
    }
    if (!res.ok) {
      throw new Error(data.detail || data.error || ("HTTP " + res.status));
    }
    return data;
  }

  function PovoPromoDashboard() {
    const [payload, setPayload] = useState(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState("");
    const [notice, setNotice] = useState("");
    const [reveal, setReveal] = useState(false);
    const [tick, setTick] = useState(0);

    // Add code form
    const [newCode, setNewCode] = useState("");
    const [newKind, setNewKind] = useState("7d");
    const [newExpires, setNewExpires] = useState("");

    // Config form
    const [postSec, setPostSec] = useState("1");
    const [prewarmSec, setPrewarmSec] = useState("210");
    const [nextApply, setNextApply] = useState("");
    const [cfgDirty, setCfgDirty] = useState(false);

    const refresh = useCallback(async () => {
      try {
        const data = await apiJson("/state");
        setPayload(data);
        setError("");
        if (data.state && !cfgDirty) {
          setPostSec(String(data.state.post_expiry_seconds ?? 1));
          setPrewarmSec(String(data.state.prewarm_seconds ?? 210));
          setNextApply(String(data.state.next_apply_at || ""));
        }
      } catch (e) {
        setError(String(e.message || e));
      } finally {
        setLoading(false);
      }
    }, [cfgDirty]);

    useEffect(() => {
      refresh();
      const poll = setInterval(refresh, 8000);
      const clock = setInterval(() => setTick((t) => t + 1), 1000);
      return () => {
        clearInterval(poll);
        clearInterval(clock);
      };
    }, [refresh]);

    async function runJob(name) {
      try {
        setNotice("ジョブ開始: " + name);
        await apiJson("/job", { method: "POST", body: JSON.stringify({ name }) });
        setTimeout(refresh, 1200);
      } catch (e) {
        setError(String(e.message || e));
      }
    }

    async function handleAddCode() {
      if (!newCode.trim()) return;
      try {
        await apiJson("/codes/add", {
          method: "POST",
          body: JSON.stringify({
            code: newCode.trim(),
            kind: newKind,
            expires_on: newExpires.trim() || null,
          }),
        });
        setNewCode("");
        setNotice("コードを追加しました");
        refresh();
      } catch (e) {
        setError(String(e.message || e));
      }
    }

    async function handleSetStatus(code, status) {
      try {
        await apiJson("/codes/status", { method: "POST", body: JSON.stringify({ code, status }) });
        refresh();
      } catch (e) {
        setError(String(e.message || e));
      }
    }

    async function handleDelete(code) {
      if (!window.confirm(maskCode(code) + " を削除しますか？")) return;
      try {
        await apiJson("/codes/delete", { method: "POST", body: JSON.stringify({ code }) });
        refresh();
      } catch (e) {
        setError(String(e.message || e));
      }
    }

    async function handleSaveConfig() {
      try {
        await apiJson("/config", {
          method: "POST",
          body: JSON.stringify({
            post_expiry_seconds: Number(postSec || 1),
            prewarm_seconds: Number(prewarmSec || 210),
            next_apply_at: nextApply.trim(),
          }),
        });
        setCfgDirty(false);
        setNotice("設定を保存しました");
        refresh();
      } catch (e) {
        setError(String(e.message || e));
      }
    }

    async function handleClearInFlight() {
      try {
        await apiJson("/clear-in-flight", { method: "POST", body: "{}" });
        setNotice("in_flight を解除しました");
        refresh();
      } catch (e) {
        setError(String(e.message || e));
      }
    }

    if (loading && !payload) {
      return h("div", { className: "p-6 text-sm opacity-70" }, "povo2.0 Promo 状態を読み込み中...");
    }

    const state = (payload && payload.state) || {};
    const job = (payload && payload.job) || {};
    const catalog = (payload && payload.error_catalog) || {};
    const codes = state.codes || [];
    const counts = { pending: 0, applied: 0, used_or_rejected: 0, expired: 0 };
    codes.forEach((c) => {
      if (counts[c.status] !== undefined) counts[c.status] += 1;
    });

    return h("div", { className: "p-6 space-y-6 max-w-6xl mx-auto" },
      // Header
      h("div", { className: "flex flex-wrap items-center justify-between gap-3" },
        h("div", null,
          h("h1", { className: "text-xl font-bold" }, "povo2.0 プロモコード自動適用管理"),
          h("div", { className: "text-xs opacity-70 mt-1" },
            "Account: " + (state.account_email || "-") +
            " | Device: " + (state.device_serial || "-") +
            " | ADB Tunnel: " + (payload && payload.c2_adb_target ? payload.c2_adb_target : "offline") +
            " | GWS Gmail: " + (payload && payload.gws_configured ? "configured" : "not configured")
          )
        ),
        h("div", { className: "flex flex-wrap gap-2" },
          h(Button, { size: "sm", variant: "secondary", disabled: Boolean(job.running), onClick: () => runJob("sync-queue") }, "Gmail同期"),
          h(Button, { size: "sm", variant: "secondary", disabled: Boolean(job.running), onClick: () => runJob("auto-login") }, "ログイン確認"),
          h(Button, { size: "sm", variant: "secondary", disabled: Boolean(job.running), onClick: () => runJob("dry-run") }, "Dry-Run"),
          h(Button, { size: "sm", disabled: Boolean(job.running), onClick: () => runJob("apply-now") }, "今すぐ1件試行"),
          state.in_flight ? h(Button, { size: "sm", variant: "destructive", onClick: handleClearInFlight }, "in_flight解除") : null
        )
      ),

      error ? h("div", { className: "p-3 rounded border border-red-500/40 bg-red-500/10 text-xs text-red-300" }, error) : null,
      notice ? h("div", { className: "p-3 rounded border border-emerald-500/40 bg-emerald-500/10 text-xs text-emerald-300" }, notice) : null,
      job.running ? h("div", { className: "p-3 rounded border border-blue-500/40 bg-blue-500/10 text-xs" }, "実行中ジョブ: " + job.name + " (" + fmtDate(job.started_at) + ")") : null,

      // Summary cards
      h("div", { className: "grid grid-cols-1 md:grid-cols-4 gap-4" },
        h(Card, null,
          h(CardHeader, { className: "pb-2" }, h(CardTitle, { className: "text-xs opacity-70" }, "次回 +1s 適用まで")),
          h(CardContent, null,
            h("div", { className: "text-xl font-mono font-bold", "data-tick": tick }, fmtCountdown(state.next_apply_at)),
            h("div", { className: "text-xs opacity-70 mt-1" }, fmtDate(state.next_apply_at))
          )
        ),
        h(Card, null,
          h(CardHeader, { className: "pb-2" }, h(CardTitle, { className: "text-xs opacity-70" }, "適用中トッピング終了")),
          h(CardContent, null,
            h("div", { className: "text-sm font-mono font-semibold" }, fmtDate(state.active_data_ends_at)),
            h("div", { className: "text-xs opacity-70 mt-1" }, "事前準備: " + (state.prewarm_seconds || 210) + "秒前")
          )
        ),
        h(Card, null,
          h(CardHeader, { className: "pb-2" }, h(CardTitle, { className: "text-xs opacity-70" }, "未使用キュー残数")),
          h(CardContent, null,
            h("div", { className: "text-2xl font-bold" }, counts.pending + " 件"),
            h("div", { className: "text-xs opacity-70 mt-1" }, "適用済 " + counts.applied + " / 使用済 " + counts.used_or_rejected + " / 期限切 " + counts.expired)
          )
        ),
        h(Card, null,
          h(CardHeader, { className: "pb-2" }, h(CardTitle, { className: "text-xs opacity-70" }, "最終適用・接続状態")),
          h(CardContent, null,
            h("div", { className: "text-sm font-mono" }, fmtDate(state.last_applied_at)),
            h("div", { className: "flex gap-2 mt-2" },
              h(Badge, { variant: payload && payload.c2_adb_target ? "default" : "destructive" }, payload && payload.c2_adb_target ? "C2 Online" : "C2 Offline"),
              h(Badge, { variant: state.in_flight ? "destructive" : "secondary" }, state.in_flight ? "in_flight" : "Idle")
            )
          )
        )
      ),

      // Code Queue Table
      h(Card, null,
        h(CardHeader, { className: "flex flex-row items-center justify-between" },
          h(CardTitle, { className: "text-base" }, "プロモコードキュー (" + codes.length + "件)"),
          h("label", { className: "text-xs flex items-center gap-2 cursor-pointer" },
            h("input", { type: "checkbox", checked: reveal, onChange: (e) => setReveal(e.target.checked) }),
            "コード全文を表示"
          )
        ),
        h(CardContent, { className: "space-y-4" },
          h("div", { className: "overflow-x-auto" },
            h("table", { className: "w-full text-xs text-left border-collapse" },
              h("thead", null,
                h("tr", { className: "border-b border-white/10 opacity-70" },
                  h("th", { className: "py-2 pr-3" }, "#"),
                  h("th", { className: "py-2 pr-3" }, "コード"),
                  h("th", { className: "py-2 pr-3" }, "種別"),
                  h("th", { className: "py-2 pr-3" }, "入力期限"),
                  h("th", { className: "py-2 pr-3" }, "状態"),
                  h("th", { className: "py-2 pr-3" }, "エラーコード / 意味 / 適用日時"),
                  h("th", { className: "py-2" }, "操作")
                )
              ),
              h("tbody", null,
                codes.map((c, idx) => {
                  const meta = c.last_error_code ? catalog[String(c.last_error_code).toUpperCase()] : null;
                  const errDetail = c.last_error_code
                    ? c.last_error_code + (meta ? " (" + meta.label + ")" : "") + (c.last_error_message ? " — " + c.last_error_message : "")
                    : (c.applied_at ? "適用: " + fmtDate(c.applied_at) : "-");
                  return h("tr", { key: c.code || idx, className: "border-b border-white/5" },
                    h("td", { className: "py-2 pr-3 font-mono" }, c.sequence_in_email ?? (idx + 1)),
                    h("td", { className: "py-2 pr-3 font-mono" }, reveal ? c.code : maskCode(c.code)),
                    h("td", { className: "py-2 pr-3 font-mono" }, c.kind || "-"),
                    h("td", { className: "py-2 pr-3 font-mono" }, c.expires_on || "-"),
                    h("td", { className: "py-2 pr-3" }, h(Badge, { variant: c.status === "applied" ? "default" : (c.status === "pending" ? "secondary" : "outline") }, c.status)),
                    h("td", { className: "py-2 pr-3 max-w-xs truncate", title: errDetail }, errDetail),
                    h("td", { className: "py-2 flex gap-1" },
                      h(Button, { size: "sm", variant: "ghost", onClick: () => handleSetStatus(c.code, "pending") }, "未使用"),
                      h(Button, { size: "sm", variant: "ghost", onClick: () => handleSetStatus(c.code, "used_or_rejected") }, "使用済"),
                      h(Button, { size: "sm", variant: "ghost", onClick: () => handleDelete(c.code) }, "削除")
                    )
                  );
                })
              )
            )
          ),
          // Add code inline form
          h("div", { className: "flex flex-wrap items-end gap-2 pt-2 border-t border-white/10" },
            h("div", null,
              h(Label, { className: "text-xs" }, "コード追加"),
              h(Input, { className: "h-8 text-xs font-mono w-48", placeholder: "EXAMPLECODE...", value: newCode, onChange: (e) => setNewCode(e.target.value) })
            ),
            h("div", null,
              h(Label, { className: "text-xs" }, "種別"),
              h(Input, { className: "h-8 text-xs font-mono w-20", value: newKind, onChange: (e) => setNewKind(e.target.value) })
            ),
            h("div", null,
              h(Label, { className: "text-xs" }, "入力期限 (YYYY-MM-DD)"),
              h(Input, { className: "h-8 text-xs font-mono w-36", placeholder: "2027-03-15", value: newExpires, onChange: (e) => setNewExpires(e.target.value) })
            ),
            h(Button, { size: "sm", onClick: handleAddCode }, "追加")
          )
        )
      ),

      // Config + Error Catalog Grid
      h("div", { className: "grid grid-cols-1 md:grid-cols-2 gap-4" },
        h(Card, null,
          h(CardHeader, null, h(CardTitle, { className: "text-base" }, "事前準備・+1s タイミング設定")),
          h(CardContent, { className: "space-y-3" },
            h("div", { className: "grid grid-cols-2 gap-3" },
              h("div", null,
                h(Label, { className: "text-xs" }, "終了後オフセット (秒)"),
                h(Input, { className: "h-8 text-xs font-mono", value: postSec, onChange: (e) => { setPostSec(e.target.value); setCfgDirty(true); } })
              ),
              h("div", null,
                h(Label, { className: "text-xs" }, "事前準備開始 (秒前)"),
                h(Input, { className: "h-8 text-xs font-mono", value: prewarmSec, onChange: (e) => { setPrewarmSec(e.target.value); setCfgDirty(true); } })
              )
            ),
            h("div", null,
              h(Label, { className: "text-xs" }, "次回適用予定 (ISO-8601)"),
              h(Input, { className: "h-8 text-xs font-mono", value: nextApply, onChange: (e) => { setNextApply(e.target.value); setCfgDirty(true); } })
            ),
            h(Button, { size: "sm", onClick: handleSaveConfig }, "設定を保存")
          )
        ),
        h(Card, null,
          h(CardHeader, null, h(CardTitle, { className: "text-base" }, "エラーコード意味・自動対処ルール")),
          h(CardContent, { className: "space-y-2 max-h-64 overflow-y-auto text-xs" },
            Object.entries(catalog).map(([k, v]) =>
              h("div", { key: k, className: "p-2 rounded border border-white/10" },
                h("div", { className: "font-mono font-bold" }, k + " — " + (v.label || "")),
                h("div", { className: "opacity-80 mt-0.5" }, v.meaning || ""),
                h("div", { className: "opacity-60 mt-0.5" }, "対処: " + (v.action || ""))
              )
            )
          )
        )
      ),

      // Recent Events
      h(Card, null,
        h(CardHeader, null, h(CardTitle, { className: "text-base" }, "最近のイベント履歴")),
        h(CardContent, null,
          h("pre", { className: "text-xs font-mono max-h-56 overflow-y-auto p-3 rounded bg-black/30" },
            JSON.stringify((state.events || []).slice(0, 15), null, 2)
          )
        )
      )
    );
  }

  registry.register("povo-promo", PovoPromoDashboard);
})();
