from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from rapidq.core.config import get_settings

# One connection per Lambda instance keeps Neon connection usage predictable (PRD §10)
engine = create_engine(
    get_settings().database_url,
    pool_size=1,
    max_overflow=0,
    pool_pre_ping=True,
)

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session
