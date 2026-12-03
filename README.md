# suumo-weekly-tracker

指定した検索条件に合う物件をSUUMOから毎日クロールし、同一住戸の名寄せ・坪単価/平米単価の算出・前回差分検知を行ったうえで、Googleスプレッドシートの更新とSlackへのサマリー通知を自動実行するツールです。

## ディレクトリ構成

```text
suumo-weekly-tracker/
├── pyproject.toml                              # uv プロジェクト・依存関係定義
├── .python-version                             # Pythonバージョン指定 (3.12)
├── .env.example                                # 環境変数テンプレート
├── .gitignore                                  # Git除外設定 (.env, service_account.json 等)
├── src/
│   └── suumo_weekly_tracker/
│       ├── __init__.py
│       └── main.py                             # クローリング・集計・シート更新・Slack通知本体
└── templates/
    └── com.user.suumo-tracker.plist.example    # macOS launchd 日次実行用テンプレート
```

## セットアップ手順

### 1. 依存パッケージのインストール (`uv`)

```bash
cd suumo-weekly-tracker
uv sync
```

### 2. Googleスプレッドシート & サービスアカウントの準備

1. Google Cloud Console でプロジェクトを作成し、**Google Sheets API** を有効化します。
2. サービスアカウントを作成して JSON キーをダウンロードし、プロジェクトルートに `service_account.json` として配置します（`.gitignore` に登録済みです）。
3. データを出力したい Google スプレッドシートを新規作成し、サービスアカウントのメールアドレス（`xxx@xxx.iam.gserviceaccount.com`）に「編集者」権限で共有します。

### 3. 環境変数の設定

`.env.example` をコピーして `.env` を作成し、各種設定値を記入します。

```bash
cp .env.example .env
```

- `SUUMO_SEARCH_URL`: 検索条件を適用したPC版SUUMO一覧ページのURL
- `SPREADSHEET_ID`: スプレッドシートURLの `/d/` と `/edit` の間のID
- `GOOGLE_CREDENTIALS_PATH`: `service_account.json` のパス
- `SLACK_WEBHOOK_URL`: Slack Incoming Webhook のURL

### 4. 手動実行テスト

```bash
uv run suumo-tracker
```

実行後、スプレッドシートに `Summary_Ranking` と `Raw_History` の2つのタブが生成され、Slackにレポートが通知されることを確認してください。

## 履歴の保存と再送

- 完了したクロールの取得データは、Googleに接続する前に `.suumo-data/<スプレッドシートID>/snapshots/YYYY-MM-DD.json` に保存されます。任意の保存先を使う場合は `SUUMO_DATA_DIR` を設定し、手動実行と定期実行で同じパスを指定してください。
- `Raw_History` は取得日ごとに追記します。保存済みの日付はスキップします。`Summary_Ranking` は最新取得日の管理データ行（A〜N列）を更新します。
- 書き込みの成否を確認できなかった場合、`pending.json` から同じ範囲を照合してから再送します。範囲内に別の編集が見つかった場合は停止します。保留ファイルとシートを照合するまで、保留ファイルは削除せずに保管してください。

保存済みの未反映データを再送する場合は、取得日を指定します。

```bash
uv run suumo-tracker --date 2026-12-04
```

登録済みの最新日より古い日付を再送すると、その日の履歴だけを追記します。同日分の訂正が必要な場合は、シートのコピーを取ってから対象日の履歴を訂正してください。当該日が最新の場合はランキングも訂正します。

## 日次自動実行の設定（macOS `launchd`）

自宅ネットワークから毎日 8:00（Macのローカル時刻）に自動実行する場合、`templates/com.user.suumo-tracker.plist.example` のパスを環境に合わせて書き換え、`~/Library/LaunchAgents/` に配置してロードします。Macへのログインが必要です。実行時刻にスリープしていた場合は、復帰後に実行されます。

```bash
cp templates/com.user.suumo-tracker.plist.example ~/Library/LaunchAgents/com.user.suumo-tracker.plist
# ※ エディタで /REPLACE/WITH/PATH/TO/... を実際のパス（`which uv` や `pwd` の結果）に置換してください
launchctl load ~/Library/LaunchAgents/com.user.suumo-tracker.plist
```
