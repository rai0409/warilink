import os
from contextlib import asynccontextmanager

import anyio
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.core import errors, iap
from app.core.config import get_settings
from app.core.db import dispose_engine, get_engine
from app.core.managed_db import check_app_database
from app.core.security import RateLimited
from app.modules.expenses.router import router as expenses_router
from app.modules.groups.router import router as groups_router
from app.modules.identity.router import router as identity_router
from app.modules.meta.router import router as meta_router
from app.modules.payment_destinations.router import router as destinations_router
from app.modules.receipts.router import router as receipts_router
from app.modules.settlement.router import router as settlement_router

API_PREFIX = "/api/v1"


def create_app() -> FastAPI:
    target = os.environ.get("WARILINK_DEPLOYMENT_TARGET")
    if any(name in os.environ for name in ("K_SERVICE", "K_REVISION", "K_CONFIGURATION")) or target == "cloudrun":
        raise RuntimeError("Cloud Run service startup is disabled") from None
    if target is not None and target != "standard":
        raise RuntimeError("invalid deployment target") from None
    s = get_settings()
    # 本番の危険な設定は get_settings() の検証で起動前に拒否される(config.production_problems)
    prod = s.environment == "production"
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if s.database_profile != "managed":
            yield
            return
        app.state.database_ready = False

        def check_database() -> None:
            engine = get_engine()
            if engine.url != make_url(s.database_url):
                raise ValueError("database configuration mismatch")
            with engine.connect() as connection, connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                connection.execute(text("SET LOCAL lock_timeout = '5s'"))
                connection.execute(text("SET LOCAL statement_timeout = '10s'"))
                connection.execute(text("SET LOCAL transaction_timeout = '90s'"))
                check_app_database(connection)

        failed = False
        try:
            await anyio.to_thread.run_sync(check_database)
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            try:
                await anyio.to_thread.run_sync(dispose_engine)
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError("managed database startup check failed") from None
        app.state.database_ready = True
        try:
            yield
        finally:
            app.state.database_ready = False
            await anyio.to_thread.run_sync(dispose_engine)

    app = FastAPI(title="WariLink API", version="0.1.0", lifespan=lifespan,
                  openapi_url=None if prod else f"{API_PREFIX}/openapi.json",
                  docs_url=None if prod else f"{API_PREFIX}/docs", redoc_url=None if prod else "/redoc")
    app.state.database_ready = False
    app.add_middleware(
        CORSMiddleware, allow_origins=s.allowed_origins, allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["content-type", "idempotency-key", "if-match", "x-warilink-csrf"],
    )

    @app.middleware("http")
    async def private_headers(request: Request, call_next):
        async def call_safely():
            try:
                return await call_next(request)
            except Exception:
                if not request.url.path.startswith(f"{API_PREFIX}/invites/"):
                    raise
                # 例外には入力本文が含まれる場合があるため、本文や例外文字列を記録しない。
                errors.invite_failure_log(request)
                return errors._problem(request, 500, "INTERNAL_ERROR", "処理に失敗しました")

        health = request.method == "GET" and request.url.path == f"{API_PREFIX}/health"
        if s.database_profile == "managed" and not app.state.database_ready:
            response = errors._problem(request, 503, "DATABASE_NOT_READY", "データベースの準備ができていません")
        elif s.rate_limit_source == "iap" and not health:
            assertions = request.headers.getlist("x-goog-iap-jwt-assertion")
            if len(assertions) != 1:
                response = errors._problem(request, 401, "UNAUTHENTICATED", "認証を確認できませんでした")
            else:
                try:
                    request.state.iap_subject = await anyio.to_thread.run_sync(
                        iap.verify_assertion, assertions[0], s.iap_audience or ""
                    )
                    response = await call_safely()
                except iap.InvalidAssertion:
                    response = errors._problem(request, 401, "UNAUTHENTICATED", "認証を確認できませんでした")
                except iap.IapUnavailable:
                    response = errors._problem(request, 503, "IAP_UNAVAILABLE",
                                               "認証を確認できません。時間をおいて再試行してください")
        else:
            response = await call_safely()
        # グループ・支出・精算は非公開。検索エンジン・共有キャッシュに載せない。
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path.startswith(f"{API_PREFIX}/invites/"):
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    errors.install(app)

    @app.exception_handler(RateLimited)
    async def _rate_limited(request: Request, exc: RateLimited):
        # 本文は他の ApiError と同じ形式。次に試せるまでの秒数を Retry-After でも返す
        response = errors._problem(request, exc.status, exc.code, exc.detail, **exc.extra)
        response.headers["Retry-After"] = str(exc.retry_after)
        return response

    for r in (identity_router, groups_router, expenses_router, settlement_router, meta_router,
              receipts_router, destinations_router):
        app.include_router(r, prefix=API_PREFIX)

    @app.get(f"{API_PREFIX}/health", tags=["meta"])
    def health() -> dict:
        return {"status": "ok", "environment": s.environment}

    return app


app = create_app()
