"""Shared fixtures. Database tests need ASSISTANT_TEST_ADMIN_URL: a superuser on
a disposable PostgreSQL 17 (see README, "Run the tests"). End-to-end tests also
need ASSISTANT_TEST_AMQP_URL: a disposable RabbitMQ 4.3. Without them they skip.
Either URL also needs ASSISTANT_TEST_DISPOSABLE=yes: the tests drop and recreate
roles, a database and queues, and refuse to start without that confirmation.

The session fixture builds a fresh database exactly as a deployment would,
plus the synthetic seed:
  deploy/roles.sql -> synthetic/etl.sql -> synthetic/outbox.sql
  -> deploy/migrations + catalog views
"""

import os
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from app.config import Settings
from app.domain.catalog import load_catalog
from app.infra.database import Database, open_worker_database
from app.migrate import apply_migrations, sync_views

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
    """Apply a psql script that uses :'name' variables (deploy/roles.sql)."""
    text = path.read_text(encoding="utf-8")
    for name, value in variables.items():
        text = text.replace(f":'{name}'", sql.Literal(value).as_string(conn))
    conn.execute(text)


@pytest.fixture(scope="session")
def dsns() -> Iterator[Dsns]:
    if not ADMIN_URL:
        pytest.skip("ASSISTANT_TEST_ADMIN_URL not set")
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        admin.execute("DROP ROLE IF EXISTS assistant_worker_test, assistant_reader, assistant_app, assistant_owner, "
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
        run_psql_template(admin, SERVICE / "deploy" / "roles.sql", **PASSWORDS)
        admin.execute((SERVICE / "synthetic" / "etl.sql").read_text(encoding="utf-8"))
        run_psql_template(admin, SERVICE / "synthetic" / "outbox.sql", publisher_password=PUBLISHER_PASSWORD)
    with psycopg.connect(d.owner, autocommit=True) as owner:
        apply_migrations(owner)
        sync_views(owner, load_catalog(str(SERVICE / "synthetic" / "catalog.toml")))
    yield d


def make_settings(d: Dsns, **overrides) -> Settings:
    values = {
        "api_database_url": SecretStr(d.app),
        "worker_database_url": SecretStr(d.app),
        "reader_database_url": SecretStr(d.reader),
        "owner_database_url": SecretStr(d.owner),
        "rabbitmq_url": SecretStr(AMQP_URL) if AMQP_URL else None,
        **overrides,
    }
    return Settings(**values)


@pytest.fixture
def settings(dsns: Dsns) -> Settings:
    return make_settings(dsns)


@pytest.fixture
async def db(settings: Settings) -> AsyncIterator[Database]:
    database = await open_worker_database(settings)
    yield database
    await database.close()


@pytest.fixture
def admin(dsns: Dsns) -> Iterator[psycopg.Connection]:
    with psycopg.connect(dsns.admin, autocommit=True) as conn:
        yield conn


@pytest.fixture(autouse=True)
def _clean_assistant_tables(request: pytest.FixtureRequest) -> None:
    """Empty conversation storage and grants before each database test."""
    if "dsns" not in request.fixturenames:
        return
    with psycopg.connect(request.getfixturevalue("dsns").admin, autocommit=True) as conn:
        conn.execute("TRUNCATE assistant.conversations, assistant.messages, assistant_scope.grants, "
                     "synthetic_outbox.events")
        conn.execute("DELETE FROM synthetic_auth.batch_access WHERE batch_id = 'batch-0419' AND user_id = 'synthetic-user-2'")
        conn.execute("INSERT INTO synthetic_auth.batch_access VALUES ('synthetic-user-1', 'batch-0419') ON CONFLICT DO NOTHING")
