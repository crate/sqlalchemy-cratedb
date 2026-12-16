(psycopg)=
(asyncio)=
# asyncio and the PostgreSQL wire protocol

:::{note}
The `crate+psycopg://` dialect is **experimental**. It needs SQLAlchemy 2.0.44
or later, including 2.1, and psycopg 3.3.9 or later. Its behaviour may still
change between releases.
:::

The `crate+psycopg://` dialect connects to CrateDB over the
[PostgreSQL wire protocol] with [psycopg 3], instead of HTTP. It is the way
to use SQLAlchemy's [asyncio extension] with CrateDB, and it also works with
plain `create_engine()`.

SQL compilation, DDL (`CLUSTERED INTO`, `PARTITIONED BY`, `OBJECT` columns),
data types and reflection are the same as with `crate://`: only the driver
underneath is different. Values read from the database have the same Python
types on both dialects.

`crate://` stays the default. It keeps using the HTTP driver, and does not
import psycopg.

## Install

```shell
pip install 'sqlalchemy-cratedb[psycopg]'
```

The `psycopg` extra installs `psycopg[binary]`, SQLAlchemy's asyncio
dependencies, and `certifi` for TLS certificate checks.

## Connect

```python
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

# asyncio
engine = create_async_engine("crate+psycopg://crate@localhost:5432/doc")

# sync
engine = sa.create_engine("crate+psycopg://crate@localhost:5432/doc")
```

`create_async_engine()` selects the asyncio variant of the dialect by itself.
`crate+psycopg_async://` names it explicitly, for tools that only take a URL.

`create_async_engine("crate://...")` raises an `ArgumentError`: the HTTP
driver has no asyncio support, and the error message points to
`crate+psycopg://`. `create_engine("crate://...")` works as before.

- The PostgreSQL wire protocol listens on **port 5432**, not on the HTTP
  port 4200.
- The user defaults to `crate`.
- The database name of the URL is the default schema of the connection.
  It defaults to `doc`. `?schema=sensors` does the same as the database path
  `/sensors`, so a `crate://` URL with `?schema=` keeps its schema. A URL
  that names two different schemas, such as `/doc?schema=sensors`, raises
  an `ArgumentError`.
- Connections always run in autocommit mode, also when they come from
  `creator=` or `async_creator=`.

Other URL query parameters are passed to the driver as [libpq connection
parameters], for example `connect_timeout`. The dialect sets
`connect_timeout=10` unless the URL sets it.

### TLS and CrateDB Cloud

To connect to CrateDB Cloud, add `?sslmode=verify-full`:

```python
engine = create_async_engine(
    "crate+psycopg://admin:<PASSWORD>@example.aks1.westeurope.azure.cratedb.net:5432/doc"
    "?sslmode=verify-full"
)
```

With `sslmode=verify-ca` or `verify-full` and no `sslrootcert`, the dialect
checks the server certificate against the CA set of `certifi`. It does not
override a CA set that libpq finds on its own, in `PGSSLROOTCERT` or in
`~/.postgresql/root.crt`.

Port 5432 is open on every CrateDB Cloud plan. If you restrict access to your
cluster by IP address, or connect over a private network, allow port 5432 the
same way as port 4200.

### Several hosts

For a cluster, name several hosts. The driver connects to the first one that
answers; `load_balance_hosts=random` spreads the connections over them.

```python
engine = create_async_engine(
    "crate+psycopg://crate@/doc"
    "?host=node1:5432&host=node2:5432&host=node3:5432"
    "&load_balance_hosts=random"
)
```

Also set `client_timeout`, see {ref}`psycopg-client-timeout`.

## Sessions

CrateDB has no transactions. `commit()` and `rollback()` do not fail, but
every statement is applied when it runs, and a rollback does not undo it.

CrateDB makes written rows visible to queries after a table refresh. In
tests and in code that reads its own writes, run `REFRESH TABLE` after each
flush with {ref}`refresh_after_dml() <support-synthetic-refresh>`:

```python
import asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy_cratedb.support import refresh_after_dml

engine = create_async_engine("crate+psycopg://crate@localhost:5432/doc")
Session = async_sessionmaker(engine, expire_on_commit=False)
refresh_after_dml(Session)


async def main():
    async with Session() as session:
        session.add(Item(id="foo"))
        await session.commit()
        item = (await session.execute(sa.select(Item))).scalar_one()

asyncio.run(main())
```

`refresh_after_dml()` accepts an `AsyncEngine`, an `AsyncSession` or an
`async_sessionmaker`. For an `async_sessionmaker`, only the sessions it
creates are refreshed. To refresh a single table, use
`await arefresh_table(connection, table)`:

```python
from sqlalchemy_cratedb.support import arefresh_table

async with engine.connect() as connection:
    await connection.execute(sa.insert(Item).values(id="bar"))
    await arefresh_table(connection, Item)
```

Code that needs a sync connection, such as `MetaData.create_all()`, the
inspector, or pandas' `DataFrame.to_sql()`, runs through `run_sync()`:

```python
async with engine.begin() as connection:
    await connection.run_sync(Base.metadata.create_all)
    tables = await connection.run_sync(lambda c: sa.inspect(c).get_table_names())
```

(psycopg-client-timeout)=
## Timeouts for clusters

If a node stops responding without closing its connections, for example a
frozen host, a statement sent to it waits without limit, and the pool fills up
with waiting connections. libpq has no client-side statement timeout, TCP
keepalives do not fire, and `statement_timeout` runs on the server that does
not answer.

`client_timeout=<seconds>` in the URL ends such a statement on the client:

```python
engine = create_async_engine(
    "crate+psycopg://crate@/doc"
    "?host=node1:5432&host=node2:5432&host=node3:5432"
    "&client_timeout=30"
)
```

When a statement waits longer than `client_timeout`:

- the connection is closed, and the statement raises an `OperationalError`
  that says `client_timeout` expired.
- the error counts as a disconnect, so the pool replaces the connection.
- for 30 seconds, new connections leave that host out, as long as other
  hosts of the URL remain.

The statement may continue to run on the server.

`client_timeout` is off by default, because it also ends statements that are
only slow. Choose a value above your longest query. It plays the role of
asyncpg's `command_timeout`.

- It works with `create_async_engine()` only. With `create_engine()`, it
  raises an `ArgumentError`; use `connect_timeout`, and `tcp_user_timeout` on
  Linux.
- It does not apply when you pass your own `async_creator=`.

## Cancellation

Cancelling an asyncio task stops its statement on the server too, for example
with `asyncio.wait_for()`, or `asyncio.timeout()` on Python 3.11 or later. The
task ends with `CancelledError`, or `TimeoutError` when a timeout cancelled it,
and the connection is closed and replaced in the pool.

```python
async def query():
    async with engine.connect() as connection:
        await connection.execute(sa.text("SELECT ..."))

await asyncio.wait_for(query(), timeout=5)
```

## Batches

`connection.execute(statement, [params, ...])` with an `UPDATE` or `DELETE`,
and an ORM flush that changes several rows, sends all parameter sets in one
round trip. As on `crate://`, it reports one result per parameter set:

```python
result = connection.execute(update, rows)
result.rowcount                  # rows changed by the sets that succeeded
result.context.last_result       # [{"rowcount": 1}, {"rowcount": -2}, ...]
```

`-2` marks a parameter set that failed, for example by violating a `CHECK`
constraint, and also a set whose primary key matches no row. The other sets
are applied. Over the PostgreSQL wire protocol the reason is not available, so
the two cases look the same. If every set reports `-2`, `rowcount` is `-1`.

CrateDB runs a batch as one [bulk operation][CrateDB bulk request errors]: it
answers a failed parameter set with the row count `-3`, and goes on with the
others, as with the HTTP bulk endpoint. PostgreSQL instead fails the whole
batch; CrateDB keeps its behaviour for JDBC compatibility. psycopg reads `-3`
as an unknown count, `-1`, and the dialect reports it as `-2`, like `crate://`.
psycopg's own `executemany()` drops the failed set without an error, so the
dialect never calls it.

To stop at the first failure instead, create the engine with
`executemany_mode="loop"`:

```python
engine = sa.create_engine(
    "crate+psycopg://crate@localhost:5432/doc",
    executemany_mode="loop",
)
```

It sends one statement per parameter set, raises the error of the first set
that fails, and is much slower. A set that matches no rows counts `0`.
The default is `executemany_mode="bulk"`.

An `INSERT` with several parameter sets is sent as multi-row `INSERT` statements,
on both dialects.

{ref}`insert_bulk <support-insert-bulk>` for pandas and Dask works on both
dialects. On `crate+psycopg://` it inserts each chunk with one
`INSERT ... SELECT ... FROM UNNEST(...)` statement.

(psycopg-streaming)=
## Streaming

`AsyncConnection.stream()`, `AsyncSession.stream()`, and the `yield_per` and
`stream_results` execution options read large results through a server-side
cursor, in batches, without loading them into memory:

```python
async with engine.connect() as connection:
    result = await connection.stream(
        sa.select(readings).execution_options(yield_per=10_000)
    )
    async for partition in result.partitions():
        ...
```

It works with `create_engine()` too, with `connection.execution_options(yield_per=...)`.

- SQLAlchemy ignores `yield_per` on `text()` statements, on every backend.
  The cursor is still server-side, but `partitions()` without a size then
  fetches the rest of the result at once. Use `select()`, `partitions(n)`, or
  iterate over the rows.
- The cursors are declared `WITH HOLD`, the only kind CrateDB allows outside a
  transaction. A result that is neither read to the end nor closed keeps its
  cursor open until the connection goes back to the pool, where the dialect
  closes it.
- CrateDB cannot stream a statement that passes a bind parameter to a table
  function, such as `generate_series(%s, %s)`: it fails with "Requested
  parameter index exceeds the number of parameters". Bind parameters in
  `WHERE` work.

## Differences from `crate://`

| | `crate://` (HTTP) | `crate+psycopg://` |
|---|---|---|
| Port | 4200 | 5432 |
| asyncio | no | yes |
| Streaming results | no | yes |
| Cancelling a statement stops the server job | no | yes |
| Failed row in a batch | `-2`, with the error message | `-2`, without the error message |
| `NaN` and `Infinity` in `REAL` and `DOUBLE` columns | stored as `NULL` | stored as they are |
| Error text | starts with the exception name, such as `SQLParseException[...]` | the message only |
| Driver options | crate-python's, such as `error_trace`, `time_zone`, `timeout` | libpq's, such as `connect_timeout`, `sslmode` |
| Default schema | `?schema=sensors` | `/sensors` or `?schema=sensors` |
| `dialect.default_schema_name` | always `doc` | the schema of the connection |
| Several servers | `connect_args={"servers": [...]}` | `?host=a:5432&host=b:5432` |
| Statement timeout on the client | `timeout` | `client_timeout`, asyncio only |
| `dialect.server_version_info` | lowest version in the cluster | version of the node connected to |

## Known limitations

- CrateDB before 6.4.7, and CrateDB 6.5.0, do not escape `"` and `\` in
  array elements sent over the PostgreSQL wire protocol. A `TEXT[]` value
  such as `['x","y']` then reads back as `['x', 'y']`. The stored data is
  correct. Upgrade CrateDB, or read such values through `crate://`. See
  [crate/crate#20436].

## Workarounds

The dialect works around a few differences between CrateDB and PostgreSQL.
Each one goes away when the issue it waits for is resolved.

| Workaround | Why | Waits for |
|---|---|---|
| Errors with SQLSTATE `XX000` are raised as `ProgrammingError`, not `InternalError` | CrateDB sends many errors, such as constraint violations and cast errors, with the generic SQLSTATE `XX000`. `crate://` raises `ProgrammingError` for them | [crate/crate#17489] |
| `prepare_threshold=None` by default: psycopg does not prepare statements on the server | A prepared `DROP TABLE`, `ALTER TABLE` or `INSERT` keeps using the table it was prepared against after the table is recreated | [crate/crate#20311] |
| Batches run in a pipeline with one `Sync`, never through psycopg's `executemany()` | CrateDB answers a failed set with the row count `-3`, which psycopg's `executemany()` drops without an error. Before CrateDB 6.5.2, it also hung with `returning=True` after a bind error | Stays: `-3` is CrateDB's [documented bulk behaviour][CrateDB bulk request errors]. Only the hang is fixed, in CrateDB 6.5.2 ([crate/crate#20633]) |
| psycopg 3.3.9 or later is required | CrateDB reports a cancelled statement with SQLSTATE `XX000`, not `57014`. psycopg below 3.3.9 then raises `InternalError` instead of `CancelledError` | CrateDB sending `57014` for a cancelled statement |
| The reflection queries have their `?` placeholders rewritten to `%s` | The reflection queries of `CrateDialect` are written for the HTTP driver's parameter style | The reflection queries using SQLAlchemy bind parameters |
| `client_timeout` overrides psycopg's internal `AsyncConnection.wait()`. It is used only when `client_timeout` is set | libpq has no client-side statement timeout | A client-side statement timeout in psycopg |


[asyncio extension]: https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html
[CrateDB bulk request errors]: https://cratedb.com/docs/crate/reference/en/latest/interfaces/postgres.html#postgres-bulk-request-errors
[crate/crate#17489]: https://github.com/crate/crate/issues/17489
[crate/crate#20311]: https://github.com/crate/crate/issues/20311
[crate/crate#20633]: https://github.com/crate/crate/issues/20633
[crate/crate#20436]: https://github.com/crate/crate/pull/20436
[libpq connection parameters]: https://www.postgresql.org/docs/current/libpq-connect.html#LIBPQ-PARAMKEYWORDS
[PostgreSQL wire protocol]: https://cratedb.com/docs/crate/reference/en/latest/interfaces/postgres.html
[psycopg 3]: https://www.psycopg.org/psycopg3/
