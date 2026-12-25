"""What a statement can make a server BUILD before it runs anything (``cogno_mcp.door.db_tools``).

A server writes some of what it reads more than once, and no clock is looked at while it does. The door
counts those copies before it sends the statement (``_Reader.written_out``). Here random statements are
made as TREES, by the grammar of PostgreSQL, and a small expander says over the tree, and not over the
text, how much a server would write, and how much it would hold of the values it makes when each number is as
long as one can be. The count of the door is never below either.
"""

from __future__ import annotations

import itertools
import math
import random
import re
from typing import NamedTuple

import pytest

from cogno_mcp.door import QueryLimits, QueryRefused, ReadableTable, db_tools
from cogno_mcp.door.db_tools import scoped_query
from tests.unit.test_door_db_tools import TABLES, asked, refusal

#: A host's limits, wide enough for the length to be what bounds a random statement.
WIDE = QueryLimits(timeout_ms=10_000, max_rows=200, max_bytes=80_000, max_cell_chars=2_000,
                   max_statement_chars=8_000, max_concurrent=2, max_nesting=100, max_terms=10_000)

# ───────────────────────────── the reference: a statement as a tree ─────────────────────────────

#: How tightly PostgreSQL binds, from its grammar.
OR, AND, NOT, IS, COMPARE, IN, ADD, TIMES, MINUS, CAST, VALUE = range(11)


class Piece(NamedTuple):
    """An expression, and what a server makes of it. Sizes are the characters of its values."""

    text: str
    binds: int                  #: its outermost operator
    left: int                   #: the loosest operator that is open on its left edge
    shut: bool                  #: it ends by itself, so whatever follows takes the whole of it
    size: int                   #: with every copy written out
    made: int                   #: …and with what the planner writes again of each query
    held: int = 0               #: the BYTES of the values it makes for one row, held until the row ends
    cells: int = 0              #: how many copies of a value of a table its queries keep of one row


class Query(NamedTuple):
    """A SELECT: as above, and how many columns it gives."""

    text: str
    size: int
    made: int
    held: int
    cells: int
    columns: int


#: The longest number PostgreSQL has: 131,072 digits before the point and 16,383 after, four of them in two bytes;
#: and that number as a text.
NUMBER, TEXT = (131_072 + 16_383) // 2 + 8, 131_072 + 16_383 + 5
#: Where nothing is made a number, the longest is one the agent writes, forty digits and an exponent of forty…
WRITTEN = 80
#: What a server keeps of one character of a statement, and of one of what is counted here.
A_CHARACTER, MOST_BYTES = 133, 1_300
#: What each call holds. A sum keeps four bytes for four digits, once for each sign, and then there is its result.
CALLS = {"coalesce": 0, "greatest": 0, "nullif": 0, "round": NUMBER, "abs": NUMBER, "max": TEXT, "lower": TEXT,
         "sum": 5 * NUMBER, "count": 0}
#: A row of the answer is kept by each step of ours (the rows, their sizes, their order), and is written as a text
#: twice, each time in a buffer that doubles: once to be measured, and once to be sent.
ANSWER = 10 * TEXT
#: What a table holds: a value of an ordinary size, in bytes. The bound is for these, and for no longer ones…
CELL = 2_048
#: …and how many copies there are of one, in a row: in each table and each side of a join; in each window, which stores
#: the row and keeps those it goes over; and in the answer.
A_STEP, A_WINDOW, AN_ANSWER = 2, 6, 16
#: What the door counts for each of the first two, at the least.
A_COPY = 4
#: What the door says it lets through, for ONE row, in bytes: an estimate, by the numbers above.
BOUND = db_tools._MAX_WRITTEN_OUT * MOST_BYTES


def bytes_of(made, held, long, products, cells=0):
    """All that a server keeps for a statement. Each product of another doubles the digits."""
    return made * A_CHARACTER + cells * CELL + (held if long else held * min(WRITTEN * 2 ** products, TEXT) // TEXT)


def value(text, size=None, held=0):
    return Piece(text, VALUE, VALUE, True, size or len(text), size or len(text), held)


def inside(text, *parts, binds=VALUE, left=VALUE, shut=True, held=0):
    return Piece(text, binds, left, shut, sum(each.size for each in parts), sum(each.made for each in parts),
                 held + sum(each.held for each in parts), sum(each.cells for each in parts))


def on_the_left(piece, binds):
    """``piece`` before an operator, with parentheses only where the grammar would read something else."""
    return piece if piece.shut or piece.binds >= binds else in_parentheses(piece)


def on_the_right(piece, binds):
    return piece if piece.left > binds else in_parentheses(piece)


def in_parentheses(piece):
    return inside(f"({piece.text})", piece)


def times(piece, copies):
    return piece._replace(size=piece.size * copies, made=piece.made * copies, held=piece.held * copies,
                          cells=piece.cells * copies)


class Writer:
    """Random statements of the accepted grammar, of up to ``room`` characters or so."""

    def __init__(self, rng):
        self.rng, self.named, self.merged = rng, 0, 0
        self.tables = {"orders": 5, "buyers": 2}        #: the columns of each, and of each WITH
        self.around: "list[tuple[str, int]]" = []       #: the aliases of the queries around
        self.withs: "set[str]" = set()

    def atom(self):
        text = self.rng.choice(("id", "id", "1", "o.id", "'a'", "total", "null", "true", "77", "'abc def'",
                                "current_date", "note", "'" + "x" * self.rng.randint(1, 60) + "'"))
        # a column that FULL JOINs merged is one of each table: COALESCE(COALESCE(a.id, b.id), c.id)
        return value(text, 2 * (1 + self.merged) if text == "id" else None)

    def some(self, room, item, most=2000):
        """A list of about ``room`` characters, with a few items or with many small ones."""
        few = self.rng.random() < .5
        out, left = [], room
        for _ in range(self.rng.randint(1, 3) if few else most):
            out.append(item(room // 3 if few else self.rng.randint(1, 6)))
            left -= len(out[-1].text) + 1
            if left <= 0:
                break
        return out

    def expression(self, room, levels=9):
        if room < 6 or not levels:
            return self.atom()
        kinds = [self.infix, self.infix, self.copied, self.copied, self.copied, self.rows, self.between,
                 self.between, self.is_null, self.is_null, self.negated, self.case, self.call, self.call, self.cast,
                 self.cast, self.sum_of_many, self.query, self.in_query, self.exists, self.like, self.to_char]
        return self.rng.choice(kinds)(room - 4, levels - 1)

    def infix(self, room, levels):
        sign, binds = self.rng.choice((("or", OR), ("and", AND), ("is distinct from", IS), ("=", COMPARE),
                                       ("<", COMPARE), ("+", ADD), ("-", ADD), ("*", TIMES), ("/", TIMES)))
        left = self.expression(room // 2, levels)
        # one comparison does not follow another
        left = in_parentheses(left) if binds in (IS, COMPARE) and left.binds == binds and not left.shut else left
        left, right = on_the_left(left, binds), on_the_right(self.expression(room // 2, levels), binds)
        return inside(f"{left.text} {sign} {right.text}", left, right, binds=binds, left=min(binds, left.left),
                      shut=False, held=NUMBER * (sign in "+-*/"))

    def sum_of_many(self, room, levels):
        parts = self.some(room, lambda _: self.atom())
        return inside(" + ".join(each.text for each in parts), *parts, binds=ADD, left=ADD, shut=len(parts) == 1,
                      held=NUMBER * (len(parts) - 1))

    def like(self, room, levels):
        left = on_the_left(self.expression(room, levels), ADD)
        word = self.rng.choice(("like", "ilike", "not ilike"))
        return inside(f"{left.text} {word} 'a%'", left, value("'a%'"), binds=IN, left=min(IN, left.left),
                      held=TEXT * ("ilike" in word))

    def to_char(self, room, levels):
        operand = self.expression(room, levels)
        return inside(f"to_char({operand.text}, 'FM999.99')", operand, held=NUMBER + TEXT)

    def _in(self, left, room, item):
        left = on_the_left(left, ADD)
        items = self.some(room, item)
        word = self.rng.choice(("in", "in", "not in"))
        return inside(f"{left.text} {word} ({', '.join(each.text for each in items)})",
                      times(left, len(items)), *items, binds=IN, left=min(IN, left.left))

    def copied(self, room, levels):
        return self._in(self.expression(room // 3, levels), room * 2 // 3,
                        lambda room: self.expression(room, levels))

    def rows(self, room, levels):
        def row(room):
            return in_parentheses(inside(*pair(self.expression(room // 2, levels), self.atom())))

        def pair(one, two):
            return f"{one.text}, {two.text}", one, two
        return self._in(row(room // 3), room * 2 // 3, row)

    def between(self, room, levels):
        left = on_the_left(self.expression(room // 2, levels), ADD)
        low, high = (on_the_right(self.expression(room // 4, levels), IN) for _ in range(2))
        return inside(f"{left.text} between {low.text} and {high.text}", times(left, 2), low, high,
                      binds=IN, left=min(IN, left.left), shut=False)

    def is_null(self, room, levels):
        operand = on_the_left(self.expression(room, levels), COMPARE)
        return inside(f"{operand.text} is {self.rng.choice(('null', 'not null', 'true'))}", operand, value("-"),
                      binds=IS, left=min(IS, operand.left))

    def negated(self, room, levels):
        word, binds = self.rng.choice((("not", NOT), ("-", MINUS)))
        operand = on_the_right(self.expression(room, levels), binds)
        return inside(f"{word} {operand.text}", operand, binds=binds, left=binds, shut=False,
                      held=NUMBER * (word == "-"))

    def case(self, room, levels):
        base, other = self.expression(room // 5, levels), self.expression(room // 5, levels)
        whens = self.some(room // 2, lambda room: self.expression(room, levels))
        text = " ".join(f"when {each.text} then 1" for each in whens) + f" else {other.text} end"
        if self.rng.random() < .5:
            return inside(f"case {text}", *whens, other)
        written = times(base, len(whens))._replace(held=base.held)      # written in each, and worked out once
        return inside(f"case {base.text} {text}", written, *whens, other)

    def call(self, room, levels):
        name = self.rng.choice(sorted(CALLS))
        parts = [self.expression(room // 2, levels) for _ in range(self.rng.randint(1, 2))]
        return inside(f"{name}({', '.join(each.text for each in parts)})", *parts, held=CALLS[name])

    def cast(self, room, levels):
        """From or to a text, a number is written as one for the way, and as another; and a text is then cut."""
        operand = self.expression(room, levels)
        to, held = self.rng.choice((("int", 0), ("int", 0), ("text", 3 * TEXT), ("numeric", TEXT + NUMBER),
                                    ("numeric (9, 2)", TEXT + 2 * NUMBER)))
        if self.rng.random() < .3:
            return inside(f"cast({operand.text} as {to})", operand, held=held)
        operand = on_the_left(operand, CAST)
        return inside(f"{operand.text}::{to}", operand, binds=CAST, left=min(CAST, operand.left), held=held)

    def query(self, room, levels):
        text, size, made, held, cells, _ = self.select(room, levels)
        return Piece(f"({text})", VALUE, VALUE, True, size, made + size, held, cells)       # it is copied to be planned

    def exists(self, room, levels):
        text, size, made, held, cells, _ = self.select(room, levels)
        return Piece(f"exists ({text})", VALUE, VALUE, True, size, size + 2 * made, held, cells)    # and planned in two ways

    def in_query(self, room, levels):
        left, query = on_the_left(self.expression(room // 2, levels), ADD), self.query(room // 2, levels)
        return inside(f"{left.text} in {query.text}", left, query, binds=IN, left=min(IN, left.left))

    def alias(self):
        self.named += 1
        return f"s{self.named}"

    def source(self, room, levels):
        """One table of a FROM: its text, its alias, its columns, the size of the query it may be, what that
        holds, how many of its columns a query gives, and the copies in it."""
        name = self.alias()
        if room > 40 and levels and self.rng.random() < .4:
            text, size, made, held, cells, columns = self.select(room, levels - 1)
            return f"({text}) {self.rng.choice(('', 'as '))}{name}", name, columns, size, made + size, held, columns, cells
        if self.rng.random() < .1:
            return f"{self.rng.choice(('current_date', 'current_timestamp'))} {name}", name, 1, 0, 0, 0, 0, 0
        table = self.rng.choice(sorted(self.tables))
        return f"{table} {name}", name, self.tables[table], 0, 0, 0, self.tables[table] * (table in self.withs), 0

    def tables_of(self, room, levels):
        """A FROM: every table is written with its columns, and every JOIN with those of both its sides."""
        many = self.rng.choice((1, 1, 2, 3, room // 30 + 1))
        sources = [self.source(room // many, levels) for _ in range(many)]
        text, _, width, size, made, held, given, cells = sources[0]
        written, full = width, self.rng.random() < .2
        for each in sources[1:]:
            sign = " full join {} using (id)" if full else self.rng.choice((
                ", {}", " cross join {}", " join {} on true", " left outer join {} using (id)"))
            text = text + sign.format(each[0])
            width += each[2]
            written += each[2] + (0 if sign.startswith(",") else width)
            size, made, given, cells = size + each[3], made + each[4], given + each[6], cells + each[7]
            held += each[5] + given * TEXT                  # one side of a join is kept, or sorted
        if self.rng.random() < .2 and many > 1 and "," not in text:      # around one table they are no SQL
            text = f"({text})"
        return (text, [each[1:3] for each in sources], width, size + written, made + written, held, given,
                full * (many - 1), cells + written * A_STEP)

    def select(self, room, levels):
        """A query, its size, what is made of it, and how many columns it gives."""
        tables, before, size, made, held, cells = dict(self.tables), "", 0, 0, 0, 0
        if room > 100 and levels and self.rng.random() < .3:
            for _ in range(self.rng.randint(1, 4)):
                room = room * 2 // 3
                text, its_size, its_made, its_held, its_cells, columns = self.select(room // 2, levels - 1)
                name = self.alias()
                before += f"{', ' if before else 'with '}{name} as ({text})"
                self.tables[name] = columns
                self.withs.add(name)
                size, made, held, cells = size + its_size, made + its_made + its_size, held + its_held, cells + its_cells
        source, aliases, width, its_size, its_made, its_held, given, merged, its_cells = self.tables_of(
            room // 3, levels - 1 if levels else 0)
        size, made, held, cells = size + its_size, made + its_made, held + its_held, cells + its_cells
        outer, self.merged = self.merged, merged
        self.around.append(self.rng.choice(aliases))
        items, columns = [self.expression(room // 3, levels)], 1
        for _ in range(self.rng.choice((0, 0, 1, 2))):
            star, stands_for = self.rng.choice([("*", width), *aliases, *self.around])
            items.append(value(star if star == "*" else f"{star}.*", max(stands_for, 1)))
            columns += stands_for
        windows = self.rng.choice((0, 0, 0, 1, 5))
        items += [value(f"count(*) over (order by id + {at})", 2, held=NUMBER) for at in range(windows)]
        columns += windows
        # with what each window sorts by
        held += (columns + 1 + given + windows) * (NUMBER * A_WINDOW * windows if windows else TEXT)
        cells += (columns + 1) * A_WINDOW * windows
        items.append(value("1", max(columns * windows, 1)))         # each window hands on all the columns
        self.rng.shuffle(items)
        parts, where = [*items, self.expression(room // 3, levels)], self.rng.random() < .7
        text = f"{before} select {', '.join(each.text for each in items)} from {source} "
        text += f"where {parts[-1].text}" if where else f"union all select {parts[-1].text} from buyers {self.alias()}"
        keys = self.rng.choice((0, 0, 0, 1, 1, 6)) if where else 0
        if keys:
            by = self.rng.choice(("group by", "order by"))
            text += f" {by} {', '.join(f'id + {at}' for at in range(keys))}"
            held += keys * (NUMBER + TEXT)
        self.around.pop()
        self.tables, self.merged = tables, outer
        return Query(text.strip(), size + sum(each.size for each in parts), made + sum(each.made for each in parts),
                     held + sum(each.held for each in parts), cells + sum(each.cells for each in parts),
                     min(columns + 1, db_tools._MOST_COLUMNS))


def statement(rng):
    """One, what the door has to count of it at the least, the bytes a server keeps for all of it, and those of a row of
    the answer whose values are the table's, besides. Half are short, and one in four is as long as it may be."""
    text, _, made, held, cells, columns = Writer(rng).select(rng.choice((60, 200, 900, 7000)), 9)
    products = text.count(" * ") + text.count(" / ")
    return (text, made + cells * A_COPY, bytes_of(made, held + columns * ANSWER, "numeric" in text, products, cells),
            columns * AN_ANSWER * CELL)


def counted(sql, bounds=WIDE):
    """What the door counts, and the code of its refusal."""
    reader = db_tools._Reader(TABLES, bounds)
    try:
        reader.read(db_tools._tokens(sql, bounds))
    except QueryRefused as refused:
        return reader.written_out, refused.code
    return reader.written_out, None


def campaign(seed, how_many):
    """How many were let through, refused for their size, and built more than is allowed; and the
    closest the count of the door came to what a server builds."""
    rng, passed, refused, large, closest = random.Random(seed), 0, 0, 0, math.inf
    for _ in range(how_many):
        sql, made, held, answer = statement(rng)
        size, code = counted(sql)
        if code == "too_long":
            continue
        assert code in (None, "too_many"), (code, sql[:300])
        assert size >= made and size * MOST_BYTES >= held, sql[:600]
        assert code or held + answer <= BOUND, (held + answer, sql[:600])
        closest = min(closest, size / made)
        large += made > db_tools._MAX_WRITTEN_OUT
        refused += code is not None
        passed += code is None
        assert (code is None) == (size <= db_tools._MAX_WRITTEN_OUT)
    return passed, refused, large, closest


def test_what_a_server_builds_is_never_more_than_the_door_counted(monkeypatch):
    """With no bound on how deep the copies are, so that the count alone is what refuses."""
    monkeypatch.setattr(db_tools, "_MAX_COPIED", 1000)
    monkeypatch.setattr(db_tools, "_MAX_EXISTS", 1000)
    monkeypatch.setattr(db_tools, "_MAX_JOINS", 10_000)
    monkeypatch.setattr(db_tools, "_MAX_CONDITIONS", 10_000)
    passed, refused, large, closest = campaign(20310102, 1800)
    assert passed > 700 and refused >= large > 20, "both sides of the bound were looked at"
    assert closest < 2, "the count is near what is built and no blind ceiling"


#: A long number, out of a table: eight characters in the middle of a hash.
LONG = "with w as (select substr(note, 3, 8)::numeric x from orders) "


def some(rng, most):
    """A number between 1 and ``most``, as often in the units as in the thousands."""
    return max(1, int(math.exp(rng.uniform(0, math.log(most)))))


def shape(rng):
    """One of the shapes that build most, of a random size: its kind, its text, the bytes of it, and the code it has
    to have, if it is one that no size lets through."""
    kind = rng.choice(("signs", "columns", "zeros", "texts", "steps", "calls", "windows", "keys", "products", "copied query", "joins", "dates",
                       "the table's values", "nots", "not not", "a number in quotes", "a row as a text", "a text", "a format"))
    many, times_ = some(rng, 1200), some(rng, 300)
    copies = ", ".join(["(1, 1)"] * times_)
    if kind == "signs":
        sign, held = rng.choice((("- ", NUMBER), ("+ ", NUMBER), ("1 + ", NUMBER), ("1 - ", NUMBER)))
        copied = rng.choice((f"({sign * many}x, 1) in ({copies})", f"({sign * many}x) between 1 and 2"))
        times_ = times_ if "in (" in copied else 2
        return kind, f"{LONG}select {copied} from w", many * times_ * held + ANSWER, None
    if kind == "columns":
        sql = rng.choice(("select {} from w", "select {} from w order by 1", "select 1, {} from w a", "select {} from w limit 9"))
        return kind, LONG + sql.format(", ".join(["x"] * many)), many * (TEXT + ANSWER), None
    if kind == "zeros":
        digits = some(rng, 16_383)
        return (kind, f"with w as (select round(id, {digits}) x from orders) select {', '.join(['x'] * many)} from w",
                many * 3 * digits, None)
    if kind == "texts":
        letters, text, longer = rng.randint(1, 2000), *rng.choice((("'{}'", 1), ("to_char(now(), '{}')", 7)))
        return (kind, f"with w as (select {text.format('J' * letters)} x from orders) select {', '.join(['x'] * many)} from w",
                many * 5 * letters * longer, None)
    if kind == "steps":
        steps = some(rng, 30)
        sql = f"select {', '.join(['x'] * many)} from w"
        if rng.random() < .5:
            for at in range(steps):
                sql = f"select {'*' if rng.random() < .8 else 's.*'} from ({sql}) s"
        else:
            withs = [f"w{at} as (select * from {f'w{at - 1}' if at else 'v'})" for at in range(steps)]
            sql = f"with v as ({LONG}{sql}), {', '.join(withs)} select 1 from w{steps - 1}"
        return kind, (sql if "with v" in sql else LONG + sql), many * steps * TEXT, None
    if kind == "calls":
        what, held = rng.choice((("sum(x order by {})", 5 * NUMBER), ("max(x::text order by {})", 4 * TEXT), ("round(x, {})", NUMBER),
                                 ("lower(x::text) <> '{}'", 4 * TEXT), ("x::text ilike '{}'", 4 * TEXT), ("abs(x + {})", 2 * NUMBER),
                                 ("x::text::numeric + {}", 4 * TEXT + 2 * NUMBER), ("to_char(x, '{}')", NUMBER + TEXT),
                                 ("cast(x as numeric(9, {}))", NUMBER), ("substr(x::text, {})", 4 * TEXT)))
        return (kind, f"{LONG}select {' = '.join(what.format(at) for at in range(many))} from w", many * held + ANSWER, None)
    if kind == "windows":
        by = rng.choice(("order", "partition"))
        said = " = ".join(f"count(*) over ({by} by x + {at})" for at in range(many))
        return kind, f"{LONG}select {said} from w", many * NUMBER + many * many * NUMBER * A_WINDOW, None
    if kind == "the table's values":
        sql, cells = f"select id, {', '.join(['note'] * many)} from orders", many * AN_ANSWER
        for _ in range(rng.choice((0, some(rng, 40)))):
            windows = rng.choice((0, 0, some(rng, 60)))
            over = "".join(f", count(*) over (order by s.id + {at}) c{at}" for at in range(windows))
            sql, cells = f"select s.*{over} from ({sql}) s", cells + many * (A_STEP + A_WINDOW * windows)
        return kind, sql, cells * CELL, None
    if kind == "keys":
        sql = rng.choice(("select 1 from w order by {}", "select 1 from w group by {}", "select distinct on ({}) 1 from w",
                          "select 1 from w group by ({})", "select sum(id order by {}) from w"))
        return kind, LONG + sql.format(", ".join(f"x + {at}" for at in range(many))), many * 2 * NUMBER, None
    if kind == "products":
        steps = some(rng, 30)
        withs = [f"w{at + 1} as (select x * x x from w{at})" for at in range(steps)]
        sql = f"with w0 as (select {'9' * 40} x from orders), {', '.join(withs)} select {', '.join(['x'] * many)} from w{steps}"
        return kind, sql, bytes_of(0, many * (TEXT + ANSWER), False, steps), None
    if kind == "copied query":
        inner = f"(select count({', '.join(['x'] * 1)}) from w group by {', '.join(['x'] * many)})"
        return kind, f"{LONG}select ({inner}, 1) in ({copies}) from w", many * times_ * NUMBER, None
    if kind == "joins":
        joins, sign = some(rng, 60), rng.choice(("left join", "right join"))
        on = " or ".join(["b0.id = b1.id"] * some(rng, 900))
        length = len(on.replace(" ", ""))
        return kind, nested_joins(joins, on, sign), joins * (joins + 1) // 2 * length * 2 * A_CHARACTER, None
    if kind == "dates":
        return kind, f"select * from orders{', current_date a' * many}", many * many * 100, None
    if kind == "nots":
        nots = some(rng, 100)
        return kind, f"select {'not (' * nots}{'id = 1 or ' * many}true{')' * nots} from orders", nots * many * 150, None
    if kind == "not not":
        return kind, f"select {'not ' * (many + 1)}({'id = 1 or ' * times_}true) from orders", 0, "conditions"
    if kind == "a number in quotes":
        number = f"'{rng.choice(('1', '.5', '7.'))}{rng.choice('eE')}{rng.choice(('', '+', '-'))}{rng.randint(41, 131000)}'"
        x = rng.choice((f"{number}::numeric + 1", f"cast({number} as numeric)", f"total + {number}", f"coalesce(total, {number})"))
        return kind, f"with w as (select {x} x from orders) select ({'- ' * many}x, 1) in ({copies}) from w", 0, "number"
    if kind == "a row as a text":
        row = f"({', '.join(['x'] * (many + 1))})"
        return kind, LONG + rng.choice(("select {}::text from w", "select cast({} as text) from w", "select count({}) from w",
                                        "select 1 from w order by {}")).format(row), 0, "row"
    if kind == "a text":
        return kind, f"select '{'x' * (2000 + many)}' from orders", 0, "text"
    return kind, f"select to_char({rng.choice(('id', 'now()'))}, x::text) from orders", 0, "pattern"


def shapes(seed, how_many):
    """The largest that is let through of each kind, in bytes; and how many were, and were not."""
    rng, bounds = random.Random(seed), QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000})
    largest, passed, refused = {}, {}, {}
    for _ in range(how_many):
        kind, sql, held, code = shape(rng)
        size, said = counted(sql, bounds)
        if said == "too_long":
            continue
        assert code is None or said == code, (kind, said, sql[:300])
        if said is None:
            assert held <= BOUND, (kind, size, held, sql[:300])
            assert size * MOST_BYTES >= held or kind == "the table's values", (kind, size, held, sql[:300])
            largest[kind] = max(held, largest.get(kind, 0))
        for each, those in ((said is None, passed), (said is not None, refused)):
            those[kind] = those.get(kind, 0) + each
    return largest, passed, refused


def test_the_shapes_that_build_most_are_bounded_by_what_the_door_counts():
    largest, passed, refused = shapes(20310102, 1500)
    assert BOUND == 130_000_000 and max(largest.values()) > 90_000_000, "an estimate, for one row"
    for kind in passed:
        assert refused[kind] and bool(passed[kind]) is (kind in largest), kind
    never = {"not not", "a number in quotes", "a row as a text", "a text", "a format"}
    assert set(passed) - set(largest) == never and all(passed[kind] > 5 for kind in largest)


# ───────────────────────────── EXISTS, which is planned twice ─────────────────────────────

def nested_exists(levels, inner="true", between="and", word="exists"):
    for at in range(levels, 0, -1):
        inner = f"{word} (select 1 from buyers b{at} where b{at}.id = b{at - 1}.id {between} {inner})"
    return f"select id from orders b0 where {inner}"


@pytest.mark.parametrize("word", ["exists", "not exists", "id = 1 or exists"])
def test_two_exists_are_open_at_once_and_not_three(word):
    assert asked(nested_exists(1, word=word), **vars(WIDE)) and asked(nested_exists(2, word=word), **vars(WIDE))
    for levels in (3, 4, 10, 16):
        assert refusal(nested_exists(levels, word=word), **vars(WIDE)) == "nested", levels


@pytest.mark.parametrize("around", [
    "(select max(id) from buyers where {})", "id in (select id from buyers where {})", "case when {} then true end",
    "(select count(*) filter (where {}) from buyers) = 1", "id in (select x.id from (select id from buyers where {}) x)",
    "exists (with x as (select id from buyers where {}) select 1 from x)", "coalesce(not {}, true)"])
def test_an_exists_is_open_whatever_stands_between_it_and_the_next(around):
    """Counted where its parenthesis opens and closes, and not by looking for the word."""
    inner = "exists (select 1 from buyers where {})"
    two = "select id from orders where " + inner.format(around.format("exists (select 1)" if "with" not in around else "true"))
    three = "select id from orders where " + inner.format(around.format(inner.format("exists (select 1)")))
    assert asked(two, **vars(WIDE)) and refusal(three, **vars(WIDE)) == "nested"


def test_exists_side_by_side_are_not_nested_and_the_word_alone_is_none():
    one = "exists (select 1 from buyers b where b.id = o.id and exists (select 1 from buyers))"
    assert asked("select id from orders o where " + " and ".join([one] * 30), **vars(WIDE))
    assert asked("select note as exists, 'exists (exists (exists (' from orders where exists (select 'exists (') "
                 "and exists (select exists (select 1))"), "a name, a text and two that are"


def test_what_is_in_an_exists_is_counted_twice():
    exists, scalar = (counted(f"select {each} (select {long_sum(500)} from orders) from orders")[0]
                      for each in ("exists", "coalesce"))
    assert 1.9 < exists / scalar < 2.1


# ───────────────────────────── NOT, AND and OR ─────────────────────────────

@pytest.mark.parametrize("sql", [
    "select not not true from orders", "select id from orders where not not (id = 1)", "select not  NOT id is null from orders",
    "select id from orders where id = 1 and not not not id = 2", "select id is not not null from orders",
    "select id from orders where not not exists (select 1)", "select " + "not " * 9000 + "(" + "id = 1 or " * 900 + "true) from orders"])
def test_one_not_does_not_follow_another(sql):
    """Each one writes again all the conditions under it, and there is no parenthesis to count."""
    assert refusal(sql, **{**vars(WIDE), "max_statement_chars": 100_000}) == "conditions"


def test_a_not_after_something_else_is_an_ordinary_one():
    for sql in ("select id from orders where not (not (id = 1))", "select id from orders where not id = 1 and not id = 2",
                "select id from orders where not note not like 'a%'", "select id from orders where not id is not null",
                "select id from orders where not exists (select 1 from buyers where not (id = 1 or id in (2)))"):
        assert asked(sql), sql


def test_a_thousand_conditions_in_a_statement():
    bounds = {**vars(WIDE), "max_statement_chars": 100_000}
    for sql, each in (("select id from orders where id = 1 {}", "and id = 1 "), ("select id from orders where id = 1 {}", "or id = 1 "),
                      ("select {} 1 from orders", "not id, "), ("select id = 1 and {} true from orders", "id is not null, "),
                      ("select id in (select id from buyers where id = 1 {}) from orders", "or id = 2 ")):
        most = 1000 - sql.count(" and ")
        assert asked(sql.format(each * most), **bounds) and refusal(sql.format(each * (most + 1)), **bounds) == "conditions", each


def test_what_a_not_turns_round_is_counted_once_more_for_each():
    def turned(levels, conditions=0):
        return counted(f"select {'not (' * levels}{'id = 1 or ' * conditions}true{')' * levels} from orders",
                       QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000}))
    inside = turned(1, 100)[0] - turned(1)[0]
    assert inside == 2 * 100 * len("id=1or") and turned(5, 100)[0] - turned(5)[0] == 3 * inside
    assert turned(10, 900)[1] is None and turned(99, 900)[1] == "too_many"
    assert counted("select not (id = 1) from orders")[0] - counted("select (id = 1) from orders")[0] == len("not") + len("id=1)")


# ───────────────────────────── a star, and what a FROM carries ─────────────────────────────

@pytest.mark.parametrize("sql, columns, steps", [
    ("select {} from orders", 5, 1), ("select {} from orders o", 5, 1), ("select {} from orders as buyers", 5, 1),
    ("select {} from orders, buyers", 7, 2), ("select {} from orders o join buyers b on o.id = b.id", 7, 2),
    ("select {} from (orders o cross join buyers b)", 7, 2), ("select {} from (orders join buyers using (id)) x, buyers", 9, 3),
    ("select {} from (select * from orders) x", 5, 1), ("select {} from (select id, note from orders) x", 2, 1),
    ("select {} from ((select * from buyers) union (select * from orders)) x", 5, 1),
    ("select {} from ((select * from orders)) x", 5, 1), ("select {} from orders, now() n", 6, 2),
    ("select {} from orders, current_date", 6, 2), ("select {} from orders, current_date a, current_timestamp as b", 7, 3),
    ("select {} from orders o cross join current_date d", 6, 2), ("select {} from (orders cross join current_date) x", 6, 2),
    ("select {} from orders join buyers on true", 7, 2), ("select {} from orders where date < current_date", 5, 1),
    ("select {} from orders, cast(1 as int) n", 6, 2),
    ("with w as (select * from orders, buyers) select {} from w a, w b", 14, 2),
    ("with w as ((select * from orders)) select {} from w", 5, 1),
    ("with w as (select id from orders), orders as (select * from w a, w b) select {} from orders", 5, 1),
    ("with w as (select id from orders), v as (select * from w a, w b) select {} from v", 2, 1),
    ("select {}, count(*) over () from orders", 5, 1 + 4),
    ("select {}, count(*) over (), sum(id) over (order by id) from orders, buyers", 7, 2 + 2 * 4), ("select 1 union select {} from orders", 5, 1),
    ("select {} from vault, orders", 5, 2), ("select {} from orders order by id, note, total", 5, 1),
    ("select {} from (select id from orders order by note, total) x, buyers group by id, note", 3, 2), ("select distinct on (id) {} from orders", 5, 1),
])
def test_a_star_costs_the_columns_it_stands_for(sql, columns, steps):
    """As many as its FROM has, ten for each, once for each table of the query and four times for each window. A ``1``
    is one column."""
    assert counted(sql.format("*"))[0] - counted(sql.format("1"))[0] == (columns - 1) * steps * 10


def test_what_a_plain_statement_costs_is_its_length_and_its_columns():
    """By hand: the characters, twice inside a query; and ten for each query, and for each column it gives and it reads."""
    one = len("selectidfromorders") + 10 + (1 + 5) * 10
    assert counted("select id from orders")[0] == one
    assert counted("select id from orders union all select id from orders")[0] == 2 * one - 10 + len("unionall")
    assert counted("with w as (select id from orders) select id from w")[0] == (
        2 * (one + len(")")) + len("withwas(") + len("selectidfromw") + 10 + (1 + 1) * 10)
    assert counted("select o.id, city from orders o, (buyers cross join (select city c from buyers) x)")[0] == (
        2 * (len("selectcitycfrombuyers)") + 10 + (1 + 2) * 10)
        + len("selecto.id,cityfromorderso,(buyerscrossjoin(x)") + 10 + (2 + 5 + 2 + 1) * 3 * 10)


def test_the_longest_statement_that_is_let_through():
    bounds = QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000})
    texts = ", ".join(["'" + "x" * 1993 + "'"] * 49)
    room = 100_000 - counted(f"select id in ({texts}, '') from orders", bounds)[0]
    assert 1000 < room < 2000
    assert counted(f"select id in ({texts}, '{'x' * room}') from orders", bounds) == (100_000, None)
    assert counted(f"select id in ({texts}, '{'x' * (room + 1)}') from orders", bounds) == (100_001, "too_many")


def test_a_star_of_one_table_is_not_dearer_than_its_from_and_one_from_outside_is_the_dearest():
    of_two = "select {} from orders o join buyers b on o.id = b.id"
    assert counted(of_two.format("b.*"))[0] - counted(of_two.format("b.x"))[0] == 2 * (7 - 1) * 10
    outside = "select 1 from orders o where exists (select {} from buyers b)"
    assert counted(outside.format("o.*"))[0] - counted(outside.format("o.x"))[0] == (1664 - 1) * 2 * 2 * 10
    assert counted(outside.format("b.*"))[0] - counted(outside.format("b.x"))[0] == (2 - 1) * 2 * 2 * 10
    assert counted("select o.id * 2 from orders o")[0] - counted("select o.id = 2 from orders o")[0] == 1000, "no star"


@pytest.mark.parametrize("step", ["select t.*, t.* from ({}) t", "select *, t.* from ({}) t", "select *, * from ({}) t"])
def test_columns_that_double_at_each_query_are_counted(step):
    def nested(levels):
        sql = "select * from orders"
        for _ in range(levels):
            sql = step.format(sql)
        return counted(sql)[1]
    assert nested(4) is None and nested(7) is None and nested(9) == nested(40) == "too_many"


def test_columns_double_with_one_star_in_each_select_list_too():
    """So it is the columns that are counted, and not the stars: these are as plain as any."""
    def doubled(steps):
        names = ["orders", *(f"w{at}" for at in range(steps))]
        withs = [f"{new} as (select * from {old} a, {old} b)" for old, new in zip(names, names[1:])]
        return counted(f"with {', '.join(withs)} select * from {names[-1]}")[1]
    assert doubled(3) is None and doubled(14) == "too_many"


def test_a_wide_query_that_is_read_many_times_is_counted_each_time():
    wide = f"with w as (select {', '.join(['o.*'] * 100)} from orders o) select count(*) from w w0"
    joined = "".join(f", w w{at}" for at in range(1, 30))
    assert counted(wide)[1] is None and counted(wide + joined)[1] == "too_many"


@pytest.mark.parametrize("each", ["current_date a", "current_timestamp", "current_date as a", "now() a", "orders a",
                                  "cast(1 as int) a", "(select 1) a", "(select 1 union select 2) a"])
def test_whatever_stands_in_a_from_is_a_table_of_it(each):
    """Under a ``*``, each is a column in all the others: a thousand of them are a million."""
    def many(times):
        return counted(f"select * from orders{f', {each}' * times}", QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000}))
    assert many(20)[1] is None and many(400)[1] == "too_many"
    (none, _), (one, _), (two, _), (three, _) = (many(times) for times in range(4))
    assert three - two > two - one > one - none, "each one is carried by those before it"


def test_every_window_hands_on_every_column():
    def windows(how_many):
        return ", ".join(f"count(*) over (order by id + {at})" for at in range(how_many))
    assert counted(f"select {windows(20)} from orders")[1] is None
    assert counted(f"select {windows(20)}, {', '.join(['o.*'] * 1000)} from orders o")[1] == "too_many"


def test_a_column_that_full_joins_merged_is_counted_for_each_table():
    def merged(joins, sign="full"):
        tables = "".join(f" {sign} join buyers b{at} using (id)" for at in range(joins))
        return counted(f"select {', '.join(['id = 1'] * 100)} from orders{tables}")[1]
    assert merged(2) is None and merged(15) == "too_many" and merged(15, "left") is None


@pytest.mark.parametrize("sql", [
    "select o.*, b.* from orders o join buyers b on b.id = o.id", "select * from orders o left join buyers b using (id)",
    "with a as (select o.*, b.city from orders o join buyers b using (id)), c as (select a.*, count(*) over "
    "(partition by city) n from a) select c.*, d.* from c full join a d using (id) where n between 1 and 9",
    "select o.id from orders o where not exists (select b.* from buyers b where not exists (select * from orders p "
    "where p.id = b.id and p.note = o.note))"])
def test_a_star_a_person_would_write_is_let_through(sql):
    assert counted(sql)[1] is None and counted(sql)[0] < 8_000


# ───────────────────────────── joins ─────────────────────────────

def nested_joins(how_many, on, sign="left join"):
    """The last table is inside all the others: ``a left join (b left join c on …) on …``."""
    sql = f"buyers b{how_many}"
    for at in range(how_many - 1, -1, -1):
        sql = f"buyers b{at} {sign} {sql if at == how_many - 1 else f'({sql})'} on {on}"
    return f"select 1 from {sql}"


@pytest.mark.parametrize("joins", [
    lambda n: "select 1 from orders" + " cross join buyers" * n, lambda n: nested_joins(n, "true"),
    lambda n: "select 1 from orders o" + "".join(f" left outer join buyers b{at} using (id)" for at in range(n)),
    lambda n: "select 1 from " + ", ".join(["orders join buyers using (id)"] * n),
    lambda n: "with " + ", ".join(f"w{at} as (select 1 from orders join buyers using (id))" for at in range(n)) + " select 1 from orders",
    lambda n: "select " + ", ".join(["(select 1 from orders join buyers using (id))"] * n) + " from orders",
    lambda n: "select 1 from orders" + " join buyers on true" * (n - 1) + " where exists (select 1 from orders join buyers using (id))"],
    ids=["cross", "nested", "left", "comma", "with", "scalar", "exists"])
def test_a_statement_has_sixteen_joins_in_all_its_queries(joins):
    assert asked(joins(16), **vars(WIDE))
    for more in (17, 60):
        assert refusal(joins(more), **{**vars(WIDE), "max_statement_chars": 100_000}) == "joins"


def test_a_join_that_is_a_name_or_a_text_is_none():
    assert asked("select " + ", ".join(["o.join", "'a join b'", "id as join"] * 17) + " from orders o", **vars(WIDE))


@pytest.mark.parametrize("sign, times", [("left join", 1), ("right outer join", 1), ("full join", 1), ("join", 0), ("inner join", 0)])
def test_the_condition_of_a_join_is_counted_once_more_for_each_outer_join(sign, times):
    """A planner that may change their order keeps a copy of each condition for the others."""
    def long(joins, form):
        on = f"b0.id in ({', '.join(['1'] * 100)})"
        plain, longer = (counted(form(joins, each))[0] for each in (on, on.replace("1)", "1, 77777)")))
        return longer - plain

    def flat(joins, on):
        return "select 1 from orders o" + "".join(f" {sign} buyers b{at} on {on}" for at in range(joins))
    one = len(",77777") + len("b0.idin(")                   # one item more: the left side is written once more
    for joins in (1, 4, 16):
        merged = joins if sign == "full join" else 0        # all of a statement, once more for each
        for form in (flat, lambda joins, on: nested_joins(joins, on, sign)):
            assert long(joins, form) == one * joins * (1 + times * joins) * (1 + merged)


def test_a_long_condition_in_many_outer_joins_is_refused():
    bounds = QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000})
    on = " or ".join(["b0.id = b1.id"] * 60)
    assert counted(nested_joins(16, on), bounds)[1] == "too_many" and counted(nested_joins(16, on, "join"), bounds)[1] is None
    assert counted(nested_joins(16, "b0.id = b1.id and b0.city is not null"), bounds)[1] is None


def test_what_follows_the_condition_of_a_join_is_not_in_it():
    for rest in ("where {}", "join buyers c using (id) where {}", ", orders p where {}", "group by {}", "order by {}"):
        def cost(what, sign):
            return counted("select 1 from orders o {} join buyers b on true ".replace("{}", sign) + rest.replace("{}", what))[0]
        assert cost("id = 77777", "left") - cost("id = 7", "left") == cost("id = 77777", "") - cost("id = 7", "") == 4, rest
    in_a_query = "select 1 from orders o left join (select id from buyers where id = {}) b on true"
    assert counted(in_a_query.format(77777))[0] - counted(in_a_query.format(7))[0] == 4 * 2


# ───────────────────────────── a value the agent makes ─────────────────────────────

#: A few characters each, and more than a hundred thousand digits, or as many as are written.
LONG_NUMBERS = ("1e131000", "1E+131000", "-1e131000", " 1e131000 ", ".5e-131000", "1.e131000", "1e41", "0e41", "1e0131000",
                "1e13_1000", "1_0e1_31000")


@pytest.mark.parametrize("place", [
    "'{}'::numeric", "'{}' :: numeric (9, 2)", "cast('{}' as numeric)", "numeric '{}'", "('{}')::numeric", "'{}'::int",
    # PostgreSQL reads a text as a number wherever a number is due, and no cast is written
    "total + '{}'", "round('{}', 2)", "trunc('{}', 2)", "coalesce(total, '{}')", "greatest(total, '{}')", "- '{}'",
    "case when true then total else '{}' end", "nullif('{}', total)", "total = '{}'", "total in (1, '{}')",
    "total between '{}' and 1", "'{}'", "lower('{}')::numeric", "btrim('{}')::numeric", "(select '{}' x)"])
def test_no_text_stands_for_a_long_number(place):
    for number in LONG_NUMBERS:
        assert refusal(f"select {place.format(number)} from orders", **vars(WIDE)) == "number", number
        assert refusal(f"with w as (select {place.format(number)} x from orders) select x, x from w",
                       **vars(WIDE)) == "number", number
    for number in ("1e40", "1.5e-40", "1" * 40, "0." + "1" * 39, "-1", "", "NaN", "1e0040", "abc", "12e", "e9"):
        assert asked(f"select {place.format(number)} from orders", **vars(WIDE)), number


def test_a_number_is_as_long_as_forty_digits_in_quotes_or_out_of_them():
    for digits in ("1" * 41, "0" * 41, "1" * 20 + "." + "1" * 21, "1" * 400):
        for sql in ("select {} from orders", "select id from orders limit {}", "select '{}'::numeric from orders",
                    "select '{}'::bigint from orders", "select cast('{}' as numeric) from orders",
                    "select total * '{}' from orders", "select numeric '{}' from orders", "select sum('{}') from orders"):
            assert refusal(sql.format(digits), **vars(WIDE)) == "number", (sql, digits)
    for digits in ("1" * 40, "1" * 20 + "." + "1" * 20):
        assert asked(f"select {digits}, '{digits}'::numeric from orders", **vars(WIDE))
    for other in ("1e9", "1e131000", "1_000", "0xff", "0o17", "0b11", "0x" + "f" * 60):
        assert refusal(f"select {other} from orders", **vars(WIDE)) == "characters", "no other spelling is read"
    for other in ("0x" + "f" * 60, "0b" + "1" * 60, "1_" * 41 + "1", "1" * 41 + "e1"):
        assert refusal(f"select '{other}'::numeric from orders", **vars(WIDE)) == "number", other


def test_a_long_code_can_be_looked_for():
    """What is compared is no value of the answer: a bar code has 44 digits, and a UUID may read as a number."""
    code, uuid = "3" * 44, "550e8400-e29b-41d4-a716-446655440000"
    for text in (code, uuid):
        for sql in ("select round(avg(total)::numeric, 2) from orders where note = '{}'",
                    "select total::numeric from orders where note in ('a', '{}')",
                    "select total::numeric from orders where note not like '{}' and note <> '{}'"):
            assert asked(sql.replace("{}", text), **vars(WIDE)), sql
        assert refusal(f"select substr('{text}', 1, 9)::numeric from orders", **vars(WIDE)) == "number"
        assert refusal(f"select total::numeric from orders where note = '{text}'::text", **vars(WIDE)) == "number"
    assert asked(f"select substr('{uuid}', 1, 9), total::int from orders", **vars(WIDE)), "nothing is made a number"


@pytest.mark.parametrize("made", [
    "substr('x1e131000', 2)", "substr('x 1e131000', 2, 9)", "substr(lower('X1E131000'), 2)",
    "to_char(id, '9\"e\"99999')", "to_char(id, 'FM9e99999')", "to_char(date, 'D\"e\"SSSS')", "to_char(date, 'DDeSSSS')",
    "to_char(date, 'SS\"e+1\"MISS')", "to_char(id, '9\"E\"S99999')", "to_char(id, '\"1e\"99999')"])
def test_no_long_number_is_made_out_of_a_text(made):
    for sql in (f"select {made}::numeric from orders", f"select cast({made} as numeric(9, 2)) from orders",
                f"with w as (select {made} t from orders) select t::numeric from w",
                f"select t::numeric from (select {made} t from orders) x"):
        assert refusal(sql, **vars(WIDE)) == "number", sql
    assert asked(f"select {made} from orders", **vars(WIDE)), "CONTROL: a text alone is as long as it is written"


#: What each piece of a format may write of a number: a digit that is not there, a comma before any digit and a sign
#: that is not due write nothing, and what is in quotes is written as it is.
WRITES = {"9": ("7", ""), "0": ("7",), ",": (",", ""), "G": (",", ""), ".": (".", ""), "D": (".", ""), "S": ("-", "+", ""),
          "MI": ("-", ""), "FM": ("",), "TH": ("TH", ""), "e": ("e",), "E": ("E",), '"e"': ("e",), '"E"': ("E",),
          '"1"': ("1",), '"1300"': ("1300",), '"13,00"': ("13,00",), '"x"': ("x",), " ": (" ",), "-": ("-",), "+": ("+",),
          ":": (":",), "/": ("/",), "(": ("(",), ";": (";",)}
#: What SUBSTR may take out of it, and is a number.
A_LONG_ONE = re.compile(r"[0-9]\.?e[-+]?[0-9]{2}", re.I)


def test_no_format_writes_a_number_with_an_exponent():
    """All that a format may write, for each of thousands: where one of its texts is a number with an exponent, the
    format is not let through beside a cast to a number."""
    rng, seen = random.Random(13), {True: 0, False: 0}
    some_of = sorted(WRITES) + ["0", "9", ",", "FM", "+", '"1"', '"1300"'] * 5      # what a number is made of, more often
    for _ in range(6000):
        before, after = (rng.choices(some_of, k=rng.randint(1, 3)) for _ in range(2))
        pieces = [*before, rng.choice(("e", "E", '"e"', '"E"')), *after]
        long = any(A_LONG_ONE.search("".join(each)) for each in itertools.product(*(WRITES[piece] for piece in pieces)))
        sql = f"select to_char(id, '{''.join(pieces)}')::numeric from orders"
        seen[long] += 1
        if long:
            assert counted(sql)[1] == "number", sql
        if not db_tools._NUMBER.fullmatch("".join(pieces)):         # …which is refused wherever it stands
            assert counted(sql.replace("::numeric", ""))[1] is None, "CONTROL: a text alone"
    assert min(seen.values()) > 300


@pytest.mark.parametrize("form", ['FM"1",e"13000"9', '"1",e"13000"', '"1"e,"13000"', '"1",,"E","1300"', '9,"e"99999',
                                  'FM"1"G"e"G"13000"', '"1",e+"1300"', "FM,9,e,999"])
def test_a_comma_that_a_format_does_not_write_hides_no_exponent(form):
    for sql in ("select to_char(0, '{}')::numeric from orders", "select cast(to_char(id, '{}') as numeric) from orders",
                "with w as (select to_char(id, '{}') t from orders) select substr(t, 2)::numeric from w"):
        assert refusal(sql.format(form), **vars(WIDE)) == "number"


def test_a_format_is_a_text_in_quotes_and_its_words_are_words():
    for given in ("note", "lower('9')", "'9'::text", "('9')", "coalesce(note, '9')", "(select '9')", "null", "'9', 1"):
        assert refusal(f"select to_char(id, {given}) from orders") == "pattern", given
    for given in ("YYYY-MM-DD", "DD \"de\" TMMonth \"de\" YYYY", "DD de Month de YYYY", "FM999G990D00", "9.99EEEE",
                  "\"Semana\" IW", "\"e\"", "HH24:MI", "\"week \"IW", "999,999.99", "FM999,999,990.00", "L9G999D99",
                  "Day, DD \"de\" TMMonth", "Dy, DD Mon YYYY", "\"day\" DD, \"month\" MM", "FM9,999.99\"e\""):
        assert asked(f"select to_char(coalesce(date, date), '{given}'), total::numeric from orders"), given


def test_a_text_has_two_thousand_characters():
    longest = "x" * 2000
    for sql in ("select '{}' from orders", "select id from orders where note = '{}'", "select date '{}' from orders",
                "select id from orders where note like '{}'", "select to_char(id, '{}') from orders"):
        assert asked(sql.format(longest), **vars(WIDE)) and refusal(sql.format(longest + "x"), **vars(WIDE)) == "text"


def test_no_function_makes_a_text_longer_than_the_one_it_is_given():
    for name in ("repeat", "lpad", "rpad", "format", "string_agg", "array_fill", "generate_series", "array_agg", "concat",
                 "concat_ws", "replace", "translate", "overlay", "regexp_replace", "power", "exp", "factorial", "to_json",
                 "row_to_json", "to_number", "quote_literal", "encode"):
        assert name not in db_tools.FUNCTIONS and refusal(f"select {name}(note, 1) from orders") == "function"


# ───────────────────────────── one call the clock cannot stop ─────────────────────────────

@pytest.mark.parametrize("sql", [
    "select btrim(note, note) from orders", "select btrim(note, 'a') from orders",
    "select id from orders where lower(btrim(note , comment)) = 'a'", "select btrim(btrim(note), 'a') from orders",
    "select btrim(coalesce(note, 'a'), 'a') from orders", "select btrim(note, 'a', 'b') from orders"])
def test_a_text_is_trimmed_of_spaces_and_of_nothing_else(sql):
    """Of each character of the first text, each one of the second is looked at."""
    assert refusal(sql) == "trim"


def test_the_comma_that_is_refused_is_the_trims_own():
    for sql in ("select btrim(note), substr(note, 1, 3) from orders", "select btrim(coalesce(note, 'a')) from orders",
                "select btrim(substr(note, 1, 3)), 1 from orders", "select coalesce(btrim(note), 'a') from orders"):
        assert asked(sql), sql


@pytest.mark.parametrize("word", ["like", "ilike", "not like", "not ilike"])
def test_a_pattern_is_a_text_in_quotes(word):
    """A pattern that begins with ``%`` is tried at every place of the text: the two lengths multiply."""
    for pattern in ("note", "o.note", "btrim(note)", "('%a')", "null", "case when true then '%a' end",
                    "(select note from orders)", "lower(note)", "lower('%a', note)", "coalesce('%a', note)",
                    "upper(lower('%a'))", "5", "all (select note from orders)", "text '%a'"):
        assert refusal(f"select id from orders o where note {word} {pattern}") == "pattern", pattern
    for pattern in ("'%a%'", "lower('%A%')", "upper('%a')", "'%a'::text"):
        assert asked(f"select id from orders o where note {word} {pattern} and id = 1"), pattern
    assert refusal(f"select note {word}") == "pattern", "with nothing after it"


@pytest.mark.parametrize("work, most", [
    ("id * 2", 97), ("id / 2", 97), ("id % 2", 99), ("total * total", 97), ("stddev(id)", 19), ("variance(id)", 19),
    ("id + 2", 951), ("- id", 960), ("id - 2", 951), ("id::int", 925), ("cast(id as int)", 876), ("id::text", 244),
    ("id::numeric", 315), ("round(id)", 322), ("sum(id)", 324), ("max(id)", 324), ("count(*)", 323), ("now()", 326),
    ("note ilike 'a'", 319), ("coalesce(id, 1)", 868), ("greatest(id, 1)", 868), ("least(id, 1)", 892), ("nullif(id, 1)", 884),
    ("date at time zone 'UTC'", 312)])
def test_the_products_of_a_statement_are_counted_and_so_is_every_value_that_is_made(work, most):
    """Two numbers of many digits: every digit of one by every digit of the other. And what a sign, a cast or a
    call makes is held until the row ends. ``most`` is the last that is let through, and one more is refused."""
    bounds = {**vars(WIDE), "max_statement_chars": 100_000}

    def statement(times):
        return "select id from orders having " + " = ".join([work] * times)
    assert asked(statement(most), **bounds) and refusal(statement(most + 1), **bounds) == "too_many"
    if most < 100:                                          # as many columns of an answer are refused no later
        assert refusal(f"select {', '.join([work] * (most + 4))} from orders", **vars(WIDE)) == "too_many"


@pytest.mark.parametrize("plain", ["id", "numeric '1'"])
def test_what_makes_no_value_is_as_long_as_it_is_written(plain):
    assert asked("select id from orders having " + " = ".join([plain] * 1400), **{**vars(WIDE), "max_statement_chars": 100_000})


def test_a_product_is_counted_each_time_it_is_copied_and_a_star_is_no_product():
    copied = "select id from orders where (total * 2, 1) in ({})"
    assert asked(copied.format(pairs(80)), **vars(WIDE)) and refusal(copied.format(pairs(110)), **vars(WIDE)) == "too_many"
    stars = ", ".join(["o.*", "count(*)"] * 100)
    assert asked(f"select distinct on (id) *, {stars}, * from orders o", **vars(WIDE))


# ───────────────────────────── a long number that is used many times ─────────────────────────────

#: Two sources of a long number the agent does not write: a text that a table holds, and products of products.
FROM_A_TEXT = "with w as (select substr(note, 3, 8)::numeric x from orders) "
NO_NUMBER = FROM_A_TEXT.replace("::numeric", "::int")


def squares(times):
    steps = [f"w{at} as (select x * x x from w{at - 1})" for at in range(1, times)] + [f"w as (select x * x x from w{times - 1})"]
    return f"with w0 as (select total x from orders), {', '.join(steps)} "


def variances(times):
    return squares(times).replace("x * x x", "variance(x) x")


@pytest.mark.parametrize("sign", ["- ", "+ ", "- + "])
def test_a_chain_of_signs_over_a_long_number_is_counted_in_each_copy(sign):
    """Two characters make a copy of a number of a hundred thousand digits, and a list copies the chain."""
    def chain(signs, copies):
        return f"{FROM_A_TEXT} select ({sign * (signs * 2 // len(sign))}x, 1) in ({pairs(copies)}) from w"
    assert counted(chain(400, 100))[1] == counted(chain(50, 25))[1] == counted(chain(1100, 1))[1] == "too_many"
    assert len(chain(400, 100)) < 2_600 and counted(chain(30, 25))[1] is None


def test_what_makes_a_value_is_counted_in_each_copy_of_a_between_too():
    for work, cost in (("+ id", 100), ("- id", 100), ("::int", 100), ("::text", 400), ("::numeric", 300)):
        once, twice = (counted(f"select id {work} {rest} from orders")[0] for rest in ("= 1", "between 1 and 2"))
        assert cost <= twice - once - (self_long(work) + 20) <= cost + 20, work


def self_long(work):
    return len(work.replace(" ", "")) - 2


@pytest.mark.parametrize("long, short", [(FROM_A_TEXT, NO_NUMBER), (squares(4), squares(3)), (variances(4), variances(3))],
                         ids=["cast", "products", "variances"])
def test_each_column_that_can_hold_a_long_number_is_counted(long, short):
    """Two characters and a comma: one more copy in the row, and one more in each step that carries it."""
    bounds = QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000})
    for steps in ("select {} from w", "select {} from (select {} from w) y", "select x from w order by {}",
                  "select distinct on ({}) x from w", "select x from w group by ({})", "select x from w group by {}",
                  "select count(*) over (order by {}) from w", "select count(*) over (partition by {}) from w",
                  "select x from w order by {} limit 1", "select sum(x order by {}) from w"):
        def columns(many):
            return steps.replace("{}", ", ".join(["x"] * many))
        assert counted(long + columns(30), bounds)[1] is None, steps
        assert counted(long + columns(800), bounds)[1] == "too_many", steps
        assert counted(short + columns(800), bounds)[1] is None, "CONTROL: numbers as short as they are written"
    query = "(select count(*) over (order by x, x, x) from w)"
    copied = [counted(f"{each} select ({query}, 1) in ({pairs(60)}) from w")[1] for each in (long, short)]
    assert copied == ["too_many", None], "and it is copied with the query it is in"
    assert counted(f"{long} select {query} between {' + '.join([query] * 9)} and 1 from w")[1] is None
    stars = long + "select a.* from w a, w b, w c, w d, w e"
    assert counted(stars.replace("a.*", ", ".join(["*"] * 40)), bounds)[1] == "too_many"


def test_a_row_of_long_numbers_has_some_sixty_columns():
    """Each is some 1.4 megabytes by the time it is sent: 116 of them were 163."""
    def columns(many):
        return counted(f"{FROM_A_TEXT}select {', '.join(['x'] * many)} from w")[1]
    assert columns(66) is None and columns(70) == columns(116) == "too_many"


def test_a_value_of_a_table_is_not_carried_a_hundred_thousand_times():
    """Nothing in these is long but what the table holds: two kilobytes, in each column of each step."""
    def carried(columns, windows=0, queries=1):
        sql = f"select id, {', '.join(['note'] * columns)} from orders"
        over = "".join(f", count(*) over (order by s.id + {at})" for at in range(windows))
        for _ in range(queries):
            sql = f"select s.*{over} from ({sql}) s"
        return counted(sql, QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000}))[1]
    assert carried(1000) is None and carried(20, windows=25) is None and carried(100, windows=5) is None
    assert carried(1000, windows=2) == carried(20, windows=60) == carried(200, windows=20) == carried(1000, queries=4) == "too_many"


@pytest.mark.parametrize("name", ["round", "trunc"])
def test_a_number_rounded_to_many_digits_is_long(name):
    """``round(1, 16000)`` is a 1 and sixteen thousand zeros, in each column of the row as a text."""
    def columns(digits, many=800):
        return counted(f"with w as (select {name}(id{digits}) x from orders) select {', '.join(['x'] * many)} from w")[1]
    for digits in (", 41", ", 16000", ", id", ", - 5", ", 4 + 16000", ", (16000)", ", coalesce(16000, 1)"):
        assert columns(digits) == "too_many" and columns(digits, 30) is None, digits
    for digits in ("", ", 0", ", 2", ", 40"):
        assert columns(digits) is None, digits


def test_a_text_and_a_format_of_some_length_are_long_too():
    """A text of the agent's in each column of a row, and a format whose every letter is seven digits."""
    def columns(value, many=800):
        return counted(f"with w as (select {value} x from orders) select {', '.join(['x'] * many)} from w")[1]
    for value in (f"'{'x' * 101}'", f"'{'é' * 51}'", f"to_char(now(), '{'J' * 101}')", f"lower('{'x' * 101}')", f"text '{'x' * 101}'"):
        assert columns(value) == "too_many" and columns(value, 30) is None, value
    for value in (f"'{'x' * 100}'", f"to_char(now(), '{'J' * 100}')", f"note = '{'x' * 2000}'", f"note in ('a', '{'x' * 2000}')"):
        assert columns(value) is None, value


def test_what_each_column_of_a_long_number_costs():
    """By hand: a column more is ten and 150 in each step that holds it, and 1,300 in the answer."""
    def cost(rest):
        return counted(FROM_A_TEXT + rest)[0]
    assert cost("select x, x from w") - cost("select x from w") == len(",x") + 10 + 150 + 1300
    assert cost("select x from w order by x, x") - cost("select x from w order by x") == len(",x") + 150
    for sort in ("order by x", "group by x", "group by (x)"):
        assert cost(f"select x from w {sort}") - cost("select x from w") == len(sort.replace(" ", "")) + 150, sort
    assert cost("select distinct on (x) x from w") - cost("select x from w") == len("distincton(x)") + 150
    assert cost("select distinct on (x, x) x from w") - cost("select distinct on (x) x from w") == len(",x") + 150
    assert cost("select x from w a, w b") - cost("select x from w a") == len(",wb") + (10 + 150) * (3 * 2 - 2)
    assert cost("select x from w, now() n") - cost("select x from w") == len(",now()n") + 300 + (10 + 150) * (3 * 2 - 2)
    assert cost("select x from w, buyers b") - cost("select x from w") == len(",buyersb") + 10 * (4 * 2 - 2) + 150 * (2 * 2 - 2)
    assert cost("select x from (select x from w) y") - cost("select x from w") == (
        2 * (len("selectxfromw)") + 10 + 2 * 10) + len("(y") - len("w") + 150 * 3), "a query is one, what it gives and what it reads"
    a_window = cost("select x, count(*) over () from w") - cost("select x, count(*) from w")
    assert a_window == len("over()") + (10 * (2 + 1) + 150 * (2 + 1)) * 4, "a window holds what a query of four tables does"


def test_a_question_with_a_cast_to_numeric_is_let_through():
    """What a person asks has a dozen columns and a few casts, joins and windows."""
    assert counted("with paid as (select b.city, date_trunc('month', o.date) m, sum(o.total) t, count(*) n from orders o "
                   "join buyers b on b.id = o.id where o.note not ilike '%test%' group by b.city, date_trunc('month', o.date)), "
                   "ranked as (select paid.*, lag(t) over (partition by city order by m) before, row_number() over "
                   "(partition by city order by t desc) best from paid) select city, to_char(m, 'YYYY-MM') m, round(t::numeric, 2) t, "
                   "n, round((100.0 * (t - before) / nullif(before, 0))::numeric, 1) change, best, round(t::numeric / n, 2) mean "
                   "from ranked where best <= 12 order by city, m")[1] is None
    assert counted(f"select {', '.join(['o.*'] * 12)}, round(total::numeric, 2) from orders o")[1] is None, "sixty columns"


def test_two_wide_tables_and_a_cast_to_numeric_are_too_many_columns_and_the_sentence_says_what_to_do():
    """``a.*, b.*`` is 80 columns here. With no cast it is a plain question. With one, each of the 80 may hold the
    longest number there is, and a row of the answer would be 112 megabytes: so it is refused, and what the sentence
    asks for, fewer columns by their names, is let through."""
    tables = [ReadableTable(name, {f"c{at}": "text" for at in range(40)}, "company") for name in ("paid", "sent")]

    def said(columns, cast="round(a.c1::numeric, 2)"):
        try:
            scoped_query(f"select {columns}, {cast} from paid a join sent b on b.c0 = a.c0", scope="acme", tables=tables, limits=WIDE)
        except QueryRefused as refused:
            return str(refused)
        return None
    assert said("a.*, b.*", cast="a.c1") is None
    sentence = said("a.*, b.*")
    assert sentence == db_tools.ANSWERS["too_many"]
    assert "select fewer columns" in sentence and "name them instead of using *" in sentence
    assert said(", ".join(f"a.c{at}, b.c{at}" for at in range(25))) is None, "fifty of them, by name"


# ───────────────────────────── the shapes that build most ─────────────────────────────

def long_sum(values, first="id"):
    return " + ".join([first] + ["1"] * (values - 1))


def pairs(how_many):
    return ", ".join("(1, 1)" for _ in range(how_many))


def test_a_list_on_the_left_of_a_list_is_refused():
    inner = f"({long_sum(20)}, 1) in ({pairs(20)})"
    assert refusal(f"select (({inner})::int, 1) in ({pairs(20)}) from orders", **vars(WIDE)) == "nested"
    assert counted(f"select {inner} from orders")[1] is None, "CONTROL: one list is let through"


@pytest.mark.parametrize("word", ["between", "not between"])
def test_the_left_side_of_a_between_is_counted_twice_and_the_rest_of_it_once(word):
    """``a BETWEEN b AND c`` is ``a >= b AND a <= c``."""
    def cost(left, low="1", high="2", after="id"):
        return counted(f"select id, {left} {word} {low} and {high} and {after} = 1 from orders")[0]
    short, long = "id", "id" + "x" * 40
    assert cost(long) - cost(short) == 2 * 40
    assert cost(f"({long})") - cost(f"({short})") == 2 * 40 and cost(f"o.{long}") - cost(f"o.{short}") == 2 * 40
    assert cost(short, low=long) - cost(short, low=short) == cost(short, high=long) - cost(short, high=short) == 40
    assert cost(short, after=long) - cost(short) == 40, "and what comes after is another operand"
    assert cost(f"({long} between 1 and 2)") - cost(f"({short} between 1 and 2)") == 4 * 40, "one on the left of another"
    listed = "(true = ({}, 1) in ((1, 1), (2, 2), (3, 3)))"
    assert cost(listed.format(long)) - cost(listed.format(short)) == 3 * 2 * 40, "or a list"


def test_a_long_left_side_of_a_between_is_refused_for_its_two_copies():
    bounds = QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000})
    names = f"coalesce({', '.join(['id'] * 7000)})"
    said = [counted(f"select {names} {rest} from orders", bounds) for rest in ("= 1 and 2 = 2", "between 1 and 2")]
    assert said[0][1] is None and said[1][0] - said[0][0] >= 7000 * 3
    longer = f"coalesce({', '.join(['id' + 'x' * 7] * 5500)})"
    assert counted(f"select {longer} = 1 from orders", bounds)[1] is None
    assert counted(f"select {longer} between 1 and 2 from orders", bounds)[1] == "too_many"


def test_every_value_is_a_term():
    """A number, a text and a word that is a value cost a copy as much as a name does."""
    for each in ("1", "'a'", "null", "true", "false", "current_date", "current_timestamp", "id", "now()",
                 "count(*)", "date '2031-01-02'", "-1"):
        sql = "select " + ", ".join([each] * 7) + " from orders"
        assert asked(sql, max_terms=9) and refusal(sql, max_terms=8) == "too_many", each


def test_one_list_builds_no_more_than_is_allowed():
    """Under the terms alone a long left side and a long list multiply: here by some thirty million."""
    bounds = QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000})
    names = f"coalesce({', '.join(['id'] * 4000)})"
    assert counted(f"select ({names}, 1) in ({pairs(2500)}) from orders", bounds)[1] == "too_many"
    assert counted(f"select ({names}, 1) in ({pairs(1)}) from orders", bounds)[1] is None
    assert counted(f"select id from orders where (id, 1) in ({pairs(2500)})", bounds)[1] is None


def test_a_literal_is_copied_whole():
    text = "'" + "x" * 2000 + "'"
    assert counted(f"select {text} in ({', '.join(['id'] * 10)}) from orders")[1] is None
    assert counted(f"select {text} in ({', '.join(['id'] * 60)}) from orders")[1] == "too_many"


def test_what_a_case_compares_is_copied_into_each_when():
    def case(whens, base):
        return counted(f"select case {base} " + "when id then 1 " * whens + "end from orders")[1]
    text = "'" + "x" * 1000 + "'"
    assert case(20, text) is None and case(150, text) == "too_many" and case(400, "id") is None


def test_a_text_that_holds_an_exponent_is_as_long_as_what_it_could_stand_for():
    """Eight characters stand for more than a hundred thousand digits, and SUBSTR could take them out."""
    for text in ("'x1e131000'", "'1E+131000x'", "'x.5e-1_6000'", "'10e100 x'", "'x1e0100'"):
        copied = f"select ({text}, 1) in ({{}}) from orders"
        assert counted(copied.format(pairs(15)))[1] is None, text
        assert counted(copied.format(pairs(40)))[1] == "too_many", text
    for text in ("'1e40'", "'x1e99'", "'number 1'", "'e1000'", "'2031-01-02'"):
        assert counted(f"select ({text}, 1) in ({pairs(40)}) from orders")[1] is None, text


def test_a_query_is_counted_once_for_each_query_around_it():
    """A planner copies a sub-query whole, and with it what is nested in it."""
    def nested(levels):
        sql = f"select id = '{'x' * 2000}' from orders"    # one word, so its length is what counts
        for _ in range(levels):
            sql = f"select ({sql}) from orders"
        return counted(sql)
    (one, _), (two, _) = nested(1), nested(2)
    assert 2000 < two - one < 2300 and nested(20)[1] is None and nested(60)[1] == "too_many"
    in_case, in_call = (counted(f"select (select {each} from orders) from orders")[0]
                        for each in (f"case when {long_sum(500)} then 1 end", f"max({long_sum(500)})"))
    assert 0 < in_case + 300 - in_call < 60, "and a CASE is in the query it is written in"


@pytest.mark.parametrize("levels", [2, 8, 200])
@pytest.mark.parametrize("link", [" is null between false and true", " = true is null in (true, id = 1)"],
                         ids=["between", "equal"])
def test_an_operand_that_is_null_or_not_is_copied_with_all_that_is_before_it(link, levels):
    """``IS NULL`` binds looser than a comparison and than BETWEEN, so what it closes is a whole operand:
    no parenthesis is written, and each link doubles all that is before it."""
    assert refusal("select id in (1)" + link * levels + " from orders", **vars(WIDE)) == "nested"
