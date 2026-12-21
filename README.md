# suumo-weekly-tracker

SUUMOの検索結果を日次で取得し、中古マンションの掲載履歴と坪単価ランキングをGoogleスプレッドシートに記録するツールです。物件名・専有面積・間取り・築年月が一致する掲載をまとめ、最安値の掲載を採用します。取得日より前の直近の履歴と販売価格を比較し、新着・値下げ・値上げ・据置を表示します。

## セットアップ手順

### 1. 依存パッケージのインストール

`uv` を使います。プロジェクトの既定のPythonバージョンは3.12です。

```bash
cd suumo-weekly-tracker
uv sync
```

### 2. Googleスプレッドシートとサービスアカウントの準備

1. Google Cloud Console でプロジェクトを作成し、**Google Sheets API** を有効化します。
2. サービスアカウントを作成して JSON キーをダウンロードし、プロジェクトルートに `service_account.json` として配置します（`.gitignore` に登録済みです）。
3. データを出力したい Google スプレッドシートを新規作成し、サービスアカウントのメールアドレス（`xxx@xxx.iam.gserviceaccount.com`）に「編集者」権限で共有します。

### 3. 環境変数の設定

初回は `.env.example` をコピーして `.env` を作成します。

```bash
cp .env.example .env
```

| 環境変数 | 設定内容 |
| --- | --- |
| `SUUMO_SEARCH_URL` | 取得するPC版SUUMOの検索結果一覧URL。テンプレートの例は東京都渋谷区の中古マンション（80㎡以上・徒歩10分以内・築15年以内）です。 |
| `SPREADSHEET_ID` | 出力先スプレッドシートのURLで、`/d/` と `/edit` の間にあるID。 |
| `GOOGLE_CREDENTIALS_PATH` | サービスアカウントのJSONキーへのパス。既定値は `service_account.json`。 |
| `SUUMO_DATA_DIR` | 取得データと保留中の更新の保存先。既定値は `.suumo-data`。相対パスは実行時の作業ディレクトリを基準にします。 |
| `SLACK_WEBHOOK_URL` | Slack Incoming WebhookのURL。通知を使わない場合は `.env` の見本のURLを削除するか、値を空にします。 |

## 手動実行と出力

プロジェクトルートから実行します。取得日には日本時間の日付を使います。

```bash
uv run suumo-tracker
```

初回の同期時に、スプレッドシートに次のタブが作成されます。

| タブ | 内容 |
| --- | --- |
| `Raw_History` | 名寄せ後の物件を取得日ごとに追記します。販売価格、坪単価、平米単価、掲載枠数などを記録します。 |
| `Summary_Ranking` | 最新取得日の物件を坪単価の昇順に表示します。同じ坪単価の物件は徒歩分数の昇順です。各物件のステータスと前回からの価格差も表示します。 |

タブの1行目には既定のヘッダーを使います。メモや数式は別タブかO列以降に配置してください。自動更新はA〜N列の履歴追記先とランキングの管理行に限られます。

Slackを設定すると、履歴を新たに追記した際に新着・値下げ・値上げ各最大5件と坪単価の上位5件を通知します。レポートの検索条件表記はテンプレートの条件（80㎡以上・徒歩10分以内・築15年以内）に固定されています。

## 履歴の保存と再送

検索結果の全ページを取得できたことを確認し、有効な物件が1件以上ある場合に、Google Sheetsに接続する前に `.suumo-data/<スプレッドシートID>/snapshots/YYYY-MM-DD.json` に保存します。同じ日に再実行すると保存済みのデータを使います。手動実行と定期実行では同じ `SUUMO_DATA_DIR` を使ってください。

保存済みデータを同期するには、取得日を指定します。

```bash
uv run suumo-tracker --date 2026-01-15
```

`--date` は指定日のローカルファイルを読み込みます。履歴に登録済みの日付はスキップします。登録済みの最新日より古い日付を同期すると、その日の履歴だけが追記されます。

Google Sheetsとの通信が一時的に失敗した場合は自動で再試行します。書き込み結果を確認できなかった場合は、次の同期時に `.suumo-data/<スプレッドシートID>/pending.json` の対象範囲をシートと照合し、必要に応じて再送します。範囲内に別の編集が見つかった場合は停止するため、保留ファイルを残したままシートとの差分を確認してください。

登録済みデータの訂正が必要な場合は、シートのコピーを取ってから対象日の履歴を訂正してください。対象日が最新の場合はランキングも訂正します。

## 日次自動実行の設定（macOS `launchd`）

テンプレートでは毎日7:43（Macのローカル時刻）に実行します。Macへのログインが必要です。実行時刻にスリープしていた場合は、復帰後に実行されます。

```bash
mkdir -p ~/Library/LaunchAgents
cp templates/com.user.suumo-tracker.plist.example ~/Library/LaunchAgents/com.user.suumo-tracker.plist
# コピーしたファイル内のプレースホルダーを実際の絶対パスに変更します。
# uv のパスは command -v uv、プロジェクトルートは pwd で確認できます。
plutil -lint ~/Library/LaunchAgents/com.user.suumo-tracker.plist
launchctl load ~/Library/LaunchAgents/com.user.suumo-tracker.plist
```

テンプレートでは、実行結果をプロジェクトルートの `stdout.log`、エラーを `stderr.log` に出力します。

## ディレクトリ構成

| パス | 役割 |
| --- | --- |
| `src/suumo_weekly_tracker/main.py` | SUUMOからの取得、コマンドの実行、Slack通知 |
| `src/suumo_weekly_tracker/ranking.py` | 住戸の名寄せ、前回価格との比較、ランキング |
| `src/suumo_weekly_tracker/sheets.py` | Google Sheetsへの同期と再試行 |
| `src/suumo_weekly_tracker/state.py` | ローカル保存と同時実行の防止 |
| `tests/test_data_safety.py` | 取得の完全性、ローカル保存、シート更新のテスト |
| `tests/test_slack_notification.py` | Slack日次レポート通知のテスト |
| `templates/com.user.suumo-tracker.plist.example` | macOSの日次実行用テンプレート |

## テスト

既存テストは外部サービスへの接続なしで実行できます。

```bash
uv run python -m unittest discover -s tests -v
```
