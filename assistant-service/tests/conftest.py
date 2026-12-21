"""Shared fixtures. Database tests need ASSISTANT_TEST_ADMIN_URL: a superuser on
a disposable PostgreSQL 17 (see README, "Run the tests"). End-to-end tests also
need ASSISTANT_TEST_AMQP_URL: a disposable RabbitMQ. Without them they skip.
Either URL also needs ASSISTANT_TEST_DISPOSABLE=yes: the tests drop and recreate
roles, a database and queues, and refuse to start without that confirmation.

The session fixture builds a fresh database as a deployment would, plus the
synthetic seed:
  scoped_sql/roles.sql -> assistant schema -> dev/etl.sql -> dev/outbox.sql
  -> assistant/schema.sql and the scope views (dev/setup.py)
"""

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from sqlalchemy import Engine, create_engine

from dev.setup import CATALOG, migrate
from scoped_sql.analytics import ScopedSqlAnalytics
from scoped_sql.catalog import Catalog

SERVICE = Path(__file__).resolve().parents[1]
ADMIN_URL = os.environ.get("ASSISTANT_TEST_ADMIN_URL")
AMQP_URL = os.environ.get("ASSISTANT_TEST_AMQP_URL")
TEST_DB = "assistant_test"
PASSWORDS = {"owner_password": "owner-test", "app_password": "app-test", "reader_password": "reader-test"}
PUBLISHER_PASSWORD = "publisher-test"

DISPOSABLE = os.environ.get("ASSISTANT_TEST_DISPOSABLE") == "yes"


def pytest_configure(config: pytest.Config) -> None:
    if (ADMIN_URL or AMQP_URL) and not DISPOSABLE:
        raise pytest.UsageError(
            "ASSISTANT_TEST_ADMIN_URL / ASSISTANT_TEST_AMQP_URL are set: these tests drop and recreate roles, "
            "a database and queues. Point them only at disposable servers and confirm with "
            "ASSISTANT_TEST_DISPOSABLE=yes.")


needs_db = pytest.mark.skipif(not ADMIN_URL, reason="ASSISTANT_TEST_ADMIN_URL not set")
needs_stack = pytest.mark.skipif(not (ADMIN_URL and AMQP_URL),
                                 reason="ASSISTANT_TEST_ADMIN_URL and ASSISTANT_TEST_AMQP_URL not set")


@dataclass(frozen=True)
class Dsns:
    admin: str  # superuser, test database
    owner: str
    app: str
    reader: str
    publisher: str  # synthetic outbox publisher


def run_psql_template(conn: psycopg.Connection, path: Path, **variables: str) -> None:
    """Apply a psql script that uses :'name' variables (scoped_sql/roles.sql)."""
    text = path.read_text(encoding="utf-8")
    for name, value in variables.items():
        text = text.replace(f":'{name}'", sql.Literal(value).as_string(conn))
    conn.execute(text)


def engine(dsn: str, **kw) -> Engine:
    """A SQLAlchemy engine (psycopg 3 driver) for a libpq connection string."""
    return create_engine("postgresql+psycopg://", connect_args=conninfo_to_dict(dsn), **kw)


@pytest.fixture(scope="session")
def dsns() -> Iterator[Dsns]:
    if not ADMIN_URL:
        pytest.skip("ASSISTANT_TEST_ADMIN_URL not set")
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        admin.execute("DROP ROLE IF EXISTS assistant_api_test, assistant_reader, assistant_app, assistant_owner, "
                      "synthetic_outbox_publisher")
        admin.execute(f"CREATE DATABASE {TEST_DB}")
    d = Dsns(
        admin=make_conninfo(ADMIN_URL, dbname=TEST_DB),
        owner=make_conninfo(ADMIN_URL, dbname=TEST_DB, user="assistant_owner", password=PASSWORDS["owner_password"]),
        app=make_conninfo(ADMIN_URL, dbname=TEST_DB, user="assistant_app", password=PASSWORDS["app_password"]),
        reader=make_conninfo(ADMIN_URL, dbname=TEST_DB, user="assistant_reader", password=PASSWORDS["reader_password"]),
        publisher=make_conninfo(ADMIN_URL, dbname=TEST_DB, user="synthetic_outbox_publisher",
                                password=PUBLISHER_PASSWORD),
    )
    with psycopg.connect(d.admin, autocommit=True) as admin:
        run_psql_template(admin, SERVICE / "scoped_sql" / "roles.sql", **PASSWORDS)
        admin.execute("CREATE SCHEMA assistant AUTHORIZATION assistant_owner")
        admin.execute((SERVICE / "dev" / "etl.sql").read_text(encoding="utf-8"))
        run_psql_template(admin, SERVICE / "dev" / "outbox.sql", publisher_password=PUBLISHER_PASSWORD)
    with psycopg.connect(d.owner, autocommit=True) as owner:
        migrate(owner, Catalog.load(CATALOG))
    yield d


@pytest.fixture(scope="session")
def app_engine(dsns: Dsns) -> Iterator[Engine]:
    e = engine(dsns.app)
    yield e
    e.dispose()


@pytest.fixture(scope="session")
def reader_engine(dsns: Dsns) -> Iterator[Engine]:
    e = engine(dsns.reader, pool_size=4)
    yield e
    e.dispose()


@pytest.fixture
def analytics(app_engine: Engine, reader_engine: Engine) -> ScopedSqlAnalytics:
    a = ScopedSqlAnalytics(app_engine, reader_engine, Catalog.load(CATALOG))
    assert a.verify_isolation() == []
    return a


@pytest.fixture
def admin(dsns: Dsns) -> Iterator[psycopg.Connection]:
    with psycopg.connect(dsns.admin, autocommit=True) as conn:
        yield conn


@pytest.fixture(autouse=True)
def _clean_assistant_tables(request: pytest.FixtureRequest) -> None:
    """Empty conversation storage, grants and the outbox before each database test."""
    if "dsns" not in request.fixturenames:
        return
    with psycopg.connect(request.getfixturevalue("dsns").admin, autocommit=True) as conn:
        conn.execute("TRUNCATE assistant.conversations, assistant.messages, assistant_scope.grants, "
                     "synthetic_outbox.events")
        conn.execute("DELETE FROM synthetic_auth.batch_access WHERE batch_id = 'batch-0419' AND user_id = 'synthetic-user-2'")
        conn.execute("INSERT INTO synthetic_auth.batch_access VALUES ('synthetic-user-1', 'batch-0419') ON CONFLICT DO NOTHING")
