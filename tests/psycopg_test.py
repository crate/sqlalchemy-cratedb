import datetime as dt
import decimal
import importlib
import subprocess
import sys
import types
import uuid

import pytest
import sqlalchemy as sa
from verlib2 import Version

from sqlalchemy_cratedb.sa_version import SA_VERSION

if SA_VERSION < Version("2.0.44"):
    pytest.skip("The psycopg dialect requires SQLAlchemy 2.0.44", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from sqlalchemy_cratedb import Geopoint, ObjectArray, ObjectType, insert_bulk  # noqa: E402
from sqlalchemy_cratedb.dialect_psycopg import (  # noqa: E402
    CrateDialect_psycopg,
    CrateDialectAsync_psycopg,
)
from tests.util import STREAM_ROWS, STREAM_SUM, open_cursors, series  # noqa: E402


@pytest.fixture
def engine(cratedb_service):
    engine = sa.create_engine(cratedb_service.psycopg_dburi)
    yield engine
    engine.dispose()


def connect_args(url):
    return sa.create_engine(url).dialect.create_connect_args(sa.engine.make_url(url))[1]


def test_url_selects_the_psycopg_dialect():
    engine = sa.create_engine("crate+psycopg://")
    assert type(engine.dialect) is CrateDialect_psycopg
    assert engine.dialect.name == "crate"
    assert engine.dialect.driver == "psycopg"
    assert engine.dialect.paramstyle == "pyformat"
    assert not engine.dialect.is_async


def test_http_url_does_not_import_psycopg():
    code = (
        "import sys, sqlalchemy as sa; "
        "engine = sa.create_engine('crate://'); "
        "assert type(engine.dialect).__name__ == 'CrateDialect'; "
        "assert 'sqlalchemy_cratedb.dialect_psycopg' not in sys.modules; "
        "assert 'psycopg' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


def test_connect_args_defaults():
    assert connect_args("crate+psycopg://") == {
        "user": "crate",
        "dbname": "doc",
        "autocommit": True,
        "prepare_threshold": None,
        "connect_timeout": 10,
    }


def test_connect_args_from_url():
    opts = connect_args(
        "crate+psycopg://admin:secret@cratedb.example.org:5433/sensors"
        "?connect_timeout=3&prepare_threshold=5&sslmode=require&autocommit=false"
    )
    assert opts == {
        "host": "cratedb.example.org",
        "port": 5433,
        "user": "admin",
        "password": "secret",
        "dbname": "sensors",
        "connect_timeout": "3",
        "prepare_threshold": 5,
        "sslmode": "require",
        "autocommit": True,
    }


@pytest.mark.parametrize(
    "query, hosts, ports",
    [
        ("host=node1:5433&host=node2:5434&host=node3", "node1,node2,node3", "5433,5434,"),
        ("host=node1,node2&port=5433,5434", "node1,node2", "5433,5434"),
        ("host=node1&host=node2", "node1,node2", None),
    ],
)
def test_connect_args_several_hosts(query, hosts, ports):
    opts = connect_args(f"crate+psycopg://crate@/doc?{query}")
    assert opts["host"] == hosts
    assert opts.get("port") == ports


@pytest.mark.parametrize(
    "url",
    [
        "crate+psycopg://crate@localhost?schema=sensors",
        "crate+psycopg://crate@localhost/sensors?schema=sensors",
    ],
)
def test_connect_args_schema_selects_the_database(url):
    opts = connect_args(url)
    assert opts["dbname"] == "sensors"
    assert "schema" not in opts


def test_connect_args_schema_and_other_database_are_refused():
    with pytest.raises(sa.exc.ArgumentError, match="'doc'.*'sensors'.*/sensors"):
        connect_args("crate+psycopg://crate@localhost/doc?schema=sensors")


@pytest.fixture
def no_libpq_root_cert(monkeypatch, tmp_path):
    """
    A home directory without `.postgresql/root.crt`, and no `PGSSLROOTCERT`.
    """
    monkeypatch.delenv("PGSSLROOTCERT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("sslmode", ["verify-ca", "verify-full"])
def test_connect_args_certificate_checks_use_certifi(sslmode, no_libpq_root_cert):
    certifi = pytest.importorskip("certifi")
    url = f"crate+psycopg://crate@localhost/doc?sslmode={sslmode}"
    assert connect_args(url)["sslrootcert"] == certifi.where()
    assert connect_args(f"{url}&sslrootcert=/etc/ssl/cratedb-ca.pem")["sslrootcert"] == (
        "/etc/ssl/cratedb-ca.pem"
    )


def test_connect_args_certifi_only_for_certificate_checks(no_libpq_root_cert):
    assert "sslrootcert" not in connect_args("crate+psycopg://crate@localhost/doc?sslmode=require")


def test_connect_args_certifi_not_over_pgsslrootcert(monkeypatch, no_libpq_root_cert):
    """
    libpq reads `PGSSLROOTCERT` only when `sslrootcert` is not given.
    """
    pytest.importorskip("certifi")
    monkeypatch.setenv("PGSSLROOTCERT", "/etc/ssl/cratedb-ca.pem")
    url = "crate+psycopg://crate@localhost/doc?sslmode=verify-full"
    assert "sslrootcert" not in connect_args(url)


def test_connect_args_certifi_not_over_default_root_cert(no_libpq_root_cert):
    """
    libpq reads `~/.postgresql/root.crt` only when `sslrootcert` is not given.
    """
    pytest.importorskip("certifi")
    directory = no_libpq_root_cert / ("postgresql" if sys.platform == "win32" else ".postgresql")
    directory.mkdir()
    (directory / "root.crt").write_text("")
    url = "crate+psycopg://crate@localhost/doc?sslmode=verify-full"
    assert "sslrootcert" not in connect_args(url)


def test_client_timeout_is_async_only():
    with pytest.raises(sa.exc.ArgumentError, match="create_async_engine.*tcp_user_timeout"):
        connect_args("crate+psycopg://crate@localhost/doc?client_timeout=5")


def test_client_timeout_in_connect_args_is_async_only():
    """`create_engine()` passes `connect_args` on to `dialect.connect()`."""
    dialect = sa.create_engine("crate+psycopg://").dialect
    with pytest.raises(sa.exc.ArgumentError, match="create_async_engine"):
        dialect.connect(client_timeout=5)


def test_client_timeout_zero_is_off():
    assert "client_timeout" not in connect_args("crate+psycopg://?client_timeout=0")


def test_executemany_mode_defaults_to_bulk():
    assert sa.create_engine("crate+psycopg://").dialect.executemany_mode == "bulk"
    engine = sa.create_engine("crate+psycopg://", executemany_mode="loop")
    assert engine.dialect.executemany_mode == "loop"


def test_unknown_executemany_mode_is_refused():
    with pytest.raises(ValueError, match="executemany_mode='values' is not supported"):
        sa.create_engine("crate+psycopg://", executemany_mode="values")


def test_executemany_mode_from_url():
    url = "crate+psycopg://localhost/?executemany_mode=loop"
    engine = sa.create_engine(url)
    assert engine.dialect.executemany_mode == "loop"
    assert "executemany_mode" not in connect_args(url)
    with pytest.raises(ValueError, match="executemany_mode='values' is not supported"):
        sa.create_engine("crate+psycopg://localhost/?executemany_mode=values")


def test_insert_bulk_path_per_dialect():
    assert CrateDialect_psycopg._insert_bulk_unnest is True
    assert sa.create_engine("crate://").dialect._insert_bulk_unnest is False


@pytest.mark.parametrize("dialect_cls", [CrateDialect_psycopg, CrateDialectAsync_psycopg])
def test_statement_cache_declared_on_each_class(dialect_cls):
    """
    SQLAlchemy reads the flag from the class itself, not from its bases.
    """
    assert dialect_cls.__dict__["supports_statement_cache"] is True


@pytest.mark.parametrize("dialect_cls", [CrateDialect_psycopg, CrateDialectAsync_psycopg])
def test_psycopg_below_minimum_version_is_refused(monkeypatch, dialect_cls):
    monkeypatch.setattr(psycopg, "__version__", "3.3.8")
    with pytest.raises(ImportError, match=r"requires psycopg>=3\.3\.9, found 3\.3\.8"):
        dialect_cls.import_dbapi()


def test_sqlalchemy_below_minimum_version_is_refused(monkeypatch):
    monkeypatch.setattr("sqlalchemy_cratedb.sa_version.SA_VERSION", Version("2.0.43"))
    monkeypatch.delitem(sys.modules, "sqlalchemy_cratedb.dialect_psycopg")
    with pytest.raises(ImportError, match=r"requires SQLAlchemy>=2\.0\.44"):
        importlib.import_module("sqlalchemy_cratedb.dialect_psycopg")


def test_ddl_is_cratedb_ddl():
    table = sa.Table(
        "sensor_readings",
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("payload", ObjectType),
        crate_number_of_shards=3,
    )
    ddl = str(sa.schema.CreateTable(table).compile(dialect=CrateDialect_psycopg()))
    assert "payload OBJECT" in ddl
    assert "CLUSTERED INTO 3 SHARDS" in ddl


def test_initialize(engine, http):
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT 1")).scalar_one() == 1
        driver_connection = connection.connection.driver_connection
        assert isinstance(driver_connection, psycopg.Connection)
        assert driver_connection.autocommit
    assert engine.dialect.default_schema_name == "doc"
    assert engine.dialect.server_version_info == http.dialect.server_version_info


def test_default_schema_is_the_database_name(cratedb_service, http):
    url = sa.engine.make_url(cratedb_service.psycopg_dburi).set(database="sensors")
    engine = sa.create_engine(url)
    table = sa.Table("readings", sa.MetaData(), sa.Column("id", sa.Integer))
    try:
        table.create(engine)
        assert engine.dialect.default_schema_name == "sensors"
        assert "readings" in sa.inspect(http).get_table_names(schema="sensors")
    finally:
        table.drop(engine, checkfirst=True)
        engine.dispose()


def test_user_without_privileges(engine, cratedb_service):
    """
    A new user cannot read `sys.nodes`. Connecting must not depend on it.
    """
    with engine.connect() as connection:
        connection.execute(sa.text("CREATE USER sensor_reader"))
    url = sa.engine.make_url(cratedb_service.psycopg_dburi).set(username="sensor_reader")
    reader = sa.create_engine(url)
    try:
        with reader.connect() as connection:
            assert connection.execute(sa.text("SELECT 1")).scalar_one() == 1
        assert reader.dialect.server_version_info == engine.dialect.server_version_info
        assert reader.dialect.default_schema_name == "doc"
    finally:
        reader.dispose()
        with engine.connect() as connection:
            connection.execute(sa.text("DROP USER sensor_reader"))


def test_connection_from_creator_runs_in_autocommit(cratedb_service):
    url = sa.engine.make_url(cratedb_service.psycopg_dburi)

    def creator():
        return psycopg.connect(host=url.host, port=url.port, user="crate", dbname="doc")

    engine = sa.create_engine(url, creator=creator)
    try:
        with engine.connect() as connection:
            connection.execute(sa.text("SELECT 1"))
            driver_connection = connection.connection.driver_connection
            assert driver_connection.autocommit
            assert driver_connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    finally:
        engine.dispose()


def test_other_isolation_levels_are_refused(cratedb_service):
    engine = sa.create_engine(cratedb_service.psycopg_dburi, isolation_level="REPEATABLE READ")
    try:
        with pytest.raises(sa.exc.ArgumentError, match="Valid isolation levels .* AUTOCOMMIT"):
            engine.connect()
    finally:
        engine.dispose()


def test_unreachable_server():
    engine = sa.create_engine("crate+psycopg://crate@localhost:1/doc?connect_timeout=2")
    with pytest.raises(sa.exc.OperationalError):
        engine.connect()


def test_pool_pre_ping_replaces_a_closed_connection(cratedb_service):
    engine = sa.create_engine(
        cratedb_service.psycopg_dburi, pool_pre_ping=True, pool_size=1, max_overflow=0
    )
    try:
        with engine.connect() as connection:
            first = connection.connection.driver_connection
            first.close()
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT 1")).scalar_one() == 1
            assert connection.connection.driver_connection is not first
    finally:
        engine.dispose()


def test_ddl_repeated_on_a_recreated_table(engine):
    """
    psycopg prepares a statement from its fifth run. A prepared `DROP TABLE`
    fails once the table has been recreated.
    """
    table = sa.Table("recreated_readings", sa.MetaData(), sa.Column("id", sa.Integer))
    for _ in range(7):
        table.create(engine)
        table.drop(engine)


def test_values_match_http(engine, http):
    metadata = sa.MetaData()
    table = sa.Table(
        "psycopg_values",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("day", sa.Date),
        sa.Column("measured_at", sa.DateTime),
        sa.Column("measured_at_tz", sa.DateTime(timezone=True)),
        sa.Column("price", sa.Numeric(10, 2)),
        sa.Column("temperature", sa.Float),
        sa.Column("active", sa.Boolean),
        sa.Column("device_id", sa.Uuid),
        sa.Column("device_name", sa.Uuid(as_uuid=False)),
        sa.Column("tags", sa.ARRAY(sa.String)),
        sa.Column("payload", ObjectType),
        sa.Column("converted", ObjectType),
        sa.Column("events", ObjectArray),
        sa.Column("location", Geopoint),
    )
    row = {
        "id": 1,
        "day": dt.date(2026, 10, 26),
        "measured_at": dt.datetime(2026, 10, 26, 12, 30, 1, 123000),
        "measured_at_tz": dt.datetime(
            2026, 10, 26, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-2))
        ),
        "price": decimal.Decimal("1.50"),
        "temperature": 21.25,
        "active": True,
        "device_id": uuid.UUID("6f0c7b6e-6a3e-4e53-8c0b-0d6c7a1b2c3d"),
        "device_name": "0b6c4d5e-8f9a-4b1c-9d2e-3f4a5b6c7d8e",
        "tags": ["indoor", "calibrated"],
        "payload": {"unit": "celsius", "calibration": {"offset": 0.5}, "history": [20, 21]},
        "converted": {
            "at": dt.datetime(2026, 10, 26, 12, 30, 1, 123000),
            "at_tz": dt.datetime(2026, 10, 26, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-2))),
            "day": dt.date(2026, 10, 26),
            "clock": dt.time(12, 30),
            "amount": decimal.Decimal("1.50"),
            "device": uuid.UUID("6f0c7b6e-6a3e-4e53-8c0b-0d6c7a1b2c3d"),
        },
        "events": [{"kind": "reboot", "codes": [3, 7]}, {"kind": "update"}],
        "location": (10.95667, 47.18917),
    }
    nulls = dict.fromkeys(row) | {"id": 2}
    with engine.connect() as connection:
        metadata.drop_all(connection, checkfirst=True)
        metadata.create_all(connection)
        connection.execute(table.insert(), [row, nulls])
        connection.execute(sa.text("REFRESH TABLE psycopg_values"))
        ours = connection.execute(sa.select(table).order_by(table.c.id)).all()
    try:
        theirs = http.execute(sa.select(table).order_by(table.c.id)).all()
        assert len(ours) == len(theirs) == 2
        for our_row, their_row in zip(ours, theirs):
            for key in row:
                our_value, their_value = getattr(our_row, key), getattr(their_row, key)
                assert type(our_value) is type(their_value), key
                if key == "location" and their_value is not None:
                    their_value = pytest.approx(their_value)
                assert our_value == their_value, key
        assert ours[0].day == row["day"]
        assert ours[0].measured_at == row["measured_at"]
        assert ours[0].measured_at_tz == dt.datetime(2026, 10, 27, 1, 30)
        assert ours[0].device_id == row["device_id"]
        assert ours[0].device_name == row["device_name"]
        assert ours[0].payload == row["payload"]
        assert ours[0].converted == {
            "at": 1793017801123,
            "at_tz": 1793064600000,
            "day": 1792972800000,
            "clock": "12:30:00",
            "amount": "1.50",
            "device": "6f0c7b6e-6a3e-4e53-8c0b-0d6c7a1b2c3d",
        }
        assert ours[0].events == row["events"]
        assert tuple(ours[1]) == (2,) + (None,) * (len(row) - 1)
    finally:
        metadata.drop_all(http)


def test_native_uuid_values_match_http(engine, http):
    if http.dialect.server_version_info < (6, 2):
        pytest.skip("CrateDB < 6.2 has no UUID type")
    metadata = sa.MetaData()
    table = sa.Table(
        "psycopg_uuids",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("firmware_id", sa.UUID),
        sa.Column("firmware_name", sa.UUID(as_uuid=False)),
    )
    row = {
        "id": 1,
        "firmware_id": uuid.UUID("3d2c1b0a-9f8e-4d7c-8b6a-5f4e3d2c1b0a"),
        "firmware_name": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
    }
    with engine.connect() as connection:
        metadata.drop_all(connection, checkfirst=True)
        metadata.create_all(connection)
        connection.execute(
            table.insert(), [row, {"id": 2, "firmware_id": None, "firmware_name": None}]
        )
        connection.execute(sa.text("REFRESH TABLE psycopg_uuids"))
        ours = connection.execute(sa.select(table).order_by(table.c.id)).all()
    try:
        theirs = http.execute(sa.select(table).order_by(table.c.id)).all()
        assert ours == theirs
        assert [type(value) for value in ours[0]] == [type(value) for value in theirs[0]]
        assert tuple(ours[0]) == tuple(row.values())
        assert tuple(ours[1]) == (2, None, None)
    finally:
        metadata.drop_all(http)


DEVICE_IDS = [
    uuid.UUID("5f0b6b4e-6d2a-4a55-9b0e-1c9a3f2d7e41"),
    uuid.UUID("0b6c4d5e-8f9a-4b1c-9d2e-3f4a5b6c7d8e"),
]
INSERT_DEVICE = sa.text("INSERT INTO psycopg_devices (device_id) VALUES (:device_id)")


def _write_devices_with_pandas(connection, method=None):
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"device_id": pd.Series(DEVICE_IDS, dtype=object)})
    frame.to_sql("psycopg_devices", connection, index=False, if_exists="append", method=method)


WRITE_DEVICES = {
    "text": lambda connection: [
        connection.execute(INSERT_DEVICE, {"device_id": value}) for value in DEVICE_IDS
    ],
    "text-executemany": lambda connection: connection.execute(
        INSERT_DEVICE, [{"device_id": value} for value in DEVICE_IDS]
    ),
    "core": lambda connection: connection.execute(
        sa.table("psycopg_devices", sa.column("device_id", sa.String)).insert(),
        [{"device_id": value} for value in DEVICE_IDS],
    ),
    "to_sql": _write_devices_with_pandas,
    "insert_bulk": lambda connection: _write_devices_with_pandas(connection, insert_bulk),
}


@pytest.mark.parametrize("column_type", ["TEXT", "UUID"])
@pytest.mark.parametrize("write", WRITE_DEVICES.values(), ids=WRITE_DEVICES)
def test_uuid_parameters_match_http(engine, http, write, column_type):
    if column_type == "UUID" and http.dialect.server_version_info < (6, 2):
        pytest.skip("CrateDB < 6.2 has no UUID type")
    select = sa.text(
        "SELECT device_id FROM psycopg_devices WHERE device_id = :first OR device_id = ANY(:others)"
    )
    parameters = {"first": DEVICE_IDS[0], "others": DEVICE_IDS[1:]}
    results = []
    try:
        with engine.connect() as connection:
            for writer in (connection, http):
                http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_devices")
                http.exec_driver_sql(f"CREATE TABLE psycopg_devices (device_id {column_type})")
                write(writer)
                http.exec_driver_sql("REFRESH TABLE psycopg_devices")
                values = writer.execute(select, parameters).scalars()
                results.append(sorted(str(value) for value in values))
        ours, theirs = results
        assert ours == theirs == sorted(str(value) for value in DEVICE_IDS)
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_devices")


def test_selected_uuid_parameter_matches_http(engine, http):
    statement = sa.text("SELECT :device_id")
    with engine.connect() as connection:
        ours = connection.execute(statement, {"device_id": DEVICE_IDS[0]}).scalar_one()
    theirs = http.execute(statement, {"device_id": DEVICE_IDS[0]}).scalar_one()
    assert ours == theirs == str(DEVICE_IDS[0])


def test_numeric_keeps_precision(engine):
    """
    psycopg returns `NUMERIC` as an exact `Decimal`.
    """
    metadata = sa.MetaData()
    table = sa.Table(
        "psycopg_balances",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("balance", sa.Numeric(20, 2)),
        sa.Column("balance_float", sa.Numeric(20, 2, asdecimal=False)),
        sa.Column("rate", sa.Numeric(20, 3)),
    )
    balance = decimal.Decimal("9007199254740993.25")
    rate = decimal.Decimal("1.125")
    with engine.connect() as connection:
        metadata.drop_all(connection, checkfirst=True)
        metadata.create_all(connection)
        try:
            connection.execute(
                table.insert(),
                {"id": 1, "balance": balance, "balance_float": balance, "rate": rate},
            )
            connection.execute(sa.text("REFRESH TABLE psycopg_balances"))
            row = connection.execute(
                sa.select(
                    table.c.balance,
                    table.c.balance_float,
                    (table.c.balance * table.c.rate).label("product"),
                )
            ).one()
            assert row.balance == balance
            assert type(row.balance_float) is float
            assert row.balance_float == float(balance)
            # The expression type has a scale of 2 or 3, but its result
            # has scale 5. The digits beyond the expression's scale are kept.
            assert row.product == balance * rate
            assert str(row.product) == "10133099161583617.40625"
        finally:
            metadata.drop_all(connection)


@pytest.fixture
def readings(http):
    http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_readings")
    http.exec_driver_sql(
        "CREATE TABLE psycopg_readings (id INT PRIMARY KEY, value INT CHECK (value >= 0))"
    )
    yield sa.table("psycopg_readings", sa.column("id"), sa.column("value"))
    http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_readings")


def test_sql_errors(engine, readings):
    """
    CrateDB reports a CHECK violation with the generic SQLSTATE XX000, as many
    other errors. `crate://` raises `ProgrammingError` for those.
    """
    with engine.connect() as connection:
        with pytest.raises(sa.exc.ProgrammingError, match=r"CHECK \(\"value\" >= 0\)") as excinfo:
            connection.execute(sa.insert(readings), {"id": 1, "value": -1})
        assert excinfo.value.orig.sqlstate == "XX000"
        with pytest.raises(sa.exc.ProgrammingError):
            connection.execute(sa.text("SELECT * FROM unknown_readings"))
        assert connection.execute(sa.text("SELECT 2")).scalar_one() == 2


INSERT_READING = sa.text("INSERT INTO psycopg_readings (id, value) VALUES (:id, :value)")
UPDATE_READING = sa.text("UPDATE psycopg_readings SET value = :value WHERE id = :id")

BATCHES = {
    "duplicate key": (
        INSERT_READING,
        [{"id": 3, "value": 30}, {"id": 1, "value": 99}, {"id": 4, "value": 40}],
    ),
    "missing primary key": (
        UPDATE_READING,
        [{"id": 0, "value": 5}, {"id": 99, "value": 1}, {"id": 2, "value": 25}],
    ),
    "check constraint": (
        UPDATE_READING,
        [{"id": 0, "value": 5}, {"id": 1, "value": -1}, {"id": 2, "value": 25}],
    ),
    "value that does not cast": (
        UPDATE_READING,
        [{"id": 0, "value": 5}, {"id": 1, "value": "abc"}, {"id": 2, "value": 25}],
    ),
}


def run_batch(connection, http, statement, parameters):
    """
    Run a batch on three stored readings, and return the outcome and the stored rows.
    """
    http.exec_driver_sql("DELETE FROM psycopg_readings")
    http.exec_driver_sql("INSERT INTO psycopg_readings (id, value) VALUES (0, 0), (1, 10), (2, 20)")
    http.exec_driver_sql("REFRESH TABLE psycopg_readings")
    try:
        result = connection.execute(statement, parameters)
    except sa.exc.DBAPIError as e:
        outcome = type(e)
    else:
        counts = [row["rowcount"] for row in result.context.last_result]
        outcome = (counts, result.rowcount)
    # The connection is still usable.
    assert connection.execute(sa.text("SELECT 1")).scalar_one() == 1
    http.exec_driver_sql("REFRESH TABLE psycopg_readings")
    rows = http.exec_driver_sql("SELECT id, value FROM psycopg_readings ORDER BY id").all()
    return outcome, rows


@pytest.mark.parametrize("batch", BATCHES)
def test_executemany_reports_each_row_as_http_does(engine, http, readings, batch):
    """
    A failed row is -2 in `last_result` and the other rows are written, as with
    `bulk_parameters` on `crate://`. A value that does not cast rejects the whole
    batch on both. Only the error message of a failed row is missing.
    """
    statement, parameters = BATCHES[batch]
    expected = run_batch(http, http, statement, parameters)
    with engine.connect() as connection:
        assert run_batch(connection, http, statement, parameters) == expected


def test_executemany_results(engine, http, readings):
    statement, parameters = BATCHES["check constraint"]
    with engine.connect() as connection:
        outcome, rows = run_batch(connection, http, statement, parameters)
    assert outcome == ([1, -2, 1], 2)
    assert rows == [(0, 5), (1, 10), (2, 25)]

    statement, parameters = BATCHES["value that does not cast"]
    with engine.connect() as connection:
        outcome, rows = run_batch(connection, http, statement, parameters)
    assert outcome is sa.exc.ProgrammingError
    assert rows == [(0, 0), (1, 10), (2, 20)]


def test_executemany_rowcount_when_every_row_fails(engine, http, readings):
    parameters = [{"id": 0, "value": -1}, {"id": 1, "value": -1}]
    with engine.connect() as connection:
        outcome, _ = run_batch(connection, http, UPDATE_READING, parameters)
    assert outcome == run_batch(http, http, UPDATE_READING, parameters)[0] == ([-2, -2], -1)


def test_executemany_does_not_use_psycopg_executemany(engine, http, readings, monkeypatch):
    def executemany(*args, **kwargs):
        raise AssertionError("psycopg's executemany() must not be called")

    monkeypatch.setattr(psycopg.Cursor, "executemany", executemany)
    statement, parameters = BATCHES["missing primary key"]
    with engine.connect() as connection:
        outcome, _ = run_batch(connection, http, statement, parameters)
    assert outcome == ([1, -2, 1], 2)


@pytest.mark.parametrize("value", [{1, 2}, [1, 2.5]], ids=["set", "mixed list"])
def test_executemany_writes_nothing_when_a_row_cannot_be_sent(engine, http, readings, value):
    parameters = [{"id": 3, "value": 30}, {"id": 4, "value": value}, {"id": 5, "value": 50}]
    with engine.connect() as connection:
        with pytest.raises((sa.exc.ProgrammingError, sa.exc.DataError)) as excinfo:
            connection.execute(INSERT_READING, parameters)
        assert excinfo.value.connection_invalidated
        connection.rollback()
        assert connection.execute(sa.text("SELECT 1")).scalar_one() == 1
    http.exec_driver_sql("REFRESH TABLE psycopg_readings")
    assert http.exec_driver_sql("SELECT count(*) FROM psycopg_readings").scalar() == 0


def test_executemany_loop_stops_at_the_failed_row(cratedb_service, http, readings):
    engine = sa.create_engine(cratedb_service.psycopg_dburi, executemany_mode="loop")
    parameters = [
        {"id": 0, "value": 5},
        {"id": 99, "value": 1},
        {"id": 1, "value": -1},
        {"id": 2, "value": 25},
    ]
    try:
        with engine.connect() as connection:
            outcome, _ = run_batch(connection, http, UPDATE_READING, parameters[:2])
            # One statement per row: a key that matches nothing updates 0 rows.
            assert outcome == ([1, 0], 1)
            outcome, rows = run_batch(connection, http, UPDATE_READING, parameters)
    finally:
        engine.dispose()
    assert outcome is sa.exc.ProgrammingError
    # The rows before the failed one are written, the rows after it are not sent.
    assert rows == [(0, 5), (1, 10), (2, 20)]


def test_executemany_core_update(engine, http, readings):
    """
    An `update()` with several parameter sets keeps every set.
    """
    update = sa.update(readings).where(readings.c.id == sa.bindparam("b_id"))
    update = update.values(value=sa.bindparam("b_value"))
    with engine.connect() as connection:
        outcome, rows = run_batch(
            connection,
            http,
            update,
            [{"b_id": 1, "b_value": 15}, {"b_id": 99, "b_value": 0}, {"b_id": 2, "b_value": 25}],
        )
    assert outcome == ([1, -2, 1], 2)
    assert rows == [(0, 0), (1, 15), (2, 25)]


def test_orm_flush_of_several_rows(engine, http):
    from sqlalchemy.orm import Session, declarative_base

    Base = declarative_base()

    class Sensor(Base):
        __tablename__ = "psycopg_sensors"
        id = sa.Column(sa.Integer, primary_key=True)
        name = sa.Column(sa.String)

    Base.metadata.drop_all(engine, checkfirst=True)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add_all([Sensor(id=i, name=f"s{i}") for i in range(10)])
            session.commit()
            session.execute(sa.text("REFRESH TABLE psycopg_sensors"))
            for sensor in session.scalars(sa.select(Sensor)):
                sensor.name = sensor.name.upper()
            session.commit()
        http.exec_driver_sql("REFRESH TABLE psycopg_sensors")
        names = http.exec_driver_sql("SELECT name FROM psycopg_sensors ORDER BY id").scalars()
        assert list(names) == [f"S{i}" for i in range(10)]
    finally:
        Base.metadata.drop_all(http)


def bulk_frame(pd):
    return pd.DataFrame(
        {
            "id": range(100),
            "name": [f"n{i}" for i in range(100)],
            "value": [i / 2 for i in range(100)],
            "flag": [i % 2 == 0 for i in range(100)],
            "ts": pd.date_range("2026-01-01", periods=100, freq="s"),
        }
    )


def test_insert_bulk_writes_the_same_rows_as_http(engine, http):
    pd = pytest.importorskip("pandas")
    from sqlalchemy_cratedb import insert_bulk

    def write(connection, name):
        bulk_frame(pd).to_sql(
            name, con=connection, index=False, if_exists="replace", chunksize=30, method=insert_bulk
        )
        http.exec_driver_sql(f"REFRESH TABLE {name}")
        return http.exec_driver_sql(f"SELECT * FROM {name} ORDER BY id").all()  # noqa: S608

    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT"):
            statements.append((statement, executemany))

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        with engine.connect() as connection:
            rows = write(connection, "psycopg_bulk")
        # One `UNNEST` statement per chunk of scalars.
        assert len(statements) == 4
        assert all("UNNEST" in statement and not many for statement, many in statements)
        assert len(rows) == 100
        assert rows[42][:4] == (42, "n42", 21.0, True)
        expected = write(http, "psycopg_bulk_http")
        assert rows == expected
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk")
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_http")


LIST_COLUMNS = {
    # name: (DDL of an existing table or None, values, dtype)
    "int array": ("ARRAY(INT)", [[1, 2], [3], None], None),
    "text array": (None, [["x"], ["y", "z"], []], {"x": sa.ARRAY(sa.String)}),
    "object array": (None, [[{"k": 1}], [{"k": 2}, {"k": 3}], None], {"x": ObjectArray}),
    "float vector": ("FLOAT_VECTOR(2)", [[0.5, 0.25], [1.0, 2.0], None], None),
    "geo point": ("GEO_POINT", [[9.5, 47.25], [10.0, 50.0], None], None),
    "object": ("OBJECT(DYNAMIC)", [{"a": 1}, {"b": "x"}, None], None),
}


@pytest.mark.parametrize("case", LIST_COLUMNS)
def test_insert_bulk_with_list_columns(engine, http, case):
    """
    `UNNEST` flattens an array of arrays: a chunk with list values, or with a
    column of only NULLs, is sent as one array of row objects, and writes what
    `crate://` writes. Appending to an existing table without `dtype`, as
    cratedb-toolkit does, works as well.
    """
    pd = pytest.importorskip("pandas")
    from sqlalchemy_cratedb import insert_bulk

    ddl, values, dtype = LIST_COLUMNS[case]
    frame = pd.DataFrame({"id": [1, 2, 3], "x": values})

    def write(connection):
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_lists")
        if ddl:
            http.exec_driver_sql(f"CREATE TABLE psycopg_bulk_lists (id INT, x {ddl})")
        frame.to_sql(
            "psycopg_bulk_lists",
            con=connection,
            index=False,
            if_exists="append",
            chunksize=2,
            method=insert_bulk,
            dtype=dtype,
        )
        http.exec_driver_sql("REFRESH TABLE psycopg_bulk_lists")
        return http.exec_driver_sql("SELECT * FROM psycopg_bulk_lists ORDER BY id").all()

    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT"):
            statements.append(executemany)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        with engine.connect() as connection:
            rows = write(connection)
        # One statement per chunk.
        assert statements == [False, False]
        assert len(rows) == 3
        expected = write(http)
        assert rows == expected
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_lists")


INSERT_BULK_TYPES = {
    "a": ("BIGINT", 9007199254740993),
    "b": ("DOUBLE", 1.5),
    "c": ("BOOLEAN", True),
    "d": ("TEXT", "x"),
    "e": ("TIMESTAMP WITH TIME ZONE", dt.datetime(2026, 1, 1, 10, tzinfo=dt.timezone.utc)),
    "f": ("TIMESTAMP WITHOUT TIME ZONE", dt.datetime(2026, 1, 1, 10)),
    "g": ("NUMERIC(10, 2)", decimal.Decimal("12.34")),
    "h": ("IP", "10.0.0.1"),
    "i": ("GEO_POINT", [9.5, 47.25]),
    "j": ("GEO_SHAPE", {"type": "Point", "coordinates": [1.0, 2.0]}),
    "k": ("OBJECT(DYNAMIC)", {"a": {"b": [1, None]}}),
    "l": ("ARRAY(OBJECT)", [{"k": 1}]),
    "m": ("ARRAY(TEXT)", ["y", None]),
    "n": ("FLOAT_VECTOR(2)", [0.5, 0.25]),
    "o": ("ARRAY(ARRAY(INTEGER))", [[1], [2, 3]]),
}


@pytest.mark.parametrize("chunksize", [1, 2], ids=["one row per chunk", "rows mixed"])
def test_insert_bulk_nulls_in_every_type(engine, http, chunksize):
    """
    A field that holds NULL is written as NULL, not skipped with its row.
    """
    pd = pytest.importorskip("pandas")
    from sqlalchemy_cratedb import insert_bulk

    ddl = ", ".join(f"{name} {type_}" for name, (type_, _) in INSERT_BULK_TYPES.items())
    values = {name: value for name, (_, value) in INSERT_BULK_TYPES.items()}
    frame = pd.DataFrame(
        [{"id": 1, **values}, {"id": 2, **dict.fromkeys(values)}, {"id": 3, **values}],
        dtype=object,
    )

    def write(connection):
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_types")
        http.exec_driver_sql(f"CREATE TABLE psycopg_bulk_types (id INT, {ddl})")
        frame.to_sql(
            "psycopg_bulk_types",
            con=connection,
            index=False,
            if_exists="append",
            chunksize=chunksize,
            method=insert_bulk,
        )
        http.exec_driver_sql("REFRESH TABLE psycopg_bulk_types")
        return http.exec_driver_sql("SELECT * FROM psycopg_bulk_types ORDER BY id").all()

    try:
        with engine.connect() as connection:
            rows = write(connection)
        assert [row[0] for row in rows] == [1, 2, 3]
        assert rows[1][1:] == (None,) * len(values)
        expected = write(http)
        assert rows == expected
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_types")


@pytest.mark.parametrize("setting", ["true", "false"])
def test_insert_bulk_restores_the_session_setting(engine, http, setting):
    pd = pytest.importorskip("pandas")
    from sqlalchemy_cratedb import insert_bulk

    frame = pd.DataFrame({"id": [1, 2], "v": [[1, 2], None]})
    http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_setting")
    http.exec_driver_sql("CREATE TABLE psycopg_bulk_setting (id INT, v ARRAY(INTEGER))")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"SET SESSION error_on_unknown_object_key = {setting}")
            frame.to_sql(
                "psycopg_bulk_setting",
                con=connection,
                index=False,
                if_exists="append",
                method=insert_bulk,
            )
            show = connection.exec_driver_sql("SHOW error_on_unknown_object_key").scalar()
            assert show == setting
        http.exec_driver_sql("REFRESH TABLE psycopg_bulk_setting")
        assert http.exec_driver_sql("SELECT count(*) FROM psycopg_bulk_setting").scalar() == 2
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_setting")


def test_insert_bulk_quotes_column_names(engine, http):
    pd = pytest.importorskip("pandas")
    from sqlalchemy_cratedb import insert_bulk

    frame = pd.DataFrame({"id": [1, 2], "it's 100%": [[1], None], "Name": ["a", "b"]})
    try:
        with engine.connect() as connection:
            frame.to_sql(
                "psycopg_bulk_names",
                con=connection,
                index=False,
                if_exists="replace",
                method=insert_bulk,
                dtype={"it's 100%": sa.ARRAY(sa.Integer)},
            )
            frame.iloc[:, [0, 2]].to_sql(
                "psycopg_bulk_names",
                con=connection,
                index=False,
                if_exists="append",
                method=insert_bulk,
            )
        http.exec_driver_sql("REFRESH TABLE psycopg_bulk_names")
        rows = http.exec_driver_sql(
            'SELECT id, "it\'s 100%", "Name" FROM psycopg_bulk_names ORDER BY id, "Name"'
        ).all()
        expected = [(1, [1], "a"), (1, None, "a"), (2, None, "b"), (2, None, "b")]
        assert sorted(rows, key=repr) == sorted(expected, key=repr)
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_names")


SKIPPED_ROWS = {
    # name: (column DDL, stored before, frame column, stored after)
    "value that does not cast": ("v INT", [], ["1", "abc", "3"], [(1,), (3,)]),
    "duplicate primary key": ("v INT PRIMARY KEY", [2], [1, 2, 3], [(1,), (2,), (3,)]),
}


@pytest.mark.parametrize("case", SKIPPED_ROWS)
def test_insert_bulk_raises_when_rows_are_skipped(engine, http, case):
    pd = pytest.importorskip("pandas")
    from sqlalchemy_cratedb import insert_bulk

    ddl, before, values, after = SKIPPED_ROWS[case]
    http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_skipped")
    http.exec_driver_sql(f"CREATE TABLE psycopg_bulk_skipped ({ddl})")
    for value in before:
        http.exec_driver_sql("INSERT INTO psycopg_bulk_skipped (v) VALUES (?)", (value,))
    try:
        with engine.connect() as connection:
            with pytest.raises(sa.exc.DataError, match=r"Inserted 2 of 3 rows"):
                pd.DataFrame({"v": values}).to_sql(
                    "psycopg_bulk_skipped",
                    con=connection,
                    index=False,
                    if_exists="append",
                    method=insert_bulk,
                )
        http.exec_driver_sql("REFRESH TABLE psycopg_bulk_skipped")
        rows = http.exec_driver_sql("SELECT v FROM psycopg_bulk_skipped ORDER BY v").all()
        assert rows == after
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_skipped")


MIXED_TYPES = {
    # name: (column DDL, values of one object column)
    "int and float": ("DOUBLE", [1, 1.5, None]),
    "str and int": ("TEXT", ["a", 1, None]),
    "bool and int": ("BOOLEAN", [True, 0, None]),
}


@pytest.mark.parametrize("case", MIXED_TYPES)
def test_insert_bulk_with_mixed_types(engine, http, case):
    """
    psycopg cannot send values of different Python types as one array, so such
    a chunk is sent as row objects, and writes what.
    """
    pd = pytest.importorskip("pandas")
    from sqlalchemy_cratedb import insert_bulk

    ddl, values = MIXED_TYPES[case]
    frame = pd.DataFrame({"id": [1, 2, 3], "x": pd.Series(values, dtype=object)})

    def write(connection):
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_mixed")
        http.exec_driver_sql(f"CREATE TABLE psycopg_bulk_mixed (id INT, x {ddl})")
        frame.to_sql(
            "psycopg_bulk_mixed",
            con=connection,
            index=False,
            if_exists="append",
            method=insert_bulk,
        )
        http.exec_driver_sql("REFRESH TABLE psycopg_bulk_mixed")
        return http.exec_driver_sql("SELECT * FROM psycopg_bulk_mixed ORDER BY id").all()

    try:
        with engine.connect() as connection:
            rows = write(connection)
        expected = write(http)
        assert len(rows) == 3
        assert rows == expected
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_mixed")


def test_insert_bulk_with_numpy_arrays(engine, http):
    pd = pytest.importorskip("pandas")
    np = pytest.importorskip("numpy")
    from sqlalchemy_cratedb import insert_bulk

    http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_numpy")
    http.exec_driver_sql("CREATE TABLE psycopg_bulk_numpy (id INT, v FLOAT_VECTOR(2))")
    frame = pd.DataFrame({"id": [1, 2], "v": [np.array([0.5, 0.25]), np.array([1.0, 2.0])]})
    try:
        with engine.connect() as connection:
            frame.to_sql(
                "psycopg_bulk_numpy",
                con=connection,
                index=False,
                if_exists="append",
                method=insert_bulk,
            )
        http.exec_driver_sql("REFRESH TABLE psycopg_bulk_numpy")
        rows = http.exec_driver_sql("SELECT * FROM psycopg_bulk_numpy ORDER BY id").all()
        assert rows == [(1, [0.5, 0.25]), (2, [1.0, 2.0])]
    finally:
        http.exec_driver_sql("DROP TABLE IF EXISTS psycopg_bulk_numpy")


def test_reflection_matches_http(engine, http):
    metadata = sa.MetaData()
    sa.Table(
        "psycopg_reflection",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String),
        sa.Column("payload", ObjectType),
    )
    with engine.connect() as connection:
        metadata.drop_all(connection, checkfirst=True)
        metadata.create_all(connection)
        connection.execute(
            sa.text("CREATE VIEW psycopg_reflection_view AS SELECT id FROM psycopg_reflection")
        )
        try:
            ours, theirs = sa.inspect(connection), sa.inspect(http)
            assert "psycopg_reflection" in ours.get_table_names()
            assert ours.get_table_names() == theirs.get_table_names()
            assert ours.get_view_names() == theirs.get_view_names() == ["psycopg_reflection_view"]
            assert str(ours.get_columns("psycopg_reflection")) == str(
                theirs.get_columns("psycopg_reflection")
            )
            assert ours.get_pk_constraint("psycopg_reflection") == {
                "constrained_columns": ["id"],
                "name": "PRIMARY KEY",
            }
            assert ours.get_schema_names() == theirs.get_schema_names()
            assert ours.has_table("psycopg_reflection")
            assert ours.has_table("psycopg_reflection_view")
            definition = ours.get_view_definition("psycopg_reflection_view")
            assert definition == theirs.get_view_definition("psycopg_reflection_view")
            assert "psycopg_reflection" in definition
        finally:
            connection.execute(sa.text("DROP VIEW psycopg_reflection_view"))
            metadata.drop_all(connection)


def test_schema_from_url_query(cratedb_service, http):
    url = cratedb_service.psycopg_dburi.removesuffix("/doc") + "?schema=sensors"
    engine = sa.create_engine(url)
    metadata = sa.MetaData()
    sa.Table("readings", metadata, sa.Column("id", sa.Integer))
    try:
        metadata.create_all(engine)
        assert engine.dialect.default_schema_name == "sensors"
        assert "readings" in sa.inspect(http).get_table_names(schema="sensors")
        assert sa.inspect(engine).has_table("readings")
        assert "readings" in sa.inspect(engine).get_table_names()
        metadata.create_all(engine)
    finally:
        metadata.drop_all(engine, checkfirst=True)
        engine.dispose()


def test_orm_object_partial_update(engine, http):
    """
    A change to one key of an `ObjectType` is written as `payload['key'] = ...`,
    as on `crate://`. A deleted key becomes null.
    """
    from sqlalchemy.orm import Session, declarative_base

    Base = declarative_base()

    class Device(Base):
        __tablename__ = "psycopg_devices"
        id = sa.Column(sa.Integer, primary_key=True)
        payload = sa.Column(ObjectType)

    Base.metadata.drop_all(engine, checkfirst=True)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add(Device(id=1, payload={"firmware": "1.0", "room": "lab"}))
            session.commit()
            session.execute(sa.text("REFRESH TABLE psycopg_devices"))
            device = session.get(Device, 1)
            device.payload["firmware"] = "1.1"
            del device.payload["room"]
            session.commit()
        http.exec_driver_sql("REFRESH TABLE psycopg_devices")
        stored = http.exec_driver_sql("SELECT payload FROM psycopg_devices").scalar()
        assert stored == {"firmware": "1.1", "room": None}
    finally:
        Base.metadata.drop_all(http)


@pytest.mark.parametrize("dialect_cls", [CrateDialect_psycopg, CrateDialectAsync_psycopg])
def test_server_side_cursors_are_supported(dialect_cls):
    assert dialect_cls.supports_server_side_cursors


def test_yield_per_uses_a_server_side_cursor(engine):
    with engine.connect() as connection:
        result = connection.execute(series().execution_options(yield_per=5_000))
        assert result.context._is_server_side
        name = result.cursor.name
        assert open_cursors(connection)[name] is True
        sizes, total = [], 0
        for partition in result.partitions():
            sizes.append(len(partition))
            total += sum(row[0] for row in partition)
        assert sizes == [5_000] * 10
        assert total == STREAM_SUM
        assert name not in open_cursors(connection)


def test_stream_results_on_text_uses_a_server_side_cursor(engine):
    with engine.connect() as connection:
        result = connection.execution_options(stream_results=True).execute(
            sa.text(f"SELECT x FROM generate_series(1, {STREAM_ROWS}) x")
        )
        assert result.context._is_server_side
        assert sum(row[0] for row in result) == STREAM_SUM


def test_orm_yield_per_uses_a_server_side_cursor(engine):
    with sa.orm.Session(engine) as session:
        before = open_cursors(session.connection())
        result = session.execute(series().execution_options(yield_per=5_000))
        new = open_cursors(session.connection()).items() - before.items()
        assert [holdable for _, holdable in new] == [True]
        assert [len(partition) for partition in result.partitions()] == [5_000] * 10


def test_closing_a_stream_early_closes_its_cursor(engine):
    with engine.connect() as connection:
        result = connection.execute(series().execution_options(yield_per=100))
        name = result.cursor.name
        assert len(result.fetchmany(10)) == 10
        result.close()
        assert name not in open_cursors(connection)
        assert connection.execute(sa.text("SELECT 42")).scalar_one() == 42


def test_default_execution_does_not_use_a_server_side_cursor(engine):
    with engine.connect() as connection:
        result = connection.execute(series(10))
        assert not result.context._is_server_side
        assert len(result.all()) == 10


def abandon_unread(result):
    result.fetchmany(5)


def abandon_with_break(result):
    for _ in result:
        break


def abandon_with_exception(result):
    with pytest.raises(RuntimeError):
        for _ in result:
            raise RuntimeError


@pytest.mark.parametrize("abandon", [abandon_unread, abandon_with_break, abandon_with_exception])
def test_pool_closes_the_cursor_of_an_abandoned_stream(cratedb_service, abandon):
    engine = sa.create_engine(cratedb_service.psycopg_dburi, pool_size=1, max_overflow=0)
    try:
        with engine.connect() as connection:
            result = connection.execute(series().execution_options(yield_per=100))
            name = result.cursor.name
            abandon(result)
            assert name in open_cursors(connection)
        with engine.connect() as connection:
            assert name not in open_cursors(connection)
    finally:
        engine.dispose()


def test_rollback_without_server_side_cursors_sends_nothing():
    dialect = sa.create_engine("crate+psycopg://").dialect
    # `cursor=None`: a round trip would fail.
    dialect.do_rollback(types.SimpleNamespace(info={}, cursor=None))
