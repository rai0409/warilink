from collections.abc import Iterator
from threading import Lock

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal: sessionmaker[Session] | None = None
_engine_lock = Lock()


def get_engine():
    global _engine, _SessionLocal
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                settings = get_settings()
                if settings.database_profile == "managed":
                    from .managed_db import managed_engine  # noqa: PLC0415

                    engine = managed_engine(settings.database_url)
                else:
                    engine = create_engine(settings.database_url, pool_pre_ping=True, future=True)
                try:
                    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
                except BaseException:
                    engine.dispose()
                    raise
                _SessionLocal = sessions
                _engine = engine
    return _engine


def dispose_engine() -> None:
    """Release the current engine and its session factory as one lifecycle unit."""
    global _engine, _SessionLocal
    with _engine_lock:
        engine = _engine
        _engine = None
        _SessionLocal = None
        if engine is not None:
            engine.dispose()


def get_db() -> Iterator[Session]:
    """リクエスト単位のセッション。コミットはエンドポイントが明示的に行う
    (レスポンス送信前に確定させ、コミット失敗をクライアントへ返すため)。未コミットは破棄。"""
    get_engine()
    assert _SessionLocal is not None
    db = _SessionLocal()
    try:
        yield db
    finally:
        db.rollback()
        db.close()
