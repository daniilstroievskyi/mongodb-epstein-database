"""Connections to the Z3 MongoDB and the Z1 PostgreSQL reference, configured from .env.

Secrets are read from .env (or the process environment) and never printed.
"""

from __future__ import annotations

import os
from functools import cache
from urllib.parse import quote_plus

from z3.source import PROJECT_ROOT


@cache
def _dotenv() -> dict[str, str]:
    env: dict[str, str] = {}
    path = PROJECT_ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip("\"'")
    return env


def setting(key: str, default: str | None = None) -> str | None:
    return os.environ.get(key, _dotenv().get(key, default))


def pg_connect(application_name: str = "z3"):
    """Autocommit psycopg connection to the PostgreSQL reference database, session time zone UTC."""
    import psycopg

    connection = psycopg.connect(
        host=setting("POSTGRES_HOST", "127.0.0.1"), port=setting("POSTGRES_PORT", "5432"),
        dbname=setting("POSTGRES_DB", "dbs2"), user=setting("POSTGRES_USER", "postgres"),
        password=setting("POSTGRES_PASSWORD"), autocommit=True, application_name=application_name,
    )
    connection.execute("SET TimeZone='UTC'")
    return connection


def mongo_client(**kwargs):
    """MongoClient for the Z3 workspace. UTC-aware datetimes; Decimal128 stays Decimal128."""
    from pymongo import MongoClient

    user = quote_plus(setting("MONGO_ROOT_USER", "z3admin"))
    password = quote_plus(setting("MONGO_ROOT_PASSWORD") or "")
    host = setting("MONGO_HOST", "127.0.0.1")
    port = setting("MONGO_PORT", "27017")
    return MongoClient(f"mongodb://{user}:{password}@{host}:{port}/?authSource=admin",
                       tz_aware=True, appname="z3", **kwargs)


def mongo_db(**kwargs):
    return mongo_client(**kwargs)[setting("MONGO_DB", "z3")]
