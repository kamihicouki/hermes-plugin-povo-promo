# hermes-plugin-povo-promo

povo2.0 のプロモコード・プリペイドコードのキュー管理、Gmail からの有効期限・コード同期、および Android 実機上の公式アプリ UI を用いた **終了時刻 +1 秒自動適用** を行う Hermes Agent プラグインです。

> **English Summary:** A Hermes Agent plugin (with Dashboard UI and standalone cron/CLI runner) that manages a povo2.0 promo/prepaid code queue, syncs expiry notices and codes from the user's own Gmail, and automates official Android app UI input via ADB (`hermes-plugin-adb-tunnel` compatible) at `active_ends_at + 1s`.

---

## 主な機能

- **+1 秒精度の事前ウォームアップ & 適用 (`prewarm` + `stage_until_due`)**: 現行トッピングの終了数分前に端末を起こし、ログイン確認・コード事前入力・XML リードバック検証まで済ませたうえで終了時刻の 1 秒後に適用ボタンをタップします。
- **エラーコード自動分類**:
  - `6007`（使用済み/無効）→ 自動的に記録して次の未使用コードへスキップ
  - `ACTIVE_OVERLAP`（前トッピング有効中）→ コードを `pending` のまま保護してリトライ
  - `RATE_LIMITED` / 一時エラー → クールダウンを挟んで再試行
- **Gmail 同期**: Google Workspace API（`google_token.json` 等、ユーザー自身のローカル環境で認証）または端末上の Gmail アプリから、終了日時とコード一覧を自動同期します。
- **Hermes Dashboard 連携 (`/povo-promo`)**: キュー一覧（デフォルトマスク表示）、手動追加、ステータス変更、タイミング設定、イベント履歴の閲覧が可能です。

## ディレクトリ構成

```text
hermes-plugin-povo-promo/
├── plugin.yaml                      # Hermes プラグイン定義
├── __init__.py                      # Hermes ツール & /povo スラッシュコマンド登録
├── dashboard/
│   ├── manifest.json                # Hermes Dashboard タブ定義
│   ├── api.py                       # FastAPI バックエンドルート
│   └── index.js                     # Dashboard UI
├── scripts/
│   ├── povo_c2_auto.py              # ADB UI 自動化・状態管理・Gmail 同期本体
│   ├── povo_c2_promo_tick.py        # Hermes cron (--no-agent) 実行ランナー
│   └── povo_dashboard.py            # スタンドアロン管理 Web UI (任意)
├── tests/
│   └── test_povo_config_and_state.py
├── config.example.json              # キュー状態ファイルのサンプル構造
├── .env.example                     # 環境変数テンプレート
└── LICENSE
```

## セットアップ

1. **環境変数の設定**: `.env.example` を参考に環境変数を設定します（実コードや OAuth トークンをリポジトリに置かないでください）。

| 環境変数 | 説明 | 既定値 |
|---|---|---|
| `POVO_ACCOUNT_EMAIL` | povo2.0 アカウントのメールアドレス（新規ログイン時に必須） | `""` |
| `POVO_ADB_SERIAL` | 対象 Android 端末の ADB シリアル（未指定時はアプリ導入済み端末を自動選択） | `""` |
| `POVO_ADB_TARGET` | 明示的な ADB 接続先（例: `127.0.0.1:15401`） | `""` |
| `POVO_ADB_PORTS` | `worker-c2` モードで探索するローカルポート一覧 | `15401,15402,15403,15404,15405` |
| `POVO_PROMO_STATE_FILE` | 状態 JSON ファイルの保存先 | `~/.hermes/state/povo-promo/state.json` |
| `POVO_PROMO_LOCK_FILE` | 排他ロックファイルの保存先 | `~/.hermes/state/povo-promo/povo.lock` |
| `POVO_GOOGLE_TOKEN_FILE` | Google OAuth トークン JSON のパス（任意） | `~/.hermes/google_token.json` |

2. **Hermes プラグインとして配置**: リポジトリを `~/.hermes/plugins/povo-promo` へ配置し、Hermes 設定または環境変数で `account_email` 等を設定します。
3. **テスト実行**:

```bash
python3 -m unittest discover -s tests -v
```

## 位置づけ・免責事項（必ずお読みください）

- **公式 UI 自動化の位置づけ**: 本リポジトリは **povo2.0 の非公式 API のリバースエンジニアリング、通信傍受、プロトコル改ざんを一切行いません**。Android 実機上の公式 povo2.0 アプリに対する ADB UI 操作（アクセシビリティ/UIAutomator）と、ユーザー自身が認可した Gmail API からのメール読み取りを組み合わせた個人向け補助ツールです。
- **動作保証・規約遵守**: 公式アプリの UI 変更や仕様変更により予告なく動作しなくなる場合があります。利用規約および各種ポリシーの確認を含め、**すべて自己責任** にてご利用ください。

## ライセンス

MIT License ([LICENSE](LICENSE))
