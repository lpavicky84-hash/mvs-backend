import os
from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.environ["DATABASE_URL"]

# Railway sometimes gives "mysql://" — convert to pymysql driver
if DATABASE_URL.startswith("mysql://"):
    DATABASE_URL = DATABASE_URL.replace("mysql://", "mysql+pymysql://", 1)

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,       # dead connection auto-refresh (Railway MySQL idle drop)
    pool_recycle=280,         # MySQL wait_timeout se pehle connection recycle
    # POOL IS PER-WORKER. total connections = workers x (pool_size + max_overflow).
    # With WEB_CONCURRENCY=2 this is 2 x (15+15) = 60 — comfortably under MySQL's ~150 limit,
    # and far less idle-connection RAM than the old 30/40 (which was 70/worker -> exploded with
    # auto-scaled workers). Fast connection release + fail-fast keep peaks graceful.
    pool_size=15,
    max_overflow=15,          # peak par 30 per worker
    # A bounded admission queue precedes DB access. Do not tie up worker
    # threads for a second long queue when the pool is already exhausted.
    pool_timeout=3,
    pool_use_lifo=True,       # warm connection dobara use (spiky load me behtar, idle kam)
    # PyMySQL resets the socket timeout on each operation. Configure the
    # driver itself so a stalled socket cannot hold a connection indefinitely.
    connect_args=({"connect_timeout": 5, "read_timeout": 15, "write_timeout": 15}
                  if DATABASE_URL.startswith("mysql+pymysql:") else {"connect_timeout": 10}),
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    except Exception:
        # request crash (e.g. IntegrityError) -> aborted transaction ko rollback karke
        # connection saaf return karo (poisoned session/pool na bane).
        try:
            db.rollback()
        except Exception:
            pass
        raise
    finally:
        db.close()
