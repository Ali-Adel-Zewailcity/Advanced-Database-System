"""SQL tokens with exact locations. Bound values never enter this lexer."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

from ..errors import QuerySyntaxError


KEYWORDS = frozenset("""
SELECT FROM WHERE JOIN INNER LEFT RIGHT FULL OUTER CROSS ON GROUP BY HAVING ORDER ASC DESC
UNION ALL SET INTO VALUES LIMIT OFFSET DISTINCT AS INSERT UPDATE DELETE CREATE ALTER DROP
TRUNCATE TABLE INDEX PRIMARY KEY FOREIGN REFERENCES UNIQUE ADD COLUMN USING LAYOUT
AND OR NOT LIKE IN BETWEEN IS NULL EXISTS TRUE FALSE
SUM COUNT AVG MIN MAX LENGTH CONCAT ROUND CEIL ABS MOD NOW UPPER LOWER
INTEGER INT BIGINT FLOAT DOUBLE REAL BOOLEAN BOOL DECIMAL NUMERIC TIMESTAMP TIMESTAMPTZ
VARCHAR TEXT BYTES BLOB STRING DATE INTERVAL DAY MONTH YEAR
""".split())

_NUMBER = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


@dataclass(frozen=True)
class Token:
    kind: str
    value: object
    line: int
    column: int


def tokenize(sql: str) -> list[Token]:
    tokens = []
    i, line, col = 0, 1, 1
    while i < len(sql):
        start, start_line, start_col = i, line, col
        ch = sql[i]
        kind, value = None, None
        if ch.isspace():
            i += 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            i = len(sql) if end < 0 else end
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            if end < 0:
                raise QuerySyntaxError("unterminated comment", line, col)
            i = end + 2
        elif ch in ("'", '"'):
            i += 1
            parts = []
            while i < len(sql):
                if sql[i] == ch:
                    i += 1
                    if i < len(sql) and sql[i] == ch:
                        parts.append(ch)
                        i += 1
                        continue
                    break
                parts.append(sql[i])
                i += 1
            else:
                raise QuerySyntaxError("unterminated quoted value", line, col)
            kind, value = ("LITERAL" if ch == "'" else "IDENT"), "".join(parts)
        elif ch == "?":
            kind, value, i = "PARAM", None, i + 1
        elif ch == ":":
            m = _NAME.match(sql, i + 1)
            if not m:
                raise QuerySyntaxError("expected parameter name after ':'", line, col)
            kind, value, i = "PARAM", m.group(), m.end()
        elif (m := _NUMBER.match(sql, i)):
            raw = m.group()
            try:
                value = Decimal(raw) if any(c in raw for c in ".eE") else int(raw)
            except (InvalidOperation, ValueError):
                raise QuerySyntaxError("invalid numeric literal", line, col) from None
            kind, i = "LITERAL", m.end()
        elif (m := _NAME.match(sql, i)):
            value, i = m.group(), m.end()
            if value.upper() in KEYWORDS:
                if value != value.upper():
                    raise QuerySyntaxError(f"reserved keyword {value!r} must be uppercase or quoted", line, col)
                kind = value
            else:
                kind = "IDENT"
        elif sql[i:i + 2] in ("!=", "<>", "<=", ">="):
            kind, value, i = sql[i:i + 2], sql[i:i + 2], i + 2
        elif ch in "(),.;+-*/%=<>":
            kind, value, i = ch, ch, i + 1
        else:
            raise QuerySyntaxError(f"unexpected character {ch!r}", line, col)
        if kind:
            tokens.append(Token(kind, value, start_line, start_col))
        consumed = sql[start:i]
        if "\n" in consumed:
            line += consumed.count("\n")
            col = len(consumed.rsplit("\n", 1)[1]) + 1
        else:
            col += len(consumed)
    tokens.append(Token("EOF", None, line, col))
    return tokens
