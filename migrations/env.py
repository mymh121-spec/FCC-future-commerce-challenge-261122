"""Alembic 마이그레이션 환경 설정 (SQLite 및 PostgreSQL 겸용, FCC_DB_URL 자동 연동)."""

from __future__ import annotations

import os
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from fcc_commerce.repository import Base

try:
    from alembic import context
except ImportError:  # pragma: no cover - optional alembic extra
    context = None

target_metadata = Base.metadata


def get_database_url() -> str:
    env_url = os.getenv("FCC_DB_URL", "").strip()
    if env_url:
        return env_url
    if context is not None:
        return context.config.get_main_option("sqlalchemy.url") or "sqlite:///fcc_commerce.sqlite3"
    return "sqlite:///fcc_commerce.sqlite3"


def run_migrations_offline() -> None:  # pragma: no cover
    assert context is not None
    context.configure(url=get_database_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:  # pragma: no cover
    assert context is not None
    cfg = context.config
    if cfg.config_file_name is not None:
        fileConfig(cfg.config_file_name)
    section = cfg.get_section(cfg.config_ini_section) or {}
    section["sqlalchemy.url"] = get_database_url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context is not None:  # pragma: no cover
    if context.is_offline_mode():
        run_migrations_offline()
    else:
        run_migrations_online()
