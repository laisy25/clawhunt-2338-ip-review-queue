"""数据库装配：SQLAlchemy 2（同步）+ psycopg3，连接串只来自环境变量。"""

from __future__ import annotations

from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker


@lru_cache(maxsize=4)
def _sessionmaker(database_url: str) -> sessionmaker[Session]:
    engine = create_engine(
        database_url,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
        pool_recycle=1800,
        future=True,
    )
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def get_sessionmaker(database_url: str) -> sessionmaker[Session]:
    return _sessionmaker(database_url)


def get_engine(database_url: str):
    return _sessionmaker(database_url).kw["bind"]
