import asyncio
import time
from typing import NamedTuple

import pytest
import sqlalchemy as sa
from verlib2 import Version

from sqlalchemy_cratedb.sa_version import SA_VERSION

if SA_VERSION < Version("2.0.44"):
    pytest.skip("The psycopg dialect requires SQLAlchemy 2.0.44", allow_module_level=True)

pytest.importorskip("psycopg")

from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from tests.conftest import CRATEDB_VERSION  # noqa: E402
from tests.util import CrateDBTestAdapter  # noqa: E402

pytestmark = pytest.mark.failover

CLIENT_TIMEOUT = 5
POOL_SIZE = 12
WORKERS = 8

# Seconds.
DURATION = 12
FAULT_AFTER = 3
RECOVERED_FOR = 4
HANG_GUARD = 20


class Statement(NamedTuple):
    started: float
    ended: float
    error: str


@pytest.fixture
def nodes():
    nodes = [CrateDBTestAdapter(CRATEDB_VERSION) for _ in range(3)]
    started = []
    try:
        for node in nodes:
            node.cratedb.with_env("CRATE_HEAP_SIZE", "512m")
            node.start()
            started.append(node)
        yield nodes
    finally:
        for node in started:
            node.stop()


def failover_url(nodes):
    urls = [sa.engine.make_url(node.psycopg_dburi) for node in nodes]
    return sa.engine.make_url("crate+psycopg://crate@/doc").update_query_dict(
        {
            "host": [f"{url.host}:{url.port}" for url in urls],
            "load_balance_hosts": "random",
            "client_timeout": str(CLIENT_TIMEOUT),
            "connect_timeout": "2",
        }
    )


async def fill_pool(engine):
    """
    Open every connection of the pool, and return the ports they connect to.
    """
    connections = [await engine.connect() for _ in range(POOL_SIZE)]
    ports = set()
    for connection in connections:
        raw = await connection.get_raw_connection()
        ports.add(raw.driver_connection.info.port)
        await connection.close()
    return ports


async def select_one(engine):
    async with engine.connect() as connection:
        await connection.execute(sa.text("SELECT 1"))


async def run_statements(engine, stop_at):
    statements = []
    while time.monotonic() < stop_at:
        started = time.monotonic()
        error = ""
        try:
            await asyncio.wait_for(select_one(engine), HANG_GUARD)
        except (sa.exc.DBAPIError, asyncio.TimeoutError) as e:
            error = repr(e)
        statements.append(Statement(started, time.monotonic(), error))
    return statements


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["pause", "kill"])
async def test_pool_recovers_when_a_node_fails(nodes, fault):
    """
    `docker pause` freezes a node: its sockets stay open, but nothing answers.
    `docker kill` closes them. Statements in flight may fail in both cases.
    """
    failing = nodes[1]
    failing_port = sa.engine.make_url(failing.psycopg_dburi).port
    inject_fault = getattr(failing.cratedb.get_wrapped_container(), fault)

    engine = create_async_engine(
        failover_url(nodes), pool_size=POOL_SIZE, max_overflow=0, pool_pre_ping=True
    )
    try:
        # Hosts are picked at random, so a pool can miss the failing node.
        while failing_port not in await fill_pool(engine):
            await engine.dispose()

        fault_at = time.monotonic() + FAULT_AFTER
        stop_at = time.monotonic() + DURATION

        async def fail_node():
            await asyncio.sleep(FAULT_AFTER)
            await asyncio.to_thread(inject_fault)

        _, *results = await asyncio.gather(
            fail_node(), *(run_statements(engine, stop_at) for _ in range(WORKERS))
        )
    finally:
        await asyncio.wait_for(engine.dispose(), HANG_GUARD)

    statements = [statement for result in results for statement in result]
    slowest = max(s.ended - s.started for s in statements if s.ended >= fault_at)
    assert slowest < CLIENT_TIMEOUT + 1
    if fault == "pause":
        assert slowest >= CLIENT_TIMEOUT, "No statement waited for the frozen node"

    recovered = [s for s in statements if s.started >= stop_at - RECOVERED_FOR]
    assert recovered
    assert [s.error for s in recovered if s.error] == []
