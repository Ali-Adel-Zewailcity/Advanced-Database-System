from decimal import Decimal

import pytest

from coredb import ParameterError, QuerySyntaxError, parse
from coredb.query.ast import Insert, Query


def test_pratt_precedence_and_locations():
    tree = parse("SELECT 1 + 2 * 3, NOT (1 = 2) OR FALSE")
    assert isinstance(tree, Query)
    arithmetic, logical = [item.expr for item in tree.select.items]
    assert arithmetic.op == "+" and arithmetic.args[1].op == "*"
    assert logical.op == "OR" and logical.args[0].op == "NOT"
    with pytest.raises(QuerySyntaxError) as err:
        parse("SELECT id\nWHERE @")
    assert (err.value.line, err.value.column) == (2, 7)
    with pytest.raises(QuerySyntaxError):
        parse("select id FROM things")
    with pytest.raises(QuerySyntaxError):
        parse("SELECT 'unterminated")
    with pytest.raises(QuerySyntaxError):
        parse("SELECT 1; DELETE FROM things")


def test_parameters_are_literal_tokens():
    attack = "x'); DROP TABLE products; --"
    statement = parse("INSERT INTO products VALUES (:name, :price)", {"name": attack, "price": Decimal("1.20")})
    assert isinstance(statement, Insert)
    assert statement.rows[0][0].value == attack
    assert statement.rows[0][1].value == Decimal("1.20")
    assert parse("SELECT '?', :x, :x", {"x": 2}).select.items[1].expr.value == 2
    for params in ((), (1, 2), {"wrong": 1}, "text"):
        with pytest.raises(ParameterError):
            parse("SELECT ?", params)
    with pytest.raises(ParameterError):
        parse("SELECT :x", {"x": 1, "y": 2})
    with pytest.raises(ParameterError):
        parse("SELECT ?", [object()])


def test_quoted_identifiers_comments_and_case():
    query = parse('/* begin */ SELECT "FROM", "MixedCase" FROM "order" -- end')
    assert query.select.source.table == "order"
    assert query.select.items[0].expr.value == (None, "FROM")
    assert query.select.items[1].expr.value == (None, "MixedCase")
