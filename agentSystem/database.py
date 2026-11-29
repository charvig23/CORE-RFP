import os

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
SQLITE_URL = os.getenv("SQLITE_URL", "sqlite:///./fallback.db")


def _create_engine(url):
    if url and url.startswith("postgresql"):
        # pool_pre_ping drops dead connections instead of failing the request
        return create_engine(url, pool_pre_ping=True)
    return create_engine(SQLITE_URL, connect_args={"check_same_thread": False})


# Try Supabase first. create_engine is lazy, so SELECT 1 forces a real connection.
engine = _create_engine(DATABASE_URL)

try:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    print(f"✓ Connected to database ({engine.dialect.name})")
except Exception as e:
    print(f"⚠ Database connection failed ({e}), falling back to SQLite")
    engine = _create_engine(None)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
