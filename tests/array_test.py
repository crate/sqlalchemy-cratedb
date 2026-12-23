# -*- coding: utf-8; -*-
#
# Licensed to CRATE Technology GmbH ("Crate") under one or more contributor
# license agreements.  See the NOTICE file distributed with this work for
# additional information regarding copyright ownership.  Crate licenses
# this file to you under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.  You may
# obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.  See the
# License for the specific language governing permissions and limitations
# under the License.
#
# However, if you have executed another commercial license agreement
# with Crate these terms will supersede the license and you may use the
# software solely pursuant to the terms of the relevant commercial agreement.


import datetime as dt
from decimal import Decimal
from unittest import TestCase
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa
from crate.client.cursor import Cursor
from sqlalchemy.orm import Session, declarative_base
from sqlalchemy.sql import operators

from sqlalchemy_cratedb import Geopoint, ObjectArray
from sqlalchemy_cratedb.dialect import CrateDialect

fake_cursor = MagicMock(name="fake_cursor")
FakeCursor = MagicMock(name="FakeCursor", spec=Cursor)
FakeCursor.return_value = fake_cursor


@patch("crate.client.connection.Cursor", FakeCursor)
class SqlAlchemyArrayTypeTest(TestCase):
    def setUp(self):
        self.engine = sa.create_engine("crate://")
        Base = declarative_base()
        self.metadata = sa.MetaData()

        class User(Base):
            __tablename__ = "users"

            name = sa.Column(sa.String, primary_key=True)
            friends = sa.Column(sa.ARRAY(sa.String))
            scores = sa.Column(sa.ARRAY(sa.Integer))

        self.User = User
        self.session = Session(bind=self.engine)
        self.subscripts = sa.Table(
            "subscripts",
            self.metadata,
            sa.Column("idx", sa.Integer),
            sa.Column("arr0", sa.ARRAY(sa.Integer, zero_indexes=True)),
            sa.Column("arr2d", sa.ARRAY(sa.Integer, dimensions=2)),
            sa.Column("data_list", ObjectArray),
        )

    def assertSQL(self, expected_str, actual_expr):
        self.assertEqual(expected_str, str(actual_expr).replace("\n", ""))

    def assertWhere(self, expected_where, clause):
        s = self.session.query(self.subscripts.c.idx).filter(clause)
        self.assertSQL(
            "SELECT subscripts.idx AS subscripts_idx FROM subscripts WHERE " + expected_where, s
        )

    def test_as_generic(self):
        t1 = sa.Table(
            "t",
            self.metadata,
            sa.Column("int_array", sa.ARRAY(sa.Integer)),
        )
        array_type = t1.c.int_array.type.as_generic()
        assert isinstance(array_type, sa.ARRAY)

    def test_create_with_array(self):
        t1 = sa.Table(
            "t",
            self.metadata,
            sa.Column("int_array", sa.ARRAY(sa.Integer)),
            sa.Column("str_array", sa.ARRAY(sa.String)),
        )
        t1.create(self.engine)
        fake_cursor.execute.assert_called_with(
            ("\nCREATE TABLE t (\n\tint_array ARRAY(INT), \n\tstr_array ARRAY(STRING)\n)\n\n"),
            sa.util.immutabledict({}),
        )

    def test_array_insert(self):
        trillian = self.User(name="Trillian", friends=["Arthur", "Ford"])
        self.session.add(trillian)
        self.session.commit()
        fake_cursor.execute.assert_called_with(
            (
                "INSERT INTO users (name, friends, scores) "
                "VALUES (%(name)s, %(friends)s, %(scores)s)"
            ),
            {"friends": ["Arthur", "Ford"], "name": "Trillian", "scores": None},
        )

    def test_any(self):
        s = self.session.query(self.User.name).filter(self.User.friends.any("arthur"))
        self.assertSQL(
            "SELECT users.name AS users_name FROM users WHERE %(friends_1)s = ANY (users.friends)",
            s,
        )

    def test_any_with_operator(self):
        s = self.session.query(self.User.name).filter(
            self.User.scores.any(6, operator=operators.lt)
        )
        self.assertSQL(
            "SELECT users.name AS users_name FROM users WHERE %(scores_1)s < ANY (users.scores)",
            s,
        )

    def test_index(self):
        s = self.session.query(self.User.name).filter(self.User.scores[1] == 5)
        self.assertSQL(
            "SELECT users.name AS users_name FROM users WHERE users.scores[1] = %(param_1)s", s
        )

    def test_index_zero_indexes(self):
        self.assertWhere("subscripts.arr0[1] = %(param_1)s", self.subscripts.c.arr0[0] == 5)

    def test_index_nested(self):
        self.assertWhere("subscripts.arr2d[1][2] = %(param_1)s", self.subscripts.c.arr2d[1][2] == 5)

    def test_index_column(self):
        t = self.subscripts
        self.assertWhere(
            "subscripts.arr0[(subscripts.idx + %(idx_1)s)] = %(param_1)s", t.c.arr0[t.c.idx] == 5
        )

    def test_index_expression(self):
        s = self.session.query(self.User.name).filter(
            self.User.scores[sa.func.char_length(self.User.name) + 1] == 5
        )
        self.assertSQL(
            "SELECT users.name AS users_name FROM users "
            "WHERE users.scores[(char_length(users.name) + %(char_length_1)s)] = %(param_1)s",
            s,
        )

    def test_index_expression_bindparam(self):
        s = self.session.query(self.User.name).filter(
            self.User.scores[sa.func.char_length(self.User.name) + sa.bindparam("off")] == 5
        )
        self.assertSQL(
            "SELECT users.name AS users_name FROM users "
            "WHERE users.scores[(char_length(users.name) + %(off)s)] = %(param_1)s",
            s,
        )

    def test_index_zero_indexes_bindparam(self):
        self.assertWhere(
            "subscripts.arr0[(%(pos)s + %(param_1)s)] = %(param_2)s",
            self.subscripts.c.arr0[sa.bindparam("pos")] == 5,
        )

    def test_index_type_coerce(self):
        s = self.session.query(self.User.name).filter(
            self.User.scores[sa.type_coerce(sa.literal(2), sa.Integer)] == 5
        )
        self.assertSQL(
            "SELECT users.name AS users_name FROM users WHERE users.scores[2] = %(param_1)s", s
        )

    def test_index_bindparam(self):
        s = self.session.query(self.User.name).filter(self.User.scores[sa.bindparam("pos")] == 5)
        self.assertSQL(
            "SELECT users.name AS users_name FROM users "
            "WHERE users.scores[__[POSTCOMPILE_pos]] = %(param_1)s",
            s,
        )

    def test_index_invalid(self):
        s = self.session.query(self.User.name).filter(self.User.scores[1.5] == 5)
        with self.assertRaises(sa.exc.CompileError) as cm:
            str(s)
        self.assertEqual(
            "CrateDB subscripts take an integer index or a string key, not 1.5", str(cm.exception)
        )

    def test_slice(self):
        s = self.session.query(self.User.name).filter(self.User.scores[1:2] == [5])
        self.assertSQL(
            "SELECT users.name AS users_name FROM users "
            "WHERE users.scores[%(scores_1)s:%(scores_2)s] = %(param_1)s",
            s,
        )

    def test_slice_open(self):
        s = self.session.query(self.User.name).filter(self.User.scores[:2] == [5])
        self.assertSQL(
            "SELECT users.name AS users_name FROM users "
            "WHERE users.scores[:%(scores_1)s] = %(param_1)s",
            s,
        )
        s = self.session.query(self.User.name).filter(self.User.scores[2:] == [5])
        self.assertSQL(
            "SELECT users.name AS users_name FROM users "
            "WHERE users.scores[%(scores_1)s:] = %(param_1)s",
            s,
        )

    def test_slice_step(self):
        s = self.session.query(self.User.name).filter(self.User.scores[1:3:2] == [5])
        with self.assertRaises(sa.exc.CompileError) as cm:
            str(s)
        self.assertEqual("CrateDB array slices do not support a step", str(cm.exception))

    def test_update_element(self):
        stmt = sa.update(self.User.__table__).values({self.User.scores[1]: 99})
        self.assertSQL("UPDATE users SET scores[1] = %(param_1)s", stmt.compile(bind=self.engine))

    def test_object_array_key(self):
        self.assertWhere(
            "%(param_1)s = ANY (subscripts.data_list['foo'])",
            self.subscripts.c.data_list["foo"].any(1),
        )

    def test_object_array_index_key(self):
        self.assertWhere(
            "subscripts.data_list[1]['foo'] = %(param_1)s",
            self.subscripts.c.data_list[1]["foo"] == 1,
        )

    def test_multidimensional_arrays(self):
        t1 = sa.Table(
            "t",
            self.metadata,
            sa.Column("unsupported_array", sa.ARRAY(sa.Integer, dimensions=2)),
        )
        err = None
        try:
            t1.create(self.engine)
        except NotImplementedError as e:
            err = e
        self.assertEqual(str(err), "CrateDB doesn't support multidimensional arrays")


SEPTEMBER_21_NOON_MS = 1789992000000
SEPTEMBER_21_NOON = dt.datetime(2026, 9, 21, 12, 0)


def bind(type_, value):
    dialect = CrateDialect()
    process = type_.dialect_impl(dialect).bind_processor(dialect)
    return process(value) if process else value


def result(type_, value):
    dialect = CrateDialect()
    process = type_.dialect_impl(dialect).result_processor(dialect, None)
    return process(value) if process else value


def test_array_bind_converts_each_dimension():
    type_ = sa.ARRAY(sa.Time, dimensions=2)
    value = ((dt.time(19, 0, 30), None), ())
    assert bind(type_, value) == [["19:00:30", None], []]


def test_array_bind_keeps_null():
    assert bind(sa.ARRAY(sa.Time), None) is None


def test_array_result_converts_each_dimension():
    type_ = sa.ARRAY(sa.DateTime, dimensions=2)
    value = [[SEPTEMBER_21_NOON_MS, None], []]
    assert result(type_, value) == [[SEPTEMBER_21_NOON, None], []]


@pytest.mark.parametrize(
    "process, item_type, value",
    [
        (result, sa.DateTime, [[SEPTEMBER_21_NOON_MS, None]]),
        (bind, sa.Time, [[dt.time(19, 0, 30)]]),
    ],
    ids=["result", "bind"],
)
def test_array_nested_without_dimensions_asks_for_them(process, item_type, value):
    with pytest.raises(ValueError, match="declare the column with `dimensions`"):
        process(sa.ARRAY(item_type), value)


def test_array_result_converts_list_valued_items():
    assert result(sa.ARRAY(Geopoint), [[13.5, 52.5], None]) == [(13.5, 52.5), None]


@pytest.mark.parametrize(
    "item_type, value, expected",
    [
        (sa.DateTime, [SEPTEMBER_21_NOON_MS], (SEPTEMBER_21_NOON,)),
        (sa.Integer, [3, 1], (3, 1)),
    ],
    ids=["DateTime", "Integer"],
)
def test_array_result_honors_as_tuple(item_type, value, expected):
    assert result(sa.ARRAY(item_type, as_tuple=True), value) == expected


def test_array_result_keeps_null():
    assert result(sa.ARRAY(sa.DateTime), None) is None


@pytest.fixture
def engine(cratedb_service):
    engine = cratedb_service.engine
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE IF EXISTS readings")
    return engine


@pytest.mark.parametrize(
    "item_type, values",
    [
        (sa.DateTime, [dt.datetime(2026, 9, 21, 12, 0, 30, 123000), None]),
        (sa.Date, [dt.date(2026, 9, 21), None]),
        (sa.Numeric(10, 2), [Decimal("1.25"), Decimal("-99.90"), None]),
        (sa.Time, [dt.time(19, 0, 30, 123456), None]),
    ],
    ids=["DateTime", "Date", "Numeric", "Time"],
)
def test_array_elements_round_trip_as_python_types(engine, item_type, values):
    table = sa.Table(
        "readings",
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("samples", sa.ARRAY(item_type)),
    )
    with engine.begin() as connection:
        table.create(connection)
        connection.execute(table.insert(), {"id": 1, "samples": values})
        connection.exec_driver_sql("REFRESH TABLE readings")
        items = connection.execute(sa.select(table.c.samples)).scalar_one()
        connection.execute(table.update().values(samples=items))
        connection.exec_driver_sql("REFRESH TABLE readings")
        written_back = connection.execute(sa.select(table.c.samples)).scalar_one()
    assert items == values
    assert [type(item) for item in items] == [type(value) for value in values]
    assert written_back == values


def test_reflected_array_elements_read_as_python_types(engine):
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE readings (samples ARRAY(TIMESTAMP))")
        connection.exec_driver_sql(
            "INSERT INTO readings (samples) VALUES (['2026-09-21T12:00:00', NULL])"
        )
        connection.exec_driver_sql("REFRESH TABLE readings")
        table = sa.Table("readings", sa.MetaData(), autoload_with=connection)
        items = connection.execute(sa.select(table.c.samples)).scalar_one()
    assert items == [SEPTEMBER_21_NOON, None]
