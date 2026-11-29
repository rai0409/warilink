# 隔離コンテナ検証

既存 API / Web Dockerfile と `infra/cloudrun/Dockerfile.caddy` を build し、
`PHASE2B_API_IMAGE`、`PHASE2B_WEB_IMAGE`、`PHASE2B_CADDY_IMAGE` と固定依存 Python の
`PHASE2B_PYTHON` を指定して `infra/cloudrun/local-runtime/run.sh` を実行します。
PostgreSQL、API、Web、Caddy は一意のラベルを持ち、共有 network namespace の Caddy のみ
loopback 公開します。IAP の公開鍵取得だけをテスト fixture に差し替え、署名・claim 検証は
製品コードで実行します。鍵とパスワードは一時的に生成し、テスト後に削除します。
HTTP client は Secure cookie を明示的に運搬します。これはブラウザ HTTPS 試験ではありません。
