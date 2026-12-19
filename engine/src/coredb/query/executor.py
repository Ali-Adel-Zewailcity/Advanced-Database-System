"""Compile relational syntax trees into physical operators over CoreDB layouts."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from itertools import islice
import time

from ..errors import QueryError
from .ast import Expr, Item, Order, Query, Select, Source, literal
from .expressions import (AggregateState, EvaluationStats, Evaluator, bind, combine, conjunction, fold,
                          format_expr, grouped, has_aggregate, has_subquery, references, truth, walk)
from .operators import Operator, batches, candidate_pairs, hash_lookup, probe_hash
from .parser import AGGREGATES
from .optimizer import choose_access, column_distinct, equijoin_keys, join_cost, residual_filters, selectivity
from .plan import PlanNode, QueryOptions, QueryPlan, QueryResult


class QueryExecutor:
    """Query planner and executor for a single statement."""

    def __init__(self, db, options: QueryOptions | None = None,
                 now: datetime | None = None, outer: dict | None = None):
        self.db = db
        self.options = options or QueryOptions()
        self.now = now or datetime.now(timezone.utc)
        self.outer = {} if outer is None else outer
        self.decisions = []
        self.eval_stats = EvaluationStats()
        self.size = self.options.batch_size if self.options.mode == "vectorized" else None

    def _subquery(self, query, context):
        return QueryExecutor(self.db, self.options, self.now, context).execute(query)

    def evaluator(self, fields, rows):
        return Evaluator(fields, rows, self.now, self.outer, self._subquery,
                         self.options.common_subexpressions, self.eval_stats)

    def expression(self, expr, fields=(), aggregate=False):
        if expr is None:
            return None
        expr = bind(expr, fields, tuple(self.outer), aggregate)
        return fold(expr, self.decisions, self.now) if self.options.constant_folding else expr

    def _operator(self, name, fields, rows, cost, details, children, produce):
        plan = PlanNode(name, rows, cost + sum(c.plan.estimated_cost for c in children),
                        details, [c.plan for c in children])
        return Operator(plan, fields, produce)

    def _scan(self, source, columns, predicates, goal=None):
        table = self.db.table(source.table)
        accesses, rows, cost = choose_access(self.db, source, predicates, columns, self.options, self.decisions)
        fields = tuple((source.name, c) for c in columns)
        name = "SequentialScan" if not accesses else "IndexScan" if len(accesses) == 1 else "MultiIndexScan"
        details = {"table": source.table, "alias": source.name, "layout": table.layout_name,
                   "columns": list(columns), "indexes": [a.index.name for a in accesses]}
        if goal is not None:
            details["row_goal"] = goal

        def scanned():
            if not accesses:
                for _, row in table.scan(columns):
                    yield row
            else:
                rids = accesses[0].rids()
                if len(accesses) > 1:
                    matches = set(rids)
                    for access in accesses[1:]:
                        matches.intersection_update(access.rids())
                    rids = [rid for rid in rids if rid in matches]
                for rid in rids:
                    yield table.get_projected(rid, columns)

        def produce():
            stream = scanned()
            if goal is not None:
                stream = islice(stream, goal)
            yield from batches(stream, self.size)

        node = self._operator(name, fields, min(rows, goal) if goal is not None else rows,
                              cost, details, [], produce)
        node.distinct = column_distinct(self.db, source, columns)
        if predicates:
            remaining = residual_filters(predicates, source.name, accesses)
            return self._filter(node, combine(predicates), "PushedFilter",
                                estimated=selectivity(remaining, node.plan.estimated_rows))
        return node

    def _filter(self, child, condition, name="Filter", estimated=None):
        if condition is None:
            return child
        estimate = selectivity(conjunction(condition), child.plan.estimated_rows) if estimated is None else estimated

        def produce():
            for batch in child.run():
                values = self.evaluator(child.fields, batch).vector(condition)
                yield [row for row, value in zip(batch, values) if truth(value) is True]

        node = self._operator(name, child.fields, estimate, child.plan.estimated_rows * 0.05,
                              {"predicate": format_expr(condition)}, [child], produce)
        node.distinct = dict(child.distinct)
        return node

    def _join(self, left, right, condition, kind):
        fields = left.fields + right.fields
        keys = equijoin_keys(condition, left.fields, right.fields)
        method, rows, cost, costs = join_cost(left, right, keys, self.options.join_algorithm)
        if kind in ("LEFT", "FULL"):
            rows = max(rows, left.plan.estimated_rows)
        if kind in ("RIGHT", "FULL"):
            rows = max(rows, right.plan.estimated_rows)
        lkeys = [left.fields.index(a) for a, _ in keys]
        rkeys = [right.fields.index(b) for _, b in keys]
        self.decisions.append(f"join {sorted({f[0] for f in left.fields})} with "
                              f"{sorted({f[0] for f in right.fields})}: {method}, "
                              f"costs { {k: round(v, 2) for k, v in costs.items()} }")

        def merge_rows():
            lrows, rrows = list(left.rows()), list(right.rows())
            matched_left, matched_right = set(), set()
            pairs = candidate_pairs(lrows, rrows, method, lkeys, rkeys)
            for pair_batch in batches(pairs, self.size):
                joined = [lrows[i] + rrows[j] for i, j in pair_batch]
                values = self.evaluator(fields, joined).vector(condition)
                for (i, j), row, value in zip(pair_batch, joined, values):
                    if truth(value) is True:
                        matched_left.add(i)
                        matched_right.add(j)
                        yield row
            if kind in ("LEFT", "FULL"):
                for i, row in enumerate(lrows):
                    if i not in matched_left:
                        yield row + (None,) * len(right.fields)
            if kind in ("RIGHT", "FULL"):
                for j, row in enumerate(rrows):
                    if j not in matched_right:
                        yield (None,) * len(left.fields) + row

        def probe_rows():
            build_left = method == "hash" and left.plan.estimated_rows < right.plan.estimated_rows
            build, probe = (left, right) if build_left else (right, left)
            bkeys, pkeys = (lkeys, rkeys) if build_left else (rkeys, lkeys)
            build_rows = list(build.rows())
            lookup = hash_lookup(build_rows, bkeys) if method == "hash" else None
            preserve_build = kind in (("LEFT", "FULL") if build_left else ("RIGHT", "FULL"))
            preserve_probe = kind in (("RIGHT", "FULL") if build_left else ("LEFT", "FULL"))
            matched_build = set()

            def output(brow, prow):
                return brow + prow if build_left else prow + brow

            for probe_batch in probe.run():
                matched_probe = set()

                def candidates():
                    for j, row in enumerate(probe_batch):
                        matches = range(len(build_rows)) if lookup is None else probe_hash(lookup, row, pkeys)
                        for i in matches:
                            yield i, j

                for pairs in batches(candidates(), self.size):
                    joined = [output(build_rows[i], probe_batch[j]) for i, j in pairs]
                    values = self.evaluator(fields, joined).vector(condition)
                    for (i, j), row, value in zip(pairs, joined, values):
                        if truth(value) is True:
                            if preserve_build:
                                matched_build.add(i)
                            if preserve_probe:
                                matched_probe.add(j)
                            yield row
                if preserve_probe:
                    for j, row in enumerate(probe_batch):
                        if j not in matched_probe:
                            yield output((None,) * len(build.fields), row)
            if preserve_build:
                for i, row in enumerate(build_rows):
                    if i not in matched_build:
                        yield output(row, (None,) * len(probe.fields))

        rows_joined = merge_rows if method == "sort_merge" else probe_rows

        node = self._operator({"hash": "HashJoin", "sort_merge": "SortMergeJoin",
                               "nested_loop": "NestedLoopJoin"}[method], fields, rows, cost,
                              {"kind": kind, "condition": format_expr(condition),
                               "algorithm_costs": costs}, [left, right],
                              lambda: batches(rows_joined(), self.size))
        node.distinct = {**left.distinct, **right.distinct}
        return node

    def _project(self, child, expressions, fields):
        def produce():
            for batch in child.run():
                evaluator = self.evaluator(child.fields, batch)
                vectors = [evaluator.vector(expr) for expr in expressions]
                yield list(zip(*vectors))

        return self._operator("Project", fields, child.plan.estimated_rows, child.plan.estimated_rows * 0.03,
                              {"expressions": [format_expr(e) for e in expressions]}, [child], produce)

    def _aggregate(self, child, expressions, fields, group, having):
        aggregate_nodes = tuple(dict.fromkeys(node for expr in (*expressions, having)
                                              for node in walk(expr)
                                              if node.op in ("call", "distinct_call") and node.value in AGGREGATES))

        def new_group(row):
            return row, [AggregateState(expr) for expr in aggregate_nodes]

        def rows_grouped():
            groups = {}
            if not group:
                groups[()] = new_group(None)
            for batch in child.run():
                evaluator = self.evaluator(child.fields, batch)
                keys = list(zip(*(evaluator.vector(expr) for expr in group))) if group else [()] * len(batch)
                vectors = [[1] * len(batch) if expr.args == (Expr("star"),)
                           else evaluator.vector(expr.args[0]) for expr in aggregate_nodes]
                for i, (key, row) in enumerate(zip(keys, batch)):
                    if key not in groups or groups[key][0] is None:
                        groups[key] = new_group(row)
                    _, states = groups[key]
                    for state, vector in zip(states, vectors):
                        state.add(vector[i])
            for row, states in groups.values():
                evaluator = self.evaluator(child.fields, [] if row is None else [row])
                evaluator.completed_aggregates = {expr: state.result() for expr, state in zip(aggregate_nodes, states)}
                if having is None or truth(evaluator.group(having)) is True:
                    yield tuple(evaluator.group(expr) for expr in expressions)

        estimated = 1 if not group else min(child.plan.estimated_rows, max(1, child.plan.estimated_rows * 0.1))
        return self._operator("Aggregate", fields, estimated, child.plan.estimated_rows * 0.2,
                              {"group_by": [format_expr(e) for e in group],
                               "having": format_expr(having) if having else None},
                              [child], lambda: batches(rows_grouped(), self.size))

    def _distinct(self, child, width):
        def distinct_rows():
            seen = set()
            for row in child.rows():
                key = row[:width]
                if key not in seen:
                    seen.add(key)
                    yield row

        return self._operator("Distinct", child.fields, child.plan.estimated_rows * 0.7,
                              child.plan.estimated_rows * 0.1, {}, [child],
                              lambda: batches(distinct_rows(), self.size))

    def _sort(self, child, order):
        def sorted_rows():
            rows = list(child.rows())
            # Stable passes support mixed direction and consistently place NULL last.
            for position, descending in reversed(order):
                present = [row for row in rows if row[position] is not None]
                missing = [row for row in rows if row[position] is None]
                present.sort(key=lambda row: row[position], reverse=descending)
                rows = present + missing
            return rows

        n = child.plan.estimated_rows
        return self._operator("Sort", child.fields, n, n * 0.2, {"order": order}, [child],
                              lambda: batches(sorted_rows(), self.size))

    def _limit(self, child, limit, offset):
        if limit is None and not offset:
            return child
        n = max(0, child.plan.estimated_rows - offset)
        if limit is not None:
            n = min(n, limit)
        return self._operator("Limit", child.fields, n, 0, {"limit": limit, "offset": offset}, [child],
                              lambda: batches(islice(child.rows(), offset, None if limit is None else offset + limit),
                                              self.size))

    def _select(self, statement: Select, order: tuple[Order, ...] = (), goal: int | None = None):
        sources = ([statement.source] if statement.source else []) + [j.source for j in statement.joins]
        aliases = [s.name for s in sources]
        if len(aliases) != len(set(aliases)):
            raise QueryError("duplicate table alias")
        columns = {s.name: self.db.table(s.table).schema.names for s in sources}
        fields = tuple((s.name, c) for s in sources for c in columns[s.name])
        items = []
        for item in statement.items:
            if item.expr.op == "star":
                if item.alias:
                    raise QueryError("cannot alias '*'")
                matches = [f for f in fields if item.expr.value is None or f[0] == item.expr.value]
                if not matches:
                    raise QueryError("'*' requires a matching source table")
                items.extend(Item(Expr("column", value=f)) for f in matches)
            else:
                items.append(item)
        if not items:
            raise QueryError("SELECT requires at least one expression")
        labels = tuple(i.alias or (i.expr.value[1] if i.expr.op == "column" else format_expr(i.expr)) for i in items)
        exprs = tuple(self.expression(i.expr, fields, True) for i in items)
        where = self.expression(statement.where, fields)
        on = []
        available = tuple((statement.source.name, c) for c in columns[statement.source.name]) if sources else ()
        for join in statement.joins:
            available += tuple((join.source.name, c) for c in columns[join.source.name])
            on.append(self.expression(join.on, available))
        group = []
        for e in statement.group_by:
            if e.op == "literal" and type(e.value) is int:
                if not 1 <= e.value <= len(exprs):
                    raise QueryError("GROUP BY position is out of range")
                e = exprs[e.value - 1]
            elif (e.op == "column" and e.value[0] is None and e.value[1] in labels
                  and not any(f[1] == e.value[1] for f in fields)):
                if labels.count(e.value[1]) > 1:
                    raise QueryError(f"ambiguous GROUP BY alias {e.value[1]!r}")
                e = exprs[labels.index(e.value[1])]
            group.append(self.expression(e, fields))
        group = tuple(group)
        having = self.expression(statement.having, fields, True)
        order_exprs = []
        for ordering in order:
            expr = ordering.expr
            if expr.op == "literal" and type(expr.value) is int:
                if not 1 <= expr.value <= len(exprs):
                    raise QueryError("ORDER BY position is out of range")
                expr = exprs[expr.value - 1]
            elif expr.op == "column" and expr.value[0] is None and expr.value[1] in labels:
                if labels.count(expr.value[1]) > 1:
                    raise QueryError(f"ambiguous ORDER BY alias {expr.value[1]!r}")
                expr = exprs[labels.index(expr.value[1])]
            else:
                expr = self.expression(expr, fields, True)
            order_exprs.append(expr)
        aggregated = bool(group) or having is not None or any(has_aggregate(e) for e in (*exprs, *order_exprs))
        if aggregated:
            for e in (*exprs, *order_exprs, *((having,) if having else ())):
                if not grouped(e, group):
                    raise QueryError(f"ungrouped column in {format_expr(e)}")

        all_exprs = (*exprs, where, *on, *group, having, *order_exprs)
        if self.options.common_subexpressions:
            occurrences = Counter(node for expr in all_exprs for node in walk(expr)
                                  if node.op not in ("literal", "column", "star"))
            repeated = [format_expr(node) for node, count in occurrences.items() if count > 1]
            if repeated:
                self.decisions.append(f"shared expression vectors within batches: {repeated}")
        required = set().union(*(references(e) for e in all_exprs))
        prune = self.options.projection_pruning and not any(has_subquery(e) for e in all_exprs)
        outer_join = any(j.kind in ("LEFT", "RIGHT", "FULL") for j in statement.joins)
        reorder = self.options.join_reordering and not outer_join
        residual = [p for p in conjunction(where) if p != literal(True)]
        # All inner-join ON predicates have the same semantics as WHERE predicates.
        if not outer_join:
            residual += [p for expr in on for p in conjunction(expr) if p != literal(True)]
            on = [literal(True)] * len(on)
        base = {}
        for source in sources:
            mask = [c for c in columns[source.name] if not prune or (source.name, c) in required]
            self.decisions.append(f"{source.name}: column mask {mask}")
            local = []
            if (self.options.predicate_pushdown or len(sources) == 1) and not outer_join:
                local = [p for p in residual if references(p) and
                         {f[0] for f in references(p)} == {source.name} and not has_subquery(p)]
                residual = [p for p in residual if p not in local]
                if local:
                    self.decisions.append(f"{source.name}: pushed {format_expr(combine(local))}")
            # A safe top-down LIMIT hint avoids reading the entire plain table.
            scan_goal = goal if len(sources) == 1 and where is None and not aggregated and not order and not statement.distinct else None
            base[source.name] = self._scan(source, mask, local, scan_goal)
        if not sources:
            current = self._operator("Values", (), 1, 0, {}, [], lambda: iter([[()]]))
        elif reorder and len(sources) > 1:
            remaining = list(aliases)
            first = min(remaining, key=lambda alias: base[alias].plan.estimated_rows)
            remaining.remove(first)
            joined = {first}
            current = base[first]
            self.decisions.append(f"join order starts with {first} (estimated {current.plan.estimated_rows:.1f} rows)")
            while remaining:
                possibilities = []
                for alias in remaining:
                    available_aliases = joined | {alias}
                    applicable = [p for p in residual if not has_subquery(p)
                                  and len({f[0] for f in references(p)}) > 1
                                  and {f[0] for f in references(p)} <= available_aliases]
                    condition = combine(applicable) or literal(True)
                    keys = equijoin_keys(condition, current.fields, base[alias].fields)
                    _, estimate, cost, _ = join_cost(current, base[alias], keys, self.options.join_algorithm)
                    possibilities.append((estimate + cost + base[alias].plan.estimated_cost, alias, applicable, condition))
                _, alias, applicable, condition = min(possibilities, key=lambda p: p[0])
                current = self._join(current, base[alias], condition, "INNER")
                joined.add(alias)
                remaining.remove(alias)
                residual = [p for p in residual if p not in applicable]
                self.decisions.append(f"join order adds {alias}")
        else:
            current = base[aliases[0]]
            for join, condition in zip(statement.joins, on):
                if not outer_join:
                    available_aliases = {f[0] for f in current.fields} | {join.source.name}
                    applicable = [p for p in residual if not has_subquery(p)
                                  and len({f[0] for f in references(p)}) > 1
                                  and {f[0] for f in references(p)} <= available_aliases]
                    condition = combine([condition, *applicable])
                    residual = [p for p in residual if p not in applicable]
                current = self._join(current, base[join.source.name], condition, join.kind)
        current = self._filter(current, combine(residual))
        output_fields = tuple((None, name) for name in labels)
        all_output = list(exprs)
        order_positions = []
        for expr, ordering in zip(order_exprs, order):
            if expr not in all_output:
                if statement.distinct:
                    raise QueryError("ORDER BY expressions must appear in a DISTINCT select list")
                all_output.append(expr)
            order_positions.append((all_output.index(expr), ordering.descending))
        output_fields += tuple((None, f"_sort_{i}") for i in range(len(all_output) - len(exprs)))
        if aggregated:
            current = self._aggregate(current, all_output, output_fields, group, having)
        else:
            current = self._project(current, all_output, output_fields)
        if statement.distinct:
            current = self._distinct(current, len(labels))
        if order_positions:
            current = self._sort(current, order_positions)
        if len(all_output) > len(labels):
            child = current

            def trim():
                for batch in child.run():
                    yield [row[:len(labels)] for row in batch]

            current = self._operator("Trim", output_fields[:len(labels)], child.plan.estimated_rows,
                                     0, {}, [child], trim)
        return current, labels

    def compile(self, query: Query):
        if (query.limit is not None and (type(query.limit) is not int or query.limit < 0)
                or type(query.offset) is not int or query.offset < 0):
            raise QueryError("limit and offset must be nonnegative integers")
        goal = None if query.limit is None or query.unions else query.limit + query.offset
        current, labels = self._select(query.select, () if query.unions else query.order_by, goal)
        for all_rows, select in query.unions:
            left = current
            right, right_labels = self._select(select)
            if len(labels) != len(right_labels):
                raise QueryError("UNION branches must return the same number of columns")

            def union_rows(left=left, right=right):
                yield from left.rows()
                yield from right.rows()

            current = self._operator("UnionAll", left.fields,
                                     left.plan.estimated_rows + right.plan.estimated_rows, 0, {},
                                     [left, right], lambda f=union_rows: batches(f(), self.size))
            if not all_rows:
                current = self._distinct(current, len(labels))
        if query.unions and query.order_by:
            order = []
            for item in query.order_by:
                expr = item.expr
                if expr.op == "literal" and type(expr.value) is int and 1 <= expr.value <= len(labels):
                    position = expr.value - 1
                elif expr.op == "column" and labels.count(expr.value[1]) == 1:
                    position = labels.index(expr.value[1])
                else:
                    raise QueryError("UNION ORDER BY must reference a result name or position")
                order.append((position, item.descending))
            current = self._sort(current, order)
        current = self._limit(current, query.limit, query.offset)
        return current, labels

    def explain(self, query: Query) -> QueryPlan:
        op, _ = self.compile(query)
        return QueryPlan(op.plan, self.options, self.decisions)

    def execute(self, query: Query) -> QueryResult:
        before = self.db.stats()
        start, cpu = time.perf_counter(), time.process_time()
        op, labels = self.compile(query)
        rows = list(op.rows())
        elapsed, cpu_elapsed = time.perf_counter() - start, time.process_time() - cpu
        after = self.db.stats()
        metrics = {"wall_seconds": elapsed, "cpu_seconds": cpu_elapsed,
                   "vector_calls": self.eval_stats.vector_calls, "cse_hits": self.eval_stats.cache_hits,
                   "intermediate_rows": sum(n.actual_rows for n in op.plan.walk()),
                   "operator_batches": sum(n.batches for n in op.plan.walk())}
        for category in ("pool", "disk"):
            metrics[category] = {k: v - before[category][k] for k, v in after[category].items()
                                 if k in before[category] and isinstance(v, int)}
        plan = QueryPlan(op.plan, self.options, self.decisions, True, metrics)
        return QueryResult(labels, rows, len(rows), plan)
