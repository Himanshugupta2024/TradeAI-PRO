"""
Database connection and session management.
Auto-creates all tables on import.
"""

import logging
from contextlib import contextmanager
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from config.settings import DATABASE_URL, IS_PRODUCTION
from db.models import Base

logger = logging.getLogger(__name__)


def _create_engine():
    """Create the SQLAlchemy engine with appropriate settings."""
    url = DATABASE_URL or "sqlite:///trading.db"
    from config import settings
    is_prod = getattr(settings, 'IS_PRODUCTION', False) or getattr(settings, 'ENVIRONMENT', '').lower() == 'production'
    if is_prod and ('sqlite' in url or not url):
        raise RuntimeError('Production database configuration error: SQLite is strictly forbidden in production mode.')
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)

    # Normalize bare postgresql:// URLs to an installed driver (psycopg3 or psycopg2)
    if url.startswith("postgresql://"):
        try:
            import psycopg
            url = url.replace("postgresql://", "postgresql+psycopg://", 1)
        except ImportError:
            try:
                import psycopg2
                url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
            except ImportError:
                pass

    kwargs = {"echo": False}
    if "sqlite" in url:
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    else:
        kwargs["pool_pre_ping"] = True
        kwargs["pool_size"] = 5
        kwargs["max_overflow"] = 5
        kwargs["pool_recycle"] = 300
        kwargs["pool_timeout"] = 5
        # Disable server-side prepared statements for Supabase PgBouncer / Transaction pooler
        connect_args = {"connect_timeout": 5, "options": "-c search_path=tradeai,public"}
        if "psycopg" in url and "psycopg2" not in url:
            connect_args["prepare_threshold"] = None
        kwargs["connect_args"] = connect_args

    eng = create_engine(url, **kwargs)
    # Enable WAL mode for SQLite - allows concurrent reads
    if "sqlite" in url:
        from sqlalchemy import event
        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_conn, connection_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()
    else:
        from sqlalchemy import event
        @event.listens_for(eng, "connect")
        def _set_postgres_search_path(dbapi_conn, connection_record):
            try:
                cursor = dbapi_conn.cursor()
                cursor.execute("SET search_path TO tradeai, public")
                cursor.close()
            except Exception:
                pass
    return eng


engine = _create_engine()

SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)



def _add_missing_columns(conn, table: str, cols_to_add: list[tuple[str, str]]) -> None:
    """Add columns that exist on the ORM model but not yet in the live table."""
    existing: set[str] = set()
    try:
        if "sqlite" in str(engine.url):
            res = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
            existing = {r[1] for r in res}
        else:
            res = conn.execute(
                text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"),
                {"t": table},
            ).fetchall()
            existing = {r[0] for r in res}
    except Exception:
        return

    # A table that does not exist yet is created by Base.metadata.create_all,
    # so there is nothing to migrate.
    if not existing:
        return

    for col_name, col_type in cols_to_add:
        if col_name in existing:
            continue
        try:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}"))
            conn.commit()
            logger.info("Migrated %s: added column %s", table, col_name)
        except Exception as e:
            logger.debug("Could not add column %s.%s: %s", table, col_name, e)


def _migrate_schema():
    """Add any missing columns to existing tables for backwards compatibility."""
    try:
        with engine.connect() as conn:
            _add_missing_columns(
                conn,
                "intraday_scans",
                [
                    ("scan_id", "VARCHAR(64)"),
                    ("started_at", "TIMESTAMP"),
                    ("completed_at", "TIMESTAMP"),
                    ("source_last_candle_at", "TIMESTAMP"),
                    ("market_session_date", "DATE"),
                    ("provider", "VARCHAR(32) DEFAULT 'yfinance'"),
                    ("provider_freshness", "VARCHAR(32) DEFAULT '15m Delayed'"),
                    ("symbols_attempted", "INTEGER DEFAULT 0"),
                    ("symbols_successful", "INTEGER DEFAULT 0"),
                    ("symbols_failed", "INTEGER DEFAULT 0"),
                    ("scanner_version", "VARCHAR(16) DEFAULT '2.0.0'"),
                    ("scan_duration_ms", "INTEGER DEFAULT 0"),
                    ("meta_json", "TEXT"),
                ],
            )
            # Calibrated probability provenance (drift monitoring needs it).
            _add_missing_columns(
                conn,
                "trade_outcomes_pg",
                [
                    ("p_calibrated", "FLOAT"),
                    ("p_source", "VARCHAR(64)"),
                ],
            )
            _add_missing_columns(
                conn,
                "daily_selection_outcomes",
                [
                    ("horizon", "VARCHAR(16) DEFAULT 'INTRADAY'"),
                ],
            )
            _add_missing_columns(
                conn,
                "journal_entries",
                [
                    ("fees_inr", "FLOAT"),
                    ("slippage_inr", "FLOAT"),
                    ("mistake_tag", "VARCHAR(64) DEFAULT 'NONE'"),
                ],
            )
            if engine.dialect.name == "postgresql":
                try:
                    conn.execute(
                        text("ALTER TABLE trade_outcomes_pg ALTER COLUMN p_source TYPE VARCHAR(64)")
                    )
                    conn.commit()
                except Exception as exc:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    logger.debug("Postgres column widen skipped for trade_outcomes_pg.p_source: %s", exc)
    except Exception as exc:
        logger.debug("Schema migration check skipped: %s", exc)


def init_db():
    """Create all tables if they don't exist and run auto-migrations."""
    try:
        Base.metadata.create_all(bind=engine)
        _migrate_schema()
    except Exception as exc:
        logger.exception("Failed to initialize database schema: %s", exc)
        if IS_PRODUCTION:
            raise RuntimeError(f"Database schema initialization failed in production: {exc}") from exc
        raise


def check_db_connectivity() -> bool:
    """Check if the database is reachable and accepting queries."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.debug("Database connectivity check failed: %s", exc)
        return False


@contextmanager
def get_session():
    """Yield a new DB session (use in `with` or as context manager)."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def get_sqlite_path() -> str:
    """
    Return the local filesystem path for SQLite connections.
    Extracts the path from settings.DATABASE_URL (e.g. sqlite:////tmp/trading.db or sqlite:///trading.db).
    """
    url = DATABASE_URL or "sqlite:///trading.db"
    if url.startswith("sqlite:///"):
        return url.replace("sqlite:///", "")
    return "trading.db"
