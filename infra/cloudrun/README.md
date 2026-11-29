# Cloud Run 用の隔離された入口

この設定は Cloud Run の `PORT` で HTTP を受け、同一インスタンスの Web sidecar
`127.0.0.1:3000` のみに中継します。TLS は Cloud Run で終端します。Web は別工程で
API を内部中継する必要があり、この設定は API を直接公開しません。VM 用の
`infra/proxy/Caddyfile` と Compose は変更しません。

受信した `X-Forwarded-For`、`X-Real-IP`、`Forwarded` は Web に転送しません。
Cloud Run の中継元を利用者の IP と見なしたり、別の IP を作ったりしません。
Next.js が後段に付けるヘッダーと実際のプロキシ経路を含め、Cloud Run の正しい
接続元 IP は未検証です。そのため **IP 別 rate limit の商用β受入は BLOCKED** です。
本番の rate limit は無効化しません。偽装不能な利用者 IP と後段の trusted proxies を
実環境で検証するまで、この構成を商用βに使用しないでください。

既定の `WARILINK_RATE_LIMIT_SOURCE=ip` は従来の IP 単位の回数制限を使用します。
`WARILINK_RATE_LIMIT_SOURCE=iap` では、API が IAP の署名と audience を検証し、
検証済みの subject を使って利用者単位の回数制限を適用します。WariLink のログインと
グループ認可は引き続き必要です。IAP モードの Cloud Run 実環境での動作は未検証です。

Caddy の HTTP アクセスログは設定していません。Caddy のエラーログ、Next.js と
FastAPI のログは別です。Cloud Run の自動リクエストログと IAP のログも別であり、
この設定はそれらの内容を制御しません。新しい招待 URL は `/join#token=…`、API は固定 path と JSON 本文を使用します。旧 URL の直接要求は受信ログに記録され得るため、露出の可能性がある招待は必要に応じて失効・再発行してください。Cloud Logging、IAP と OAuth リダイレクト後の fragment 保持は実環境未検証です。**Cloud Logging の秘密保護は BLOCKED** です。

ローカルの Caddy 2.10 系を `PATH` に置くか `CADDY_BINARY` に指定し、API の依存を
用意して `cd apps/api && pytest tests/ops/test_cloudrun_ingress.py` を実行します。
テストは利用可能なポート 3000 に一時的なテスト専用 Web を起動します。既存サービスが
使用中の場合は停止せず、HTTP 検証を実行できません。

## Phase 2A DB 接続

`WARILINK_DATABASE_PROFILE=managed` は PostgreSQL の接続方式のみを指定し、Cloud Run
公開を許可しません。接続 URL は `postgresql+psycopg`、明示ホスト・ポート・DB・認証情報、
`sslmode=verify-full` と絶対パスの CA bundle を要求します。libpq の PG 環境変数は拒否します。
Neon の pooler を示すホスト名は拒否しますが、任意の名前から実際の接続方式を判別することはできません。
直接接続先であることを運用者が確認してください。Neon の権限・接続方式は実環境未検証です。

初期 pool は worker 1、concurrency 2 に対して size 4、overflow 0、timeout 5 秒、recycle 300 秒、
connect timeout 5 秒です。通常処理と独立 rate limit session が同時に接続する前提で、実測が必要です。
instance・revision 重複・Job を含む予算は下記 Phase 2B 設計値を参照してください。

Migration は専用 URL `WARILINK_MIGRATOR_DATABASE_URL` と `NullPool` を使用し、transaction 内の
専用 advisory lock を取得します。`lock_timeout=5s` と `statement_timeout=120s` は migration の
transaction にのみ適用します。`postgres-roles.sql` は既存の専用 DB で必要な role 作成・schema 所有権
移転権限を持つ管理者が初回のみ実行する想定です。管理者には対象 DB・schema・既存 object の管理権限と、
新しい migrator への所有権移転およびその default privileges を設定できる権限（必要に応じた role membership）
が必要です。同名 role は上書きしません。Neon の管理者権限で実行可能かは未検証です。
空 DB は対象 table・sequence が存在しないこと、既存 head DB は 29 業務 table と
`alembic_version` の列集合、2 sequence、RLS 無効、列 ACL を検査してから導入します。
role・所有権・実効権限・default ACL の事後検査が失敗した場合は transaction 全体を戻します。
型・制約・index の完全な fingerprint は対象外です。
直接 ACL は object の実所有者に加え、DB の製品 3 role への CONNECT、schema の app・backup への
USAGE、業務 table の app の DML と backup の SELECT、`alembic_version` の両 role の SELECT、
sequence の app の USAGE・SELECT と backup の SELECT だけを許可します。所有者以外の grant option、
列単位 grant、第三者・PUBLIC への直接 grant は拒否します。初回 bootstrap は既存の第三者 grant を
自動削除せず、変更前に停止します。権限のない第三者 role の存在自体は拒否しません。

専用 PostgreSQL 18 による再現コマンドと対象範囲は `infra/cloudrun/local-db/README.md` を参照して
ください。独立レビューと Neon の実環境検証は未実施です。GCS 削除ジャーナルと Cloud Run 起動統合は
Phase 2B 以降の課題であり、本番・商用公開に使用できません。FREE_RELEASE=NO_GO。

## Phase 2B API 起動・接続予算

Cloud Run API は以下の command を明示します（既存 Dockerfile の既定 CMD は変更しません）。

```
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --lifespan on --timeout-keep-alive 65 --no-proxy-headers --no-access-log
```

managed profile は起動前に同一 pool で read-only の DB 検査を実行し、失敗時は起動しません。
`GET /api/v1/health` は起動時検査成功を示し、継続的な DB 可用性を監視しません。
API の startup probe はこの path・port 8000、initialDelaySeconds 0、periodSeconds 10、
timeoutSeconds 5、failureThreshold 12 を暫定設計とします。120 秒は起動予算であり、個別 SQL の
statement timeout ではありません。API の成功後に Web、その後 Caddy を起動する依存関係を設計します。

`connection-budget.json` は worker 1、concurrency 2、revision ごと最大 2 instance、同時 2 revision を
前提とします。通常 API 8、revision 重複 8、migration 1、他の運用 Job 予約 4、安全余裕 11 で、
内部予約・管理者・他サービス分を除いた利用可能接続枠を 32 要求します。これは DB の max_connections
実測値ではありません。Cloud Run の最大 instance は一時的に超過し得て、余裕 11 枠で必ず収まる保証は
ありません。migration は単一 task・同時実行 1、他の Job の 4 枠は予約であって実行許可ではありません。
各 Job の接続数と重複制御は後続工程で検証します。probe、revision・worker の強制、実接続上限は
実環境未検証です。managed profile を選んでも公開可能にはならず、FREE_RELEASE=NO_GO です。

## 公開拒否と設計用 manifest

`service.yaml.example` と `migration-job.yaml.example` は未公開の設計例です。Service は
`K_SERVICE`、`K_REVISION`、`K_CONFIGURATION` の存在、または明示的な
`WARILINK_DEPLOYMENT_TARGET=cloudrun` により設定や profile に関係なく起動を拒否します。
Phase 3 で永続削除ジャーナルと運用・セキュリティ検証を完了した後、`app/main.py` のこの
拒否条件を見直す必要があります。Job は別 service account と migrator 専用 secret を使い、
複数 execution の同時実行は運用側で制御します。CA secret のパスは DB URL 内の
`sslrootcert` と一致させてください。実際の IAM、Cloud Run 設定と通信時間は未検証です。

起動時の read-only transaction は個別 statement 10 秒、lock 5 秒、transaction 全体 90 秒を
上限とします。接続を含む起動予算は 120 秒であり、各 timeout は別の制約です。
検証には PostgreSQL 18 を使用しました。`transaction_timeout` を受け付けない DB では起動検査が
失敗します。実際の managed PostgreSQL のバージョン・機能・起動時間は未確認です。
