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

import string
import warnings
from collections import defaultdict

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.base import RESERVED_WORDS as POSTGRESQL_RESERVED_WORDS
from sqlalchemy.dialects.postgresql.base import PGCompiler
from sqlalchemy.sql import compiler, operators
from sqlalchemy.sql.elements import (
    BinaryExpression,
    BindParameter,
    Grouping,
    Null,
    Slice,
    TypeCoerce,
)
from sqlalchemy.types import String

from .type.geo import Geopoint, Geoshape
from .type.object import MutableDict, ObjectTypeImpl


def rewrite_update(clauseelement, multiparams, params):
    """change the params to enable partial updates

    sqlalchemy by default only supports updates of complex types in the form of

        "col = ?", ({"x": 1, "y": 2}

    but crate supports

        "col['x'] = ?, col['y'] = ?", (1, 2)

    by using the `ObjectType` (`MutableDict`) type.
    The update statement is only rewritten if an item of the MutableDict was
    changed.
    """
    newmultiparams = []
    _multiparams = multiparams[0]
    if len(_multiparams) == 0:
        return clauseelement, multiparams, params
    for _params in _multiparams:
        newparams = {}
        for key, val in _params.items():
            if not isinstance(val, MutableDict) or (
                not any(val._changed_keys) and not any(val._deleted_keys)
            ):
                newparams[key] = val
                continue

            for subkey, subval in val.items():
                if subkey in val._changed_keys:
                    newparams["{0}['{1}']".format(key, subkey)] = subval
            for subkey in val._deleted_keys:
                newparams["{0}['{1}']".format(key, subkey)] = None
        newmultiparams.append(newparams)
    _multiparams = (newmultiparams,)
    clause = clauseelement.values(newmultiparams[0])
    clause._crate_specific = True
    return clause, _multiparams, params


@sa.event.listens_for(sa.engine.Engine, "before_execute", retval=True)
def crate_before_execute(conn, clauseelement, multiparams, params, *args, **kwargs):
    """
    Rewrite an `UPDATE` with a single parameter set for partial `ObjectType` updates.
    """
    is_crate = conn.dialect.name == "crate"
    if not is_crate or not isinstance(clauseelement, sa.sql.expression.Update) or multiparams:
        return clauseelement, multiparams, params

    clauseelement, rewritten, _ = rewrite_update(clauseelement, ([params],), {})
    return clauseelement, [], rewritten[0][0]


def _require_numeric_precision(type_):
    if isinstance(type_, sa.types.ARRAY):
        _require_numeric_precision(type_.item_type)
        return
    if isinstance(type_, sa.types.TypeDecorator):
        _require_numeric_precision(type_.impl)
        return
    if isinstance(type_, sa.types.Numeric) and not isinstance(type_, sa.types.Float):
        if type_.precision is None:
            raise sa.exc.CompileError(
                "CrateDB stores a NUMERIC column only with a precision, "
                "as in Numeric(precision=10, scale=2)"
            )


class CrateDDLCompiler(compiler.DDLCompiler):
    __special_opts_tmpl = {"partitioned_by": " PARTITIONED BY ({0})"}
    __clustered_opts_tmpl = {
        "number_of_shards": " INTO {0} SHARDS",
        "clustered_by": " BY ({0})",
    }
    __clustered_opt_tmpl = " CLUSTERED{clustered_by}{number_of_shards}"

    def get_column_specification(self, column, **kwargs):
        _require_numeric_precision(column.type)
        colspec = (
            self.preparer.format_column(column)
            + " "
            + self.dialect.type_compiler.process(column.type)
        )

        default = self.get_column_default_string(column)
        if default is not None:
            colspec += " DEFAULT " + default

        if column.computed is not None:
            colspec += " " + self.process(column.computed)

        if column.nullable is False:
            colspec += " NOT NULL"
        elif column.nullable and column.primary_key:
            raise sa.exc.CompileError("Primary key columns cannot be nullable")

        if column.dialect_options["crate"].get("index") is False:
            if isinstance(column.type, (Geopoint, Geoshape, ObjectTypeImpl)):
                raise sa.exc.CompileError(
                    "Disabling indexing is not supported for column "
                    "types OBJECT, GEO_POINT, and GEO_SHAPE"
                )

            colspec += " INDEX OFF"

        if column.dialect_options["crate"].get("columnstore") is False:
            if not isinstance(column.type, (String,)):
                raise sa.exc.CompileError(
                    "Controlling the columnstore is only allowed for STRING columns"
                )

            colspec += " STORAGE WITH (columnstore = false)"

        return colspec

    def visit_computed_column(self, generated):
        if generated.persisted is False:
            raise sa.exc.CompileError(
                "Virtual computed columns are not supported, set 'persisted' to None or True"
            )

        return "GENERATED ALWAYS AS (%s)" % self.sql_compiler.process(
            generated.sqltext, include_table=False, literal_binds=True
        )

    def post_create_table(self, table):
        special_options = ""
        clustered_options = defaultdict(str)
        table_opts = []

        opts = dict(
            (k[len(self.dialect.name) + 1 :], v)
            for k, v in table.kwargs.items()
            if k.startswith("%s_" % self.dialect.name)
        )
        for k, v in opts.items():
            if k in self.__special_opts_tmpl:
                special_options += self.__special_opts_tmpl[k].format(v)
            elif k in self.__clustered_opts_tmpl:
                clustered_options[k] = self.__clustered_opts_tmpl[k].format(v)
            else:
                table_opts.append("{0} = {1}".format(k, v))
        if clustered_options:
            special_options += string.Formatter().vformat(
                self.__clustered_opt_tmpl, (), clustered_options
            )
        if table_opts:
            return special_options + " WITH ({0})".format(", ".join(sorted(table_opts)))
        return special_options

    def visit_foreign_key_constraint(self, constraint, **kw):
        """
        CrateDB does not support foreign key constraints.
        """
        warnings.warn(
            "CrateDB does not support foreign key constraints, "
            "they will be omitted when generating DDL statements.",
            stacklevel=2,
        )
        return

    def visit_unique_constraint(self, constraint, **kw):
        """
        CrateDB does not support unique key constraints.
        """
        warnings.warn(
            "CrateDB does not support unique constraints, "
            "they will be omitted when generating DDL statements.",
            stacklevel=2,
        )
        return

    def visit_create_index(self, create, **kw) -> str:
        """
        CrateDB does not support `CREATE INDEX` statements.
        """
        warnings.warn(
            "CrateDB does not support `CREATE INDEX` statements, "
            "they will be omitted when generating DDL statements.",
            stacklevel=2,
        )
        return "SELECT 1"


class CrateTypeCompiler(compiler.GenericTypeCompiler):
    def visit_string(self, type_, **kw):
        return "STRING"

    def visit_unicode(self, type_, **kw):
        return "STRING"

    def visit_TEXT(self, type_, **kw):
        return "STRING"

    def visit_CLOB(self, type_, **kw):
        return "STRING"

    def visit_NCHAR(self, type_, **kw):
        return self.visit_CHAR(type_, **kw)

    def visit_NVARCHAR(self, type_, **kw):
        return self.visit_VARCHAR(type_, **kw)

    def visit_DECIMAL(self, type_, **kw):
        return self.visit_NUMERIC(type_, **kw)

    def visit_double(self, type_, **kw):
        return "DOUBLE"

    def visit_BIGINT(self, type_, **kw):
        return "LONG"

    def visit_NUMERIC(self, type_, **kw):
        """
        A bare `NUMERIC` is a valid cast target; only columns require the
        precision, which `CrateDDLCompiler` enforces.
        """
        if type_.precision is None:
            return "NUMERIC"
        if type_.scale is None:
            return "NUMERIC({0})".format(type_.precision)
        return "NUMERIC({0}, {1})".format(type_.precision, type_.scale)

    def visit_INTEGER(self, type_, **kw):
        return "INT"

    def visit_SMALLINT(self, type_, **kw):
        return "SHORT"

    def visit_DATETIME(self, type_, **kw):
        return self.visit_TIMESTAMP(type_, **kw)

    def visit_DATE(self, type_, **kw):
        return "DATE" if kw.get("cast_target") else "TIMESTAMP"

    def visit_TIME(self, type_, **kw):
        """
        CrateDB has no storable `TIME` column type. Plain `TIME` does not exist,
        and `TIME WITH TIME ZONE` (TIMETZ) is literal/cast-only ("does not support
        storage"). So store the time-of-day as a `STRING`, holding the value in
        ISO 8601 format (e.g. ``19:00:30.123456``).
        """
        return "STRING"

    def visit_ARRAY(self, type_, **kw):
        if type_.dimensions is not None and type_.dimensions > 1:
            raise NotImplementedError("CrateDB doesn't support multidimensional arrays")
        return "ARRAY({0})".format(self.process(type_.item_type, **kw))

    def visit_unresolved(self, type_, **kw):
        raise sa.exc.CompileError(
            "Unable to represent CrateDB type '{0}' in SQLAlchemy".format(type_.type_name)
        )

    def visit_OBJECT(self, type_, **kw):
        return "OBJECT"

    def visit_FLOAT_VECTOR(self, type_, **kw):
        dimensions = type_.dimensions
        if dimensions is None:
            raise ValueError("FloatVector must be initialized with dimension size")
        return f"FLOAT_VECTOR({dimensions})"

    def visit_TIMESTAMP(self, type_, **kw):
        """
        Support for `TIMESTAMP WITH|WITHOUT TIME ZONE`.

        From `sqlalchemy.dialects.postgresql.base.PGTypeCompiler`.
        """
        return "TIMESTAMP %s" % ((type_.timezone and "WITH" or "WITHOUT") + " TIME ZONE",)

    def visit_FLOAT(self, type_, **kw):
        """
        From `sqlalchemy.sql.sqltypes.Float`.

        When a :paramref:`.Float.precision` is not provided in a
        :class:`_types.Float` type some backend may compile this type as
        an 8 bytes / 64 bit float datatype. To use a 4 bytes / 32 bit float
        datatype a precision <= 24 can usually be provided or the
        :class:`_types.REAL` type can be used.
        This is known to be the case in the PostgreSQL and MSSQL dialects
        that render the type as ``FLOAT`` that's in both an alias of
        ``DOUBLE PRECISION``. Other third party dialects may have similar
        behavior.
        """
        if type_.precision and type_.precision > 24:
            return "DOUBLE"
        return "FLOAT"

    def visit_float(self, type_, **kw):
        """
        The generic `Float` without a precision is an 8-byte `DOUBLE`.

        CrateDB's `FLOAT` is the 4-byte `REAL`, which rounds Python floats to
        24 bits of precision. SQLAlchemy documents a precision-less `Float` as
        8-byte on backends that distinguish the two, such as PostgreSQL and
        MSSQL. A 4-byte column is still available through `Float(precision=24)`
        or lower, `REAL`, or the uppercase `FLOAT` type.
        """
        if type_.precision is None:
            return "DOUBLE"
        return self.visit_FLOAT(type_, **kw)

    def visit_JSON(self, type_, **kw):
        return "OBJECT"

    def visit_JSONB(self, type_, **kw):
        return "OBJECT"


def _slice_bound(value):
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, int):
        raise sa.exc.CompileError(f"CrateDB array slices take integer bounds, not {value!r}")
    return str(value)


class _SubscriptType(sa.types.TypeEngine):
    """
    Renders an array index, an array slice, or an object key as a literal.

    With `int_as_key`, an integer renders as an object key.
    """

    cache_ok = True
    # Reject `None`, instead of rendering it as `NULL`.
    should_evaluate_none = True

    def __init__(self, int_as_key=False):
        self.int_as_key = int_as_key

    def literal_processor(self, dialect):
        def process(value):
            if isinstance(value, slice):
                if value.step is not None:
                    raise sa.exc.CompileError("CrateDB array slices do not support a step")
                return "%s:%s" % (_slice_bound(value.start), _slice_bound(value.stop))
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise sa.exc.CompileError(
                    f"CrateDB subscripts take an integer index or a string key, not {value!r}"
                )
            if isinstance(value, int) and not self.int_as_key:
                return str(value)
            return "'%s'" % str(value).replace("'", "''")

        return process


def _is_top_level_object(element):
    """
    Whether `element` is an object, and not a value taken out of one, which
    may be an array. CrateDB does not accept an array index on an object.
    """
    while isinstance(element, Grouping):
        element = element.element
    if isinstance(element, BinaryExpression) and element.operator in (
        operators.getitem,
        operators.json_getitem_op,
    ):
        return False
    return isinstance(element.type, sa.types.JSON)


def _unwrap_bindparam(element):
    """
    Return the bind parameter inside `element`, if it renders as a bare one.
    """
    inner = element
    while isinstance(inner, Grouping):
        inner = inner.element
    if isinstance(inner, TypeCoerce):
        inner = inner.typed_expression
    return inner if isinstance(inner, BindParameter) else element


class CrateCompiler(compiler.SQLCompiler):
    def visit_typeclause(self, typeclause, **kw):
        """
        Mark that a type is being rendered as a cast target.
        """
        return super().visit_typeclause(typeclause, cast_target=True, **kw)

    visit_on_conflict_do_update = PGCompiler.visit_on_conflict_do_update
    _on_conflict_target = PGCompiler._on_conflict_target

    def _render_subscript(self, binary, **kw):
        left = self.process(binary.left, **kw)
        index = _unwrap_bindparam(binary.right)
        if isinstance(index, Slice):
            return "%s[%s]" % (left, self._render_slice(index, **kw))
        if not isinstance(index, BindParameter):
            # CrateDB accepts bind parameters inside an expression.
            return "%s[%s]" % (left, self.process(index, **kw))

        # CrateDB does not accept a bind parameter as an array index or object
        # key, so render it as a literal.
        type_ = _SubscriptType(int_as_key=_is_top_level_object(binary.left))
        if not index.required:
            type_.literal_processor(self.dialect)(index.effective_value)
        if index.required or getattr(self, "cache_key", None) is not None:
            kw["literal_execute"] = True
        else:
            kw["literal_binds"] = True
        index = sa.type_coerce(index, type_).typed_expression
        return "%s[%s]" % (left, self.process(index, **kw))

    def _render_slice(self, slice_, **kw):
        # CrateDB accepts bind parameters as slice bounds.
        if not isinstance(slice_.step, Null):
            raise sa.exc.CompileError("CrateDB array slices do not support a step")
        return ":".join(
            "" if isinstance(bound, Null) else self.process(bound, **kw)
            for bound in (slice_.start, slice_.stop)
        )

    def visit_getitem_binary(self, binary, operator, **kw):
        return self._render_subscript(binary, **kw)

    def visit_json_getitem_op_binary(self, binary, operator, _cast_applied=False, **kw):
        return self._render_subscript(binary, **kw)

    def visit_any(self, element, **kw):
        return "%s%sANY (%s)" % (
            self.process(element.left, **kw),
            compiler.OPERATORS[element.operator],
            self.process(element.right, **kw),
        )

    def visit_ilike_case_insensitive_operand(self, element, **kw):
        """
        Use native `ILIKE` operator, like PostgreSQL's `PGCompiler`.
        """
        if self.dialect.has_ilike_operator():
            return element.element._compiler_dispatch(self, **kw)
        else:
            return super().visit_ilike_case_insensitive_operand(element, **kw)

    def visit_ilike_op_binary(self, binary, operator, **kw):
        """
        Use native `ILIKE` operator, like PostgreSQL's `PGCompiler`.

        Do not implement the `ESCAPE` functionality, because it is not
        supported by CrateDB.
        """
        if binary.modifiers.get("escape", None) is not None:
            raise NotImplementedError("Unsupported feature: ESCAPE is not supported")
        if self.dialect.has_ilike_operator():
            return "%s ILIKE %s" % (
                self.process(binary.left, **kw),
                self.process(binary.right, **kw),
            )
        else:
            return super().visit_ilike_op_binary(binary, operator, **kw)

    def visit_not_ilike_op_binary(self, binary, operator, **kw):
        """
        Use native `ILIKE` operator, like PostgreSQL's `PGCompiler`.

        Do not implement the `ESCAPE` functionality, because it is not
        supported by CrateDB.
        """
        if binary.modifiers.get("escape", None) is not None:
            raise NotImplementedError("Unsupported feature: ESCAPE is not supported")
        if self.dialect.has_ilike_operator():
            return "%s NOT ILIKE %s" % (
                self.process(binary.left, **kw),
                self.process(binary.right, **kw),
            )
        else:
            return super().visit_not_ilike_op_binary(binary, operator, **kw)

    def limit_clause(self, select, **kw):
        """
        Generate OFFSET / LIMIT clause, PostgreSQL-compatible.
        """
        return PGCompiler.limit_clause(self, select, **kw)

    def for_update_clause(self, select, **kw):
        # CrateDB does not support the `INSERT ... FOR UPDATE` clause.
        # See https://github.com/crate/crate-python/issues/577.
        warnings.warn(
            "CrateDB does not support the 'INSERT ... FOR UPDATE' clause, "
            "it will be omitted when generating SQL statements.",
            stacklevel=2,
        )
        return ""


CRATEDB_RESERVED_WORDS = (
    "add, alter, between, by, called, costs, delete, deny, directory, drop, escape, exists, "
    "extract, first, function, if, index, input, insert, last, match, nulls, object, "
    "persistent, recursive, reset, returns, revoke, set, stratify, transient, try_cast, "
    "unbounded, update".split(", ")
)


class CrateIdentifierPreparer(sa.sql.compiler.IdentifierPreparer):
    """
    Define CrateDB's reserved words to be quoted properly.
    """

    reserved_words = set(list(POSTGRESQL_RESERVED_WORDS) + CRATEDB_RESERVED_WORDS)

    def _unquote_identifier(self, value):
        if value[0] == self.initial_quote:
            value = value[1:-1].replace(self.escape_to_quote, self.escape_quote)
        return value

    def format_type(self, type_, use_schema=True):
        if not type_.name:
            raise sa.exc.CompileError("Type requires a name.")

        name = self.quote(type_.name)
        effective_schema = self.schema_for_object(type_)

        if not self.omit_schema and use_schema and effective_schema is not None:
            name = self.quote_schema(effective_schema) + "." + name
        return name
