import os
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker
from dotenv import load_dotenv
from .models import Base

load_dotenv()

# DATA_DIR: persistent storage. On Turso we still need a local dir for uploads/results.
DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

TURSO_DATABASE_URL = os.getenv("TURSO_DATABASE_URL", "")
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "")

# Fallback SQLite URL
SQLITE_URL = os.getenv("DATABASE_URL", "")


def _build_engine():
    """Build SQLAlchemy engine.

    Priority:
    1. Turso (libsql) if TURSO_DATABASE_URL is set — persistent, free, no card.
    2. SQLite at DATABASE_URL / DATA_DIR otherwise (ephemeral on free plans).
    """
    if TURSO_DATABASE_URL:
        try:
            import libsql
        except ImportError:
            libsql = None
        if libsql is not None:
            class _ConnProxy:
                def __init__(self, conn):
                    self._conn = conn
                def create_function(self, *a, **k):
                    # libsql connections lack create_function; make it a no-op
                    return None
                def __getattr__(self, name):
                    return getattr(self._conn, name)
                def __enter__(self):
                    return self._conn.__enter__()
                def __exit__(self, *a):
                    return self._conn.__exit__(*a)

            def _connect():
                return _ConnProxy(
                    libsql.connect(TURSO_DATABASE_URL, auth_token=TURSO_AUTH_TOKEN)
                )

            # NullPool: libsql/Turso connections become stale/detached when kept
            # in SQLAlchemy's pool (AssertionError: can't 'checkout' a detached
            # connection fairy). Open a fresh libsql connection per session.
            return create_engine(
                "sqlite://",
                creator=_connect,
                poolclass=NullPool,
                connect_args={"check_same_thread": False},
            )

    # SQLite fallback
    db_url = SQLITE_URL if SQLITE_URL else f"sqlite:///{os.path.join(DATA_DIR, 'dekorinfo.db')}"
    connect_args = {"check_same_thread": False} if "sqlite" in db_url else {}
    return create_engine(db_url, connect_args=connect_args)


engine = _build_engine()

# Create session maker
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create tables (no-op if they already exist)
def init_db():
    Base.metadata.create_all(bind=engine)

# Dependency for FastAPI
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()