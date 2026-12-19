"""Execute SQL statements through the same public table adapters as the Python API."""
from __future__ import annotations

from ..errors import QueryError
from .ast import (AlterTable, CreateIndex, CreateTable, Delete, Drop, Insert,
                  Query, Statement, Truncate, Update)
from .executor import QueryExecutor
from .expressions import conjunction, truth
from .optimizer import choose_access
from .operators import batches
from .plan import QueryOptions, QueryResult
from .ast import Source


def _targets(executor, name, where):
    db = executor.db
    table = db.table(name)
    fields = tuple((name, col) for col in table.schema.names)
    condition = executor.expression(where, fields)
    accesses, _, _ = choose_access(db, Source(name), conjunction(condition),
                                   table.schema.names, executor.options, executor.decisions)
    if accesses:
        rids = accesses[0].rids()
        for index in accesses[1:]:
            matching = set(index.rids())
            rids = [rid for rid in rids if rid in matching]
        inputs = ((rid, table.get(rid)) for rid in rids)
    else:
        inputs = table.scan()
    for batch in batches(inputs, executor.size):
        if condition is None:
            yield from batch
        else:
            rows = [row for _, row in batch]
            values = executor.evaluator(fields, rows).vector(condition)
            yield from (pair for pair, value in zip(batch, values) if truth(value) is True)


def _validate_columns(table, columns):
    if len(columns) != len(set(columns)):
        raise QueryError("duplicate column name in mutation")
    return [table.schema.index(c) for c in columns]


def execute_statement(db, statement: Statement, options: QueryOptions | None = None) -> QueryResult:
    """Dispatch a parsed statement. Each row mutation uses the existing table API."""
    executor = QueryExecutor(db, options)
    if isinstance(statement, Query):
        return executor.execute(statement)
    if isinstance(statement, Insert):
        table = db.table(statement.table)
        columns = statement.columns or tuple(table.schema.names)
        positions = _validate_columns(table, columns)
        rows = []
        for expressions in statement.rows:
            if len(expressions) != len(positions):
                raise QueryError("INSERT value count does not match column list")
            evaluator = executor.evaluator((), [()])
            row = [None] * len(table.schema)
            for pos, expression in zip(positions, expressions):
                row[pos] = evaluator.vector(executor.expression(expression))[0]
            table.schema.check_row(row)
            rows.append(tuple(row))
        return QueryResult(rowcount=len(table.insert_many(rows)))
    if isinstance(statement, Update):
        table = db.table(statement.table)
        positions = _validate_columns(table, [name for name, _ in statement.assignments])
        fields = tuple((statement.table, name) for name in table.schema.names)
        expressions = [executor.expression(expr, fields) for _, expr in statement.assignments]
        # Collect all RIDs and evaluate assignments before changing any row. In
        # particular, an NSM UPDATE can move a record to a different RID.
        updates = []
        targets = _targets(executor, statement.table, statement.where)
        for batch in batches(targets, executor.size):
            evaluator = executor.evaluator(fields, [row for _, row in batch])
            vectors = [evaluator.vector(expr) for expr in expressions]
            for i, (rid, old) in enumerate(batch):
                row = list(old)
                for position, vector in zip(positions, vectors):
                    row[position] = vector[i]
                table.schema.check_row(row)
                updates.append((rid, row))
        for rid, row in updates:
            table.update(rid, row)
        return QueryResult(rowcount=len(updates))
    if isinstance(statement, Delete):
        table = db.table(statement.table)
        rids = [rid for rid, _ in _targets(executor, statement.table, statement.where)]
        for rid in rids:
            table.delete(rid)
        return QueryResult(rowcount=len(rids))
    if isinstance(statement, CreateTable):
        db.create_table(statement.name, statement.columns, layout=statement.layout,
                        primary_key=statement.primary_key, foreign_keys=statement.foreign_keys)
    elif isinstance(statement, CreateIndex):
        db.create_index(statement.table, statement.columns, statement.name, statement.kind, statement.unique)
    elif isinstance(statement, Drop):
        if statement.kind == "TABLE":
            db.drop_table(statement.name)
        else:
            db.drop_index(statement.name)
    elif isinstance(statement, Truncate):
        return QueryResult(rowcount=db.truncate_table(statement.table))
    elif isinstance(statement, AlterTable):
        if statement.action == "add_column":
            db.alter_table(statement.table, add=statement.value)
        elif statement.action == "drop_column":
            db.alter_table(statement.table, drop=statement.value)
        elif statement.action == "primary_key":
            db.add_primary_key(statement.table, statement.value)
        elif statement.action == "drop_primary_key":
            db.drop_primary_key(statement.table)
        elif statement.action == "foreign_key":
            db.add_foreign_key(statement.table, statement.value)
        elif statement.action == "drop_foreign_key":
            db.drop_foreign_key(statement.table, statement.value)
        else:
            raise QueryError("unsupported ALTER action")
    else:
        raise QueryError("unsupported statement")
    return QueryResult()
