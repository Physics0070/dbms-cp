"""Test fixtures.

Builds TWO independent databases — the e-commerce demo schema and a completely
unrelated 'library' schema — so the whole suite can prove the optimizer is
schema-agnostic.
"""
from __future__ import annotations

import os

# The suite's HTTP client is not a loopback address; path connects are tested separately.
os.environ.setdefault("PATH_CONNECT_SCOPE", "any")
os.environ.setdefault("STATS_PERSIST", "false")   # temporary databases: no stats files left behind
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database.sqlite_adapter import SqliteAdapter  # noqa: E402
from seed.generate import seed_ecommerce, seed_library  # noqa: E402


def _make_adapter(db_path: Path) -> SqliteAdapter:
    return SqliteAdapter(str(db_path))


@pytest.fixture(scope="session")
def ecommerce_adapter(tmp_path_factory) -> SqliteAdapter:
    db = tmp_path_factory.mktemp("ec") / "ecommerce.db"
    conn = sqlite3.connect(db)
    seed_ecommerce(conn, seed=7, customer_count=300, order_count=1200, product_count=150)
    conn.close()
    return _make_adapter(db)


@pytest.fixture(scope="session")
def library_adapter(tmp_path_factory) -> SqliteAdapter:
    db = tmp_path_factory.mktemp("lib") / "library.db"
    conn = sqlite3.connect(db)
    seed_library(conn, seed=7, scale=1)
    conn.close()
    return _make_adapter(db)
