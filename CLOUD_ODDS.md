# 発走10分前オッズの自動取得

Cloud Scheduler が開催日の朝に Cloud Run Job を起動します。ジョブはJRA開催日程から候補を確認し、netkeibaの出走表からダートの発走時刻を取得します。各レースの予定時刻の10分前に、そのレースの単勝・3連複を各1回取得します。直前の出走表照合で発走時刻が後ろに変わっていれば、更新後の時刻で取り直します。両方のオッズを目標時刻から1分以内に受信した場合に記録し、各オッズの取得時刻も保持します。

## 保存と画面

- 取得直後はCloud Storageの開催日別JSONに一時保存します。Streamlitを開くと1回の読込で、その日の自動取得値を参照します。該当レースの発走時刻が一致したときに、手動オッズ更新ボタンを自動取得済みの表示に置き換えます。取得漏れや接続エラー時には手動ボタンを使えます。
- 収集終了後は、その日分を既存の `JRA_dirt_drive.db` の `app_records` に、種別 `integrated_t10_odds`、レースID単位で一括登録します。確定予想・確定結果・指数の表はこのジョブの更新対象外です。
- StreamlitとCloud Runの両方で、同じ `ODDS_STAGING_BUCKET` を設定してから起動します。両方のDrive書き込みが同じCloud Storageロックを使います。設定していない別のツールで競走DBの新版を同時にアップロードしないでください。
- Cloud Runの強制終了でロックが残った場合は、実行一覧で対象ジョブとアプリ側の書込が終了したことを確認してから、該当する `locks/` オブジェクトを復旧のために削除します。一時保存済みオッズをDriveへ再登録するには、ジョブを `--archive-date YYYY-MM-DD` の引数で実行します。再実行は登録済みレースを飛ばします。

## 配置

既存のDrive編集権限を持つサービスアカウントのJSONをSecret Managerに保存します。Cloud Runの実行アカウントにそのシークレットを読む権限を付与し、JSONのサービスアカウントに専用の非公開Cloud Storageバケットのオブジェクト読み書き権限を付与します。Drive・Cloud Run・Cloud Scheduler・Cloud Storage・Artifact Registry・Secret Managerの各APIを使用します。

配布物を展開したフォルダでイメージを作成します。以下はCloud CLIをセットアップ済みのPowerShellで実行する例です。変数には実際のプロジェクト、Artifact Registry、バケット、実行アカウント名を設定します。

```powershell
docker build --file Dockerfile.odds --tag $oddsImage .
docker push $oddsImage
gcloud run jobs deploy jra-t10-odds --project $oddsProject --region $oddsRegion --image $oddsImage --service-account $oddsRuntimeServiceAccount --set-env-vars "ODDS_STAGING_BUCKET=$oddsBucket" --set-secrets "GOOGLE_SERVICE_ACCOUNT_JSON=$($oddsSecret):latest" --tasks 1 --parallelism 1 --cpu 2 --memory 8Gi --max-retries 0 --task-timeout 12h
gcloud run jobs add-iam-policy-binding jra-t10-odds --project $oddsProject --region $oddsRegion --member "serviceAccount:$oddsInvokerServiceAccount" --role roles/run.invoker
$oddsRunUrl = "https://run.googleapis.com/v2/projects/$oddsProject/locations/$oddsRegion/jobs/jra-t10-odds:run"
gcloud scheduler jobs create http jra-t10-odds-weekend --project $oddsProject --location $oddsRegion --schedule "20 8 * * SAT,SUN" --time-zone Asia/Tokyo --uri $oddsRunUrl --http-method POST --oauth-service-account-email $oddsInvokerServiceAccount --max-retry-attempts 0
```

土・日8:20開始の例です。祝日開催・代替開催はJRAの開催日に合わせて起動します。Cloud Runはレース間の待機時間もジョブ実行時間に含まれます。Drive DBの作業用コピーはCloud Runのメモリを使うため、DB本体・更新用コピー・処理用メモリを確保してください。最初に実際のNetkeiba応答・取得時刻・Drive保存までを確認してから定時トリガーを有効にします。

Streamlit CloudのSecretsには既存の `GOOGLE_SERVICE_ACCOUNT_JSON` に加え、Cloud Runと同じバケットの名前だけを次のように登録します。

```toml
ODDS_STAGING_BUCKET = "専用バケット名"
```
