# JRAダートAI

開催日を選び、出走表を取得します。馬の過去走・コース条件・実斤量差・騎手の上振れ下振れ実績を一つの学習モデルに入力し、指数上位4頭の3連複BOXを各100円で表示します。新馬・未勝利も研究用に表示します。点数は順位用です。

## 配置と起動

配布ZIPの階層を保って配置します。Streamlit Cloud の起動ファイルは `app.py` です。

| ファイル | 役割 |
| --- | --- |
| `app.py` | スマートフォン向けの予想・結果・長期成績 |
| `integrated_index.py` | 統合指数を計算。Driveで追加された確定履歴を反映 |
| `live_history.py` | 2026-11-30以降の全馬確定結果を、学習済み係数を変えずに馬・騎手の指数履歴に反映 |
| `race_services.py` | 出走表・実斤量・馬場・オッズ・結果を取得 |
| `drive_db_store.py` | Drive SQLiteの読み書きと照合 |
| `models/integrated_2026.sqlite` | 2026年用の学習済み係数と2026-11-30までの指数計算用履歴 |
| `research/time_index/rebuild_speed_index.py` | 特徴量の共通実装とモデル出力 |
| `requirements.txt` | 実行依存関係 |

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py
```

## Driveへの接続

Streamlit Cloud の App settings → Secrets に、サービスアカウント鍵のJSON全体を `GOOGLE_SERVICE_ACCOUNT_JSON` として登録します。鍵を発行したプロジェクトで Google Drive API を有効にし、既存の同じサービスアカウントへ、競走DBを編集者、騎手DBを閲覧者以上で共有します。ローカルの設定先は `.streamlit/secrets.toml` です。

- 競走DB `JRA_dirt_drive.db` に開催データ・発走前の確定予想・結果を保存します。同じDriveファイルIDへ更新を反映します。
- 騎手DB `JRA_JOCKEY_NEW.db` は騎手IDと氏名の照合に読みます。指数に使う騎手履歴はモデル生成時のデータです。
- 一時ディスクは競走DB約2個分と騎手DB分の空きを確保します。一時コピーの更新を完了し、Driveから返った照合値を確認します。複数のCloudインスタンスからの同時書き込みは避けてください。

## 運用

各レースの「このレースの単勝・3連複オッズを更新」は、そのレースだけに単勝・3連複を各1回問い合わせます。単勝人気順と買い目ごとの3連複オッズが更新され、取得時刻を表示します。更新値は開いているセッションに保持し、発走前の買い目を確定するときに記録します。確定済みの買い目の横には最新の参考オッズを表示できます。

取得中にDrive保存が失敗した場合は、画面を閉じる前に「出走表・過去成績を取得」を押すと、取得済みの開催データを再保存します。「発走前の買い目を確定保存」で買い目と金額が固定され、結果取得後に的中率・回収率・損益へ反映されます。出走表と同時に取得した発走前の3連複オッズで、指数1〜3位の組が3連複1番人気かつ4.0倍未満なら、その組を1点400円にします。通常は指数上位4頭のBOXを4点各100円で購入する想定です。取得時点のオッズと時刻を確定予想に保存します。

モデルには発走日より前の履歴だけを使用します。再生成時は、Driveから取得した最新版の騎手DBを指定します。公式騎乗記録とPDF抽出のレースID・馬番・日付・着順・状態が一致した行を騎手IDに結び付け、学習データに反映します。

```powershell
.\.venv\Scripts\python.exe research\time_index\rebuild_speed_index.py --years 2020 2021 2022 2023 2024 2025 2026 --jockey-db tmp/JRA_JOCKEY_NEW.official_verified.db --export-live models/integrated_2026.sqlite --progress
```

研究側はローカルの公式PDFと照合済みSQLiteを入力にします。Streamlitで運用する際のDBはDriveです。


## Driveの最新履歴・Cloud Runの自動収集 (2026-12修正)

`models/integrated_2026.sqlite` は11/30までの元モデルと、再学習不要な固定基準履歴です。**以降の競走結果は、Drive競走DBの `app_records / integrated_runner_results` の検証済みレースを、レース発走日の前日まで重ねて採点します。** 固定モデルを更新するためのローカルPCは必要ありません。Drive参照に失敗すると採点を保留します。

既存Cloud Runジョブ（土日08:20 JST開始、各レースT-10、17:40以降の結果収集）は維持し、17:40以降に全出走馬・騎手の詳細確定履歴の追記を追加しました。過去に既に保存された結果・予想は上書きしません。

12/5・12/6の未反映分は、修正版をCloud Run環境に配備後、1回 `--backfill-results 2026-12-05 2026-12-06` を実行します。`--audit-history 2026-12-05 2026-12-06` で保存件数を監査できます。**修正版ZIPを配布するだけではDrive DBは更新されません**。詳細は `DRIVE_UPDATE_GUIDE.md` に記載しています。
