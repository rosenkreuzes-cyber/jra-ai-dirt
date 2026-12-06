# JRA 黄金パターン AI ダッシュボード

## フォルダ構成

| パス | 内容 |
| --- | --- |
| `app.py` | Streamlitアプリ、予想ロジック、圧縮された年次補正データ |
| `requirements.txt` | Pythonの依存ライブラリ |
| `.venv/` | プロジェクト専用の仮想環境 |
| `data（過去走データ）/` | 引き継ぎ時点では空 |
| `models（能力評価モデル）/` | 引き継ぎ時点では空 |
| `AGENTS.md` | 既存機能の維持と変更時の確認ルール |

バックアップの `app.py` と `requirements.txt` は `C:\Development` 直下にあります。

## 実行環境

Windows PowerShellと Python 3.14 を使用します。依存ライブラリは Streamlit、pandas、NumPy、openpyxl、requests、Beautiful Soup 4 です。バージョンの範囲は `requirements.txt` を参照してください。Driveやnetkeibaから取得する機能には外部通信が必要です。土日分のExcelは画面から手動で読み込めます。

## セットアップと起動

プロジェクトフォルダで実行します。仮想環境が作成済みなら、作成コマンドは省略できます。`python` が WindowsApps のエイリアスを指す場合は、インストール済みの Python 3.14 の実行ファイルをフルパスで指定してください。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1
```

ブラウザーで [ローカルダッシュボード](http://127.0.0.1:8501) を開きます。停止は起動した端末で Ctrl+C を押します。

GitHub連携を利用する場合は、Streamlit Secretsに `GITHUB_TOKEN` と `GITHUB_REPO`（`owner/repo`）を設定します。ローカルの設定先はプロジェクト直下の `.streamlit/secrets.toml` です。保存・訂正の動作確認には本番と別の保存先を使用してください。

## Streamlit Cloud と Drive DB

予想・結果・出走表取得スナップショットの保存先には、Drive上の `JRA_dirt_drive.db` を使用します。Streamlit Cloud の App settings → Secrets に、Google Cloudで作成したサービスアカウントJSONを `GOOGLE_SERVICE_ACCOUNT_JSON` として登録してください。JSON文字列全体を値にします。認証情報をGitへ登録したり、チャットへ貼り付けたりしないでください。

対象DBファイルをサービスアカウントのメールアドレスへ編集者として共有してください。Cloud app はSQLiteを一時ファイルへダウンロードし、保存を1回のDB更新にまとめた後、Driveの同じファイルIDへ差し替えます。DBの版またはMD5が読み込み中に変わった場合は上書きを中止します。DB本体と更新用コピーの一時ディスク容量が必要です。
