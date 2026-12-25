"""What a statement can make a server BUILD before it runs anything (``cogno_mcp.door.db_tools``).

A server writes some of what it reads more than once, and no clock is looked at while it does. The door
counts those copies before it sends the statement (``_Reader.written_out``). Here random statements are
made as TREES, by the grammar of PostgreSQL, and a small expander says over the tree, and not over the
text, how much a server would write. The count of the door is never below it.
"""

from __future__ import annotations

import math
import random
from typing import NamedTuple

import pytest

from cogno_mcp.door import QueryLimits, QueryRefused, db_tools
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


def value(text, size=None):
    return Piece(text, VALUE, VALUE, True, size or len(text), size or len(text))


def inside(text, *parts, binds=VALUE, left=VALUE, shut=True):
    return Piece(text, binds, left, shut, sum(each.size for each in parts), sum(each.made for each in parts))


def on_the_left(piece, binds):
    """``piece`` before an operator, with parentheses only where the grammar would read something else."""
    return piece if piece.shut or piece.binds >= binds else in_parentheses(piece)


def on_the_right(piece, binds):
    return piece if piece.left > binds else in_parentheses(piece)


def in_parentheses(piece):
    return inside(f"({piece.text})", piece)


def times(piece, copies):
    return piece._replace(size=piece.size * copies, made=piece.made * copies)


class Writer:
    """Random statements of the accepted grammar, of up to ``room`` characters or so."""

    def __init__(self, rng):
        self.rng, self.aliases = rng, 0

    def atom(self):
        return value(self.rng.choice(("id", "1", "o.id", "'a'", "total", "null", "true", "77", "'abc def'",
                                      "current_date", "note", "'" + "x" * self.rng.randint(1, 60) + "'")))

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
                 self.between, self.is_null, self.is_null, self.negated, self.case, self.call, self.cast,
                 self.sum_of_many, self.query, self.in_query, self.exists]
        return self.rng.choice(kinds)(room - 4, levels - 1)

    def infix(self, room, levels):
        sign, binds = self.rng.choice((("or", OR), ("and", AND), ("is distinct from", IS), ("=", COMPARE),
                                       ("<", COMPARE), ("+", ADD), ("-", ADD), ("*", TIMES), ("/", TIMES)))
        left = self.expression(room // 2, levels)
        # one comparison does not follow another
        left = in_parentheses(left) if binds in (IS, COMPARE) and left.binds == binds and not left.shut else left
        left, right = on_the_left(left, binds), on_the_right(self.expression(room // 2, levels), binds)
        return inside(f"{left.text} {sign} {right.text}", left, right, binds=binds, left=min(binds, left.left),
                      shut=False)

    def sum_of_many(self, room, levels):
        parts = self.some(room, lambda _: self.atom())
        return inside(" + ".join(each.text for each in parts), *parts, binds=ADD, left=ADD, shut=len(parts) == 1)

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
        return inside(f"{word} {operand.text}", operand, binds=binds, left=binds, shut=False)

    def case(self, room, levels):
        base, when, then, other = (self.expression(room // 5, levels) for _ in range(4))
        text = f"when {when.text} then {then.text} else {other.text} end"
        if self.rng.random() < .5:
            return inside(f"case {text}", when, then, other)
        return inside(f"case {base.text} {text}", base, when, then, other)

    def call(self, room, levels):
        name = self.rng.choice(("coalesce", "greatest", "round", "max", "nullif"))
        parts = [self.expression(room // 2, levels) for _ in range(self.rng.randint(1, 2))]
        return inside(f"{name}({', '.join(each.text for each in parts)})", *parts)

    def cast(self, room, levels):
        operand = self.expression(room, levels)
        if self.rng.random() < .3:
            return inside(f"cast({operand.text} as int)", operand)
        operand = on_the_left(operand, CAST)
        return inside(f"{operand.text}::int", operand, binds=CAST, left=min(CAST, operand.left))

    def query(self, room, levels):
        text, size, made = self.select(room, levels)
        return Piece(f"({text})", VALUE, VALUE, True, size, made + size)        # it is copied to be planned

    def exists(self, room, levels):
        text, size, made = self.select(room, levels)
        return Piece(f"exists ({text})", VALUE, VALUE, True, size, size + 2 * made)     # and planned in two ways

    def in_query(self, room, levels):
        left, query = on_the_left(self.expression(room // 2, levels), ADD), self.query(room // 2, levels)
        return inside(f"{left.text} in {query.text}", left, query, binds=IN, left=min(IN, left.left))

    def select(self, room, levels):
        parts = [self.expression(room // 2, levels), self.expression(room // 2, levels)]
        if self.rng.random() < .3:
            text = f"select {parts[0].text} from orders o union select {parts[1].text} from orders o"
        else:
            text = f"select {parts[0].text} from orders o where {parts[1].text}"
        return text, sum(each.size for each in parts), sum(each.made for each in parts)


def statement(rng):
    """One, and what a server makes of it. Half are short, and one in four is as long as it may be."""
    room = rng.choice((60, 200, 900, 7000))
    text, _, made = Writer(rng).select(room, 9)
    return text, made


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
        sql, made = statement(rng)
        size, code = counted(sql)
        if code == "too_long":
            continue
        assert code in (None, "too_many"), (code, sql[:300])
        assert size >= made, sql[:600]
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
    passed, refused, large, closest = campaign(20310102, 1500)
    assert passed > 900 and refused >= large > 20, "both sides of the bound were looked at"
    assert closest < 2, "the count is near what is built and no blind ceiling"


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


# ───────────────────────────── one call the clock cannot stop ─────────────────────────────

@pytest.mark.parametrize("sql", [
    "select btrim(note, note) from orders", "select btrim(note, 'a') from orders",
    "select id from orders where lower(btrim(note , comment)) = 'a'", "select btrim(btrim(note), 'a') from orders",
    "select btrim(coalesce(note, 'a'), 'a') from orders", "select btrim(note, 'a', 'b') from orders"])
def test_a_text_is_trimmed_of_spaces_and_of_nothing_else(sql):
    """Of each character of the first text, each one of the second is looked at."""
    assert refusal(sql) == "function"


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
        assert refusal(f"select id from orders o where note {word} {pattern}") == "types", pattern
    for pattern in ("'%a%'", "lower('%A%')", "upper('%a')", "'%a'::text"):
        assert asked(f"select id from orders o where note {word} {pattern} and id = 1"), pattern
    assert refusal(f"select note {word}") == "types", "with nothing after it"


@pytest.mark.parametrize("work, most", [
    ("id * 2", 97), ("id / 2", 97), ("id % 2", 97), ("total * total", 97), ("stddev(id)", 19), ("variance(id)", 19)])
def test_the_products_of_a_statement_are_counted(work, most):
    """Two numbers of many digits: every digit of one by every digit of the other."""
    def statement(times):
        return "select " + ", ".join([work] * times) + " from orders"
    assert asked(statement(most), **vars(WIDE)) and refusal(statement(most + 4), **vars(WIDE)) == "too_many"


def test_a_product_is_counted_each_time_it_is_copied_and_a_star_is_no_product():
    copied = "select id from orders where (total * 2, 1) in ({})"
    assert asked(copied.format(pairs(80)), **vars(WIDE)) and refusal(copied.format(pairs(110)), **vars(WIDE)) == "too_many"
    stars = ", ".join(["o.*", "count(*)", "count(o.*)"] * 100)
    assert asked(f"select distinct on (id) *, {stars}, * from orders o", **vars(WIDE))


# ───────────────────────────── the shapes that build most ─────────────────────────────

def long_sum(values, first="id"):
    return " + ".join([first] + ["1"] * (values - 1))


def pairs(how_many):
    return ", ".join("(1, 1)" for _ in range(how_many))


def test_a_list_on_the_left_of_a_list_is_refused():
    inner = f"({long_sum(40)}, 1) in ({pairs(40)})"
    assert refusal(f"select (({inner})::int, 1) in ({pairs(40)}) from orders", **vars(WIDE)) == "nested"
    assert counted(f"select {inner} from orders")[1] is None, "CONTROL: one list is let through"


def test_every_value_is_a_term():
    """A number, a text and a word that is a value cost a copy as much as a name does."""
    for each in ("1", "'a'", "null", "true", "false", "current_date", "current_timestamp", "id", "now()",
                 "count(*)", "date '2031-01-02'", "-1"):
        sql = "select " + ", ".join([each] * 7) + " from orders"
        assert asked(sql, max_terms=9) and refusal(sql, max_terms=8) == "too_many", each


def test_one_list_builds_no_more_than_is_allowed():
    """Under the terms alone a long left side and a long list multiply: here by some fifty million."""
    bounds = QueryLimits(**{**vars(WIDE), "max_statement_chars": 100_000})
    assert counted(f"select ({long_sum(3000)}, 1) in ({pairs(2500)}) from orders", bounds)[1] == "too_many"
    assert counted(f"select ({long_sum(3000)}, 1) in ({pairs(1)}) from orders", bounds)[1] is None
    assert counted(f"select id from orders where (id, 1) in ({pairs(2500)})", bounds)[1] is None


def test_a_literal_is_copied_whole():
    text = "'" + "x" * 3000 + "'"
    assert counted(f"select {text} in ({', '.join(['id'] * 10)}) from orders")[1] is None
    assert counted(f"select {text} in ({', '.join(['id'] * 40)}) from orders")[1] == "too_many"


def test_a_query_is_counted_once_for_each_query_around_it():
    """A planner copies a sub-query whole, and with it what is nested in it."""
    def nested(levels):
        sql = f"select {long_sum(1000)} from orders"
        for _ in range(levels):
            sql = f"select ({sql}) from orders"
        return counted(sql)
    (one, _), (two, _) = nested(1), nested(2)
    assert 1900 < two - one < 2200 and nested(20)[1] is None and nested(60)[1] == "too_many"
    in_case, in_call = (counted(f"select (select {each} from orders) from orders")[0]
                        for each in (f"case when {long_sum(1000)} then 1 end", f"max({long_sum(1000)})"))
    assert 0 < in_case - in_call < 60, "and a CASE is in the query it is written in"


@pytest.mark.parametrize("levels", [2, 8, 200])
@pytest.mark.parametrize("link", [" is null between false and true", " = true is null in (true, id = 1)"],
                         ids=["between", "equal"])
def test_an_operand_that_is_null_or_not_is_copied_with_all_that_is_before_it(link, levels):
    """``IS NULL`` binds looser than a comparison and than BETWEEN, so what it closes is a whole operand:
    no parenthesis is written, and each link doubles all that is before it."""
    assert refusal("select id in (1)" + link * levels + " from orders", **vars(WIDE)) == "nested"
