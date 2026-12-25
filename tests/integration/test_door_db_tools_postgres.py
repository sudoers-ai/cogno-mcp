"""The database tools of the door against a real PostgreSQL (``cogno_mcp.door.db_tools``).

The unit tests prove what is sent; this file proves what a server does with it. It is skipped unless
``COGNO_MCP_TEST_DB_DSN`` is set, and it wants a DISPOSABLE server::

    COGNO_MCP_TEST_DB_DSN="host=127.0.0.1 port=5432 user=postgres dbname=cogno_mcp_door_test" \\
        python -m pytest tests/integration/test_door_db_tools_postgres.py

* The database has to be named exactly ``cogno_mcp_door_test``, in the DSN and by the server's own
  word: any other is refused before anything is created.
* The login has to be a superuser of that server. The tools refuse a superuser (one test shows it), so
  the others run as ``pg_monitor``, a role every PostgreSQL has: no role is created.
* Everything lives in one schema with a name of its own, which is the only thing dropped at the end.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import time
import uuid

import pytest

from cogno_mcp.door import DatabaseTools, DoorCall, QueryLimits, ReadableTable, db_tools
from cogno_mcp.door.db_tools import DB_QUERY, ScopedQuery, scoped_query
from tests.unit.door_statements import STATEMENTS

DSN_VARIABLE = "COGNO_MCP_TEST_DB_DSN"
DATABASE = "cogno_mcp_door_test"
READER = "pg_monitor"
DSN = os.environ.get(DSN_VARIABLE, "")

pytestmark = pytest.mark.skipif(not DSN, reason=f"{DSN_VARIABLE} is not set")
# Asked to run, a missing driver is an error and not a skip.
psycopg = importlib.import_module("psycopg") if DSN else pytest.importorskip("psycopg")

#: Each is a word of the reader's that PostgreSQL also takes for the name of a table.
WORDS = ("filter", "by", "over", "partition", "between", "exists", "coalesce", "nullif", "greatest", "least")


def throwaway(dsn):
    """The DSN, if it names the disposable database and no other. The message never quotes it."""
    try:
        said = {each.keyword: each.val for each in psycopg.pq.Conninfo.parse(dsn.encode())}
    except psycopg.Error:
        said = {}
    if said.get(b"dbname") != DATABASE.encode():
        raise RuntimeError(f"refused: {DSN_VARIABLE} has to name the database {DATABASE!r}, exactly")
    return dsn


@pytest.fixture(scope="module")
def admin():
    with psycopg.connect(throwaway(DSN), autocommit=True) as conn:
        name, superuser = conn.execute(
            "SELECT current_database(), (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)").fetchone()
        if name != DATABASE or superuser is not True:
            raise RuntimeError(f"refused: this wants the superuser of a server whose database is {DATABASE!r}")
        yield conn


@pytest.fixture(scope="module")
def schema(admin):
    name = f"door_{uuid.uuid4().hex[:12]}"
    admin.execute(f'CREATE SCHEMA "{name}"')
    try:
        admin.execute(f"""
            CREATE TABLE "{name}".orders (id integer, company text, note text, total numeric, placed date);
            INSERT INTO "{name}".orders VALUES (1, 'acme', 'QUARTZ', 10.50, '2031-01-02'),
                                               (2, 'globex', 'FELDSPAR', 20, '2031-01-03'),
                                               (3, NULL, 'OPAL', 30, NULL);
            CREATE TABLE "{name}".parts (id integer, company text);
            INSERT INTO "{name}".parts SELECT n, 'acme' FROM generate_series(1, 1000) n;
            INSERT INTO "{name}".parts SELECT n, 'globex' FROM generate_series(1001, 1010) n;
            CREATE TABLE "{name}".sizes (id integer, company text, few text, many text);
            INSERT INTO "{name}".sizes VALUES (1, 'acme', '1e60000', '1e130000'), (2, 'acme', '1e60000', '1e130000');
            GRANT USAGE ON SCHEMA "{name}" TO {READER}""")
        for word in WORDS:
            admin.execute(f'CREATE TABLE "{name}"."{word}" (id integer, company text)')
            admin.execute(f'INSERT INTO "{name}"."{word}" VALUES (77, \'globex\')')
        # DELETE too: what stops it below is the transaction and not a missing privilege
        admin.execute(f'GRANT SELECT, DELETE ON ALL TABLES IN SCHEMA "{name}" TO {READER}')
        yield name
    finally:
        admin.execute(f'DROP SCHEMA "{name}" CASCADE')


def limits(**changes):
    return QueryLimits(**{**dict(timeout_ms=5000, max_rows=3, max_bytes=900, max_cell_chars=1000, max_nesting=40,
                                 max_statement_chars=8000, max_concurrent=1, max_terms=400), **changes})


def listed(schema):
    return (ReadableTable("orders", {"id": "integer", "note": "text", "total": "numeric", "placed": "date"},
                          scope_column="company", schema=schema),
            ReadableTable("parts", {"id": "integer"}, scope_column="company", schema=schema),
            ReadableTable("sizes", {"id": "integer", "few": "text", "many": "text"}, scope_column="company", schema=schema))


def reader(schema, *, app="door-test", autocommit=False, superuser=False, path=None, settings=()):
    """``connect``: a login that looks names up in the schema of the tests, unless told otherwise.
    ``settings`` are statements it runs first, for the whole session."""
    options = f"-c search_path={schema if path is None else path}"

    async def connect(company):
        conn = await psycopg.AsyncConnection.connect(throwaway(DSN), autocommit=True, application_name=app,
                                                     options=options)
        if not superuser:
            await conn.execute(f"SET SESSION AUTHORIZATION {READER}")
        for each in settings:
            await conn.execute(each)
        await conn.set_autocommit(autocommit)
        return conn
    return connect


async def _no_route(*_a, **_k):
    raise AssertionError("the database tools call no route")


async def ask(schema, sql, *, bounds=None, company="acme", **how):
    tools = DatabaseTools(connect=reader(schema, **how), tables=listed(schema), limits=bounds or limits(),
                          enabled=lambda call: True)
    opened = await tools.open(DoorCall(link="link-1", identity="person-1", tenant_id=company, role="MANAGER",
                                       local=True, request=_no_route))
    return await opened.call(DB_QUERY, {"sql": sql})


async def rows(schema, sql, **how):
    answer = await ask(schema, sql, **how)
    assert answer.is_error is False, answer.text
    return json.loads(answer.text)["rows"]


def explained(admin, schema, sql, options, **changes):
    """The plan of the text that is SENT for ``sql``, as PostgreSQL gives it in JSON."""
    query = scoped_query(sql, scope="acme", tables=listed(schema), limits=limits(**changes))
    with psycopg.ClientCursor(admin) as cur:
        cur.execute(f"EXPLAIN ({options}, FORMAT JSON) {query.sql}", query.params)
        return cur.fetchone()[0][0]


def nodes(plan):
    yield plan
    for child in plan.get("Plans", ()):
        yield from nodes(child)


# ───────────────────────────── the guard ─────────────────────────────

@pytest.mark.parametrize("dsn", [
    "", "host=127.0.0.1", "dbname=postgres", "dbname=cogno_mcp_door_test2", "dbname=COGNO_MCP_DOOR_TEST",
    "postgresql://reader@127.0.0.1/", "postgresql://reader@127.0.0.1/other", "service=other", "not a dsn"])
def test_any_other_database_is_refused(dsn):
    with pytest.raises(RuntimeError, match="refused") as refused:
        throwaway(dsn)
    assert not dsn or dsn not in str(refused.value)
    assert throwaway(f"host=127.0.0.1 dbname={DATABASE}")


# ───────────────────────────── whose rows, and which tables ─────────────────────────────

async def test_a_whole_table_is_the_rows_of_the_company(schema):
    assert await rows(schema, "select * from orders") == [[1, "QUARTZ", "10.50", "2031-01-02"]]
    assert await rows(schema, "select id from orders", company="globex") == [[2]]
    assert await rows(schema, "select id from orders", company="nobody") == []


def test_a_condition_of_the_agents_is_evaluated_over_the_companys_rows_only(admin, schema):
    plan = explained(admin, schema, "select id from orders where note like 'FELDSPAR%' and id < 7", "VERBOSE")["Plan"]
    holds = [node for node in nodes(plan) if "FELDSPAR" in json.dumps({**node, "Plans": None})]
    assert holds and {node["Node Type"] for node in holds} == {"CTE Scan"}
    table, = [node for node in nodes(plan) if node.get("Relation Name") == "orders"]
    assert "acme" in table["Filter"] and "FELDSPAR" not in table["Filter"] and "7" not in table["Filter"]


@pytest.mark.parametrize("word", WORDS)
async def test_a_word_of_the_language_is_not_a_table(schema, word):
    """The table exists, and the login of this connection looks names up in its schema."""
    answer = await ask(schema, f"select o.id, f.* from orders o cross join {word} f")
    assert answer.is_error and answer.detail["code"] == "unknown_name", answer.text
    async with await reader(schema)("acme") as conn:        # CONTROL: PostgreSQL does read the word as the table
        assert await (await conn.execute(f"SELECT f.id FROM {word} f")).fetchall() == [(77,)]


# ───────────────────────────── the session ─────────────────────────────

@pytest.mark.parametrize("path", [None, '""'], ids=["a-schema", "no-schema"])
async def test_a_connection_that_commits_by_itself_runs_nothing_even_if_it_is_read_only(schema, path):
    at_home = ("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY", "SET statement_timeout = 5000")
    answer = await ask(schema, "select id from orders", autocommit=True, path=path, settings=at_home)
    assert answer.detail == {"code": "session", "error": "SessionCheck"}
    assert await rows(schema, "select id from orders", path=path, settings=at_home) == [[1]], "CONTROL: a transaction"


async def test_a_superuser_runs_nothing(schema):
    answer = await ask(schema, "select id from orders", superuser=True)
    assert answer.detail == {"code": "session", "error": "SessionCheck"}


async def test_a_write_in_the_prepared_session_is_refused_by_the_server(schema, admin, monkeypatch):
    """The reader is taken out, and the login has the privilege: what is left is the transaction (25006)."""
    async with await reader(schema)("acme") as conn:        # CONTROL: it can delete in an ordinary transaction
        assert (await conn.execute(f'DELETE FROM "{schema}".orders')).rowcount == 3
        await conn.rollback()
    raw = ScopedQuery(sql=f'DELETE FROM "{schema}".orders', params=(), tables=("orders",))
    monkeypatch.setattr(db_tools, "scoped_query", lambda *_a, **_k: raw)
    answer = await ask(schema, "select id from orders")
    assert answer.detail == {"code": "not_allowed", "error": "ReadOnlySqlTransaction"}
    assert admin.execute(f'SELECT count(*) FROM "{schema}".orders').fetchone() == (3,)


# ───────────────────────────── what it can cost ─────────────────────────────

async def test_the_order_is_kept_when_the_rows_are_cut(schema):
    answer = await ask(schema, "select id from parts order by id desc")
    said = json.loads(answer.text)
    assert said["rows"] == [[1000], [999], [998]] and said["cut"] is True
    assert await rows(schema, "select id from (select id from parts order by id desc limit 5) t order by id") == [
        [996], [997], [998]]


async def test_a_product_of_tables_ends_on_the_clock_and_leaves_nothing_behind(schema, admin):
    app = f"door-{uuid.uuid4().hex[:8]}"
    began = time.monotonic()
    answer = await ask(schema, "select count(*) from parts a, parts b, parts c, parts d where a.id + b.id > c.id + d.id",
                       bounds=limits(timeout_ms=200), app=app)
    assert answer.detail["code"] == "timeout" and time.monotonic() - began < 1
    ends = time.monotonic() + 5
    while (left := admin.execute("SELECT count(*) FROM pg_stat_get_activity(NULL) WHERE application_name = %s",
                                 (app,)).fetchone()[0]) and time.monotonic() < ends:
        await asyncio.sleep(0.05)
    assert left == 0


@pytest.mark.parametrize("value", ["round(id, 1000)", "round(id, 2000)", "many::numeric"])
async def test_a_number_as_a_text_is_never_longer_than_the_answer(schema, value):
    """A few characters write a number with two thousand zeros after its point, or with what a table holds."""
    began = time.monotonic()
    assert await rows(schema, f"select length({value}::text) from sizes where id = 1") == [[900]]
    assert time.monotonic() - began < 2


@pytest.mark.parametrize("shape", ["sub-queries", "with"])
def test_the_planner_does_not_multiply_what_is_nested(admin, schema, shape):
    def statement(levels):
        if shape == "with":
            steps = ["x0 as (select id a from orders)"]
            steps += [f"x{at} as (select a + a a from x{at - 1})" for at in range(1, levels + 1)]
            return f"with {', '.join(steps)} select a from x{levels}"
        sql = "select id a from orders"
        for at in range(levels):
            sql = f"select a + a a from ({sql}) t{at}"
        return sql

    def cost(levels):
        plans = [explained(admin, schema, statement(levels), "VERBOSE, SUMMARY") for _ in range(3)]
        return min(plan["Planning Time"] for plan in plans), len(json.dumps(plans[0]["Plan"]))
    (few_ms, few_long), (many_ms, many_long) = cost(10), cost(16)
    assert many_long < 3 * few_long, "sixteen levels, unfenced, are 64 times the ten"
    assert many_ms < 6 * few_ms + 25


def hashes(plan):
    """The steps of a plan that keep rows in a hash."""
    return [node["Node Type"] for node in nodes(plan)
            if node["Node Type"] in ("Hash", "Hash Join") or node.get("Strategy") in ("Hashed", "Mixed")]


KEEPS_ROWS = {
    "except": "select a.id * 5000 + b.id from parts a, parts b except select id from orders",
    "intersect": "select a.id * 5000 + b.id from parts a, parts b intersect all select id from orders",
    "join-on-one-value": "select count(*) from parts a join (select b.id from parts b, parts c) x on x.id * 0 = a.id * 0",
    "group": "select id, count(*) from parts group by id", "distinct": "select distinct note from orders",
    "union": "select id from parts union select id from orders",
    "in-a-condition": "select id from parts where id in (select a.id from parts a, parts b where a.id + 0 = a.id)",
    "exists": "select id from parts p where exists (select 1 from orders o where o.id = p.id)",
}


def prepared_plan(admin, schema, sql):
    """The plan of ``sql`` in a transaction that was prepared as the door prepares it."""
    with admin.transaction():
        for text in db_tools._PREPARE:
            admin.execute(text.format(timeout_ms=5000))
        return explained(admin, schema, sql, "VERBOSE")["Plan"]


@pytest.mark.parametrize("shape", KEEPS_ROWS)
def test_the_prepared_transaction_keeps_no_rows_in_a_hash(admin, schema, shape):
    assert hashes(prepared_plan(admin, schema, KEEPS_ROWS[shape])) == []


def test_without_the_two_settings_a_server_does_keep_them_in_a_hash(admin, schema):
    assert hashes(explained(admin, schema, KEEPS_ROWS["except"], "VERBOSE")["Plan"]), "CONTROL"


def test_the_hash_of_an_in_is_the_one_no_setting_turns_off(admin, schema):
    """What ``docs/DOOR.md`` says of it, in the words of the server: if this fails, the page is to be corrected."""
    sql = "select (id in (select a.id from parts a, parts b where a.id + 0 = a.id)) is null from orders"
    assert "hashed SubPlan" in json.dumps(prepared_plan(admin, schema, sql))


# ───────────────────────────── what it builds before it runs ─────────────────────────────

def said_of(admin, text):
    """What EXPLAIN says of a statement that did NOT go through the door."""
    return admin.execute(f"EXPLAIN (VERBOSE, SUMMARY, FORMAT JSON) {text}").fetchone()[0][0]


NULL_LINK = " is null between false and true"


@pytest.mark.parametrize("expression, times", [
    ("p.id in (1, 2, 3)", 1), ("p.id between 1 and 2", 2), ("(p.id, 1) in ((1, 1), (2, 1), (3, 1))", 3),
    ("p.id in (p.id + 1, p.id + 2)", 2 + 2), ("(p.id between 1 and 2) between false and true", 4),
    ("p.id between 1 and 2" + NULL_LINK, 4), ("p.id between 1 and 2" + NULL_LINK * 5, 64),
    ("p.id between 1 and 2 = true is null in (true, p.id = 1)", 4 + 1)],
    ids=["array", "between", "rows", "columns", "parentheses", "null-link", "null-links", "equal-link"])
def test_a_server_writes_an_operand_as_often_as_the_door_counts(admin, schema, expression, times):
    """The rule the count of the door stands on, in the words of the server: its plan shows every copy."""
    plan = said_of(admin, f'SELECT {expression} FROM "{schema}".parts p')["Plan"]
    # a plan over one table may write the column without its alias: both spellings are the operand
    assert len(re.findall(r"(?<![\w.])(?:p\.)?id\b", json.dumps(plan["Output"]))) == times
    reader = db_tools._Reader(listed(schema), limits())
    try:
        reader.read(db_tools._tokens(f"select {expression} from parts p", limits()))
    except db_tools.QueryRefused as refused:
        assert refused.code == "nested" and "is null" in expression
    else:
        assert reader.written_out >= times * len("p.id")


def exists_inside(levels, table, inside="exists (select 1"):
    """Each one tied to the one around it, and none a join in disguise: an OR stands between them."""
    inner = "true"
    for at in range(levels, 0, -1):
        opening = "exists (select 1" if at < 3 else inside
        inner = f"{opening} from {table} p{at} where p{at}.id = p{at - 1}.id and ({inner} or p{at}.id < 0))"
    return f"select p0.id, {inner} from {table} p0"


def test_exists_inside_exists_no_longer_doubles_the_plannings(admin, schema):
    def bare(levels):
        return min(said_of(admin, exists_inside(levels, f'"{schema}".parts'))["Planning Time"] for _ in range(3))

    def through_the_door(levels):
        sql = exists_inside(levels, "parts", inside="1 = (select count(*)")     # two EXISTS, and the rest is not
        return min(explained(admin, schema, sql, "SUMMARY")["Planning Time"] for _ in range(3))
    assert bare(10) > 4 * bare(6), "CONTROL: the server does plan each one twice, and four more are sixteen times"
    few, many = through_the_door(6), through_the_door(10)
    assert many < 4 * few + 25


def long_sum(values):
    return "id" + " + 1" * (values - 1)


def pairs(how_many):
    return ", ".join(["(1, 1)"] * how_many)


def doubled(levels):
    names = ["parts", *(f"w{at}" for at in range(levels))]
    withs = ", ".join(f"{new} as (select * from {old} a, {old} b)" for old, new in zip(names, names[1:]))
    return f"with {withs} select count(*) from {names[-1]}"


def nested_left(joins, at=0):
    """The last table is inside all the others, and each condition is an outer join's. What is in parentheses is
    a join: PostgreSQL reads none around one table."""
    if at == joins:
        return f"parts p{at}"
    inner = nested_left(joins, at + 1)
    return f"parts p{at} left join {inner if at == joins - 1 else f'({inner})'} on p{at}.id = p{at + 1}.id and (p{at + 1}.id > 0 or p{at}.id = 1)"


HOSTILE = {
    "list-on-list": (f"select (({long_sum(300)}, 1) in ({pairs(300)})::int, 1) in ({pairs(300)}) from parts", "nested"),
    "long-list": (f"select ({long_sum(900)}, 1) in ({pairs(400)}) from parts", "too_many"),
    "null-links": (f"select id between 1 and 2{NULL_LINK * 200} from parts", "nested"),
    "long-literal": (f"select '{'x' * 2000}' in ({', '.join(['id'] * 400)}) from parts", "too_many"),
    "longer-literal": (f"select '{'x' * 2001}' from parts", "text"),
    "trim": ("select btrim(note, note) from orders", "trim"),
    "pattern": ("select id from orders where note like substr(note, 2)", "pattern"),
    "format": ("select to_char(id, note) from orders", "pattern"),
    "long-number": (f"with w as (select '1e131000'::numeric + 1 x from orders) select ({'- ' * 400}x, 1) in ({pairs(100)}) from w",
                    "number"),
    "long-number-out-of-a-text": ("select substr('ab1e99999f', 3, 7)::numeric from orders", "number"),
    "long-number-of-the-table": (f"with w as (select many::numeric x from sizes) select ({'- ' * 400}x, 1) in ({pairs(100)}) from w",
                                 "too_many"),
    "long-columns": (f"with w as (select many::numeric x from sizes) select {', '.join(['x'] * 1600)} from w", "too_many"),
    "row-as-a-text": (f"with w as (select many::numeric x from sizes) select ({', '.join(['x'] * 1600)})::text from w", "row"),
    "sorted-by-a-row": (f"select id from orders order by ({', '.join(['note'] * 1200)})", "row"),
    "nots": (f"select {'not ' * 900}({'id = 1 or ' * 400}true) from parts", "conditions"),
    "nots-in-parentheses": (f"select {'not (' * 95}{'id = 1 or ' * 700}true{')' * 95} from parts", "too_many"),
    "dates": (f"select * from parts{', current_date' * 500}", "too_many"),
    "joins": ("select 1 from parts" + "".join(f" left join parts p{at} using (id)" for at in range(17)), "joins"),
    "products": (f"select {', '.join(['total * total'] * 200)} from orders", "too_many"),
    "three-exists": (exists_inside(3, "parts"), "nested"),
    "ten-exists": (exists_inside(10, "parts"), "nested"),
    "columns": (doubled(20), "too_many"),
    "full-joins": (f"select {long_sum(900)} from parts" + "".join(
        f" full join parts p{at} using (id)" for at in range(16)), "too_many"),
}


@pytest.mark.parametrize("shape", sorted(HOSTILE))
async def test_what_would_build_too_much_never_reaches_the_server(schema, shape):
    """Refused with the terms and the nesting at their ceilings: by what it builds, and not by its size."""
    async def never(company):
        raise AssertionError("a connection was opened")

    sql, code = HOSTILE[shape]
    tools = DatabaseTools(connect=never, tables=listed(schema), enabled=lambda call: True,
                          limits=limits(max_terms=10_000, max_nesting=100))
    opened = await tools.open(DoorCall(link="link-1", identity="person-1", tenant_id="acme", role="MANAGER",
                                       local=True, request=_no_route))
    assert (await opened.call(DB_QUERY, {"sql": sql})).detail == {"code": code}


@pytest.mark.parametrize("sql", [
    f"select ({long_sum(100)}, 1) in ({pairs(8)}) from parts",
    f"select ({', '.join(['id'] * 450)}) in (({', '.join(['1'] * 450)}), ({', '.join(['2'] * 450)})) from parts",
    f"select {'not (' * 9}{'id = 1 or ' * 700}true{')' * 9} from parts",
    f"select count(*) from {nested_left(16)}",
    f"select {' and '.join(['exists (select 1 from orders o where exists (select id from parts))'] * 40)} from parts",
    doubled(7)], ids=["copies", "rows", "nots", "joins", "exists", "columns"])
def test_the_heaviest_that_is_let_through_is_planned_at_once(admin, schema, sql):
    began = time.monotonic()
    explained(admin, schema, sql, "SUMMARY", max_terms=10_000)
    assert time.monotonic() - began < 2


def test_the_longest_number_is_as_long_as_the_door_takes_it_to_be(admin):
    """The bytes the estimate stands on; and that a few characters of a text a table holds do make a long one."""
    size, digits = admin.execute("SELECT pg_column_size(x), length(x::text) FROM "
                                 "(SELECT '1e131071'::numeric + '1e-16383'::numeric AS x) longest").fetchone()
    assert 73_000 < size < 74_000 and digits == 147_456
    assert admin.execute("SELECT length(substr('ab1e99999f', 3, 7)::numeric::text)").fetchone() == (100_000,)


@pytest.mark.parametrize("sql", [
    f"with w as (select many::numeric x from sizes) select {', '.join(['x'] * 64)} from w",
    f"with w as (select many::numeric x from sizes) select ({'- ' * 100}x, 1) in ({pairs(9)}) from w",
    f"with w as (select many::numeric x from sizes) select coalesce({', '.join(f'sum(x order by {at})' for at in range(180))}) "
    "from w"],
    ids=["columns", "signs", "sums"])
async def test_the_most_of_a_long_number_that_is_let_through_is_held(schema, sql):
    """A hundred megabytes or less, by the estimate; and a row too large for the answer is left out of it."""
    began = time.monotonic()
    answer = await ask(schema, sql, bounds=limits(timeout_ms=30_000, max_terms=10_000))
    assert answer.is_error is False, answer.text
    assert time.monotonic() - began < 15


@pytest.mark.parametrize("work", [
    "(few::numeric + id) * (few::numeric + id) > 0",
    "(many::numeric + id) / (few::numeric + id) > 0",
    "(many::numeric + id) % (few::numeric + id) >= 0",
    "stddev(few::numeric + id) > 0", "variance(few::numeric + id) > 0"],
    ids=["product", "quotient", "rest", "stddev", "variance"])
async def test_one_product_of_two_numbers_of_many_digits_is_short(schema, work):
    """Nothing stops it before it ends. A hundred of these are let through in a statement, and twenty of the last two."""
    began = time.monotonic()
    said = await rows(schema, f"select {work} from sizes", bounds=limits(timeout_ms=30_000))
    assert said == [[True]] * (1 if work.startswith(("stddev", "variance")) else 2)
    assert time.monotonic() - began < 3


# ───────────────────────────── the server's words, and ours ─────────────────────────────

async def test_an_error_does_not_say_the_value_it_met(schema, caplog):
    answer = await ask(schema, "select cast(note as integer) from orders")
    assert answer.detail == {"code": "types", "error": "InvalidTextRepresentation"}
    assert "QUARTZ" not in answer.text and "QUARTZ" not in caplog.text


@pytest.mark.parametrize("sql, expected", [
    ("select count(*), sum(total), max(placed) from orders", [[1, "10.50", "2031-01-02"]]),
    ("with x as (select id, total * 2 t from orders) select x.id, t from x where t between 1 and 100", [[1, "21.00"]]),
    ("select o.id from orders o left outer join parts p on p.id = o.id and p.id in (1, 2) where p.id is not null", [[1]]),
    ("select a.id from (orders a join parts b using (id)) cross join (select 1 one) c", [[1]]),
    ("select id from orders union all (select id from parts where id = 5) order by id desc", [[5], [1]]),
    ("select x.id from ((select id from orders) union (select id from orders) order by id) x", [[1]]),
    ("select id from orders where (id, note) in (select id, 'QUARTZ' from parts)", [[1]]),
    ("select id from orders where (id, note) not in ((1, 'a'), (2, 'b')) and (id, 1) = (1, 1)", [[1]]),
    ("select id from orders o where exists (select 1 from parts p where p.id = o.id) and id = any (select 1)", [[1]]),
    ("select id from orders where placed is not distinct from date '2031-01-02'", [[1]]),
    ("select distinct on (o.id) o.* from orders o order by o.id", [[1, "QUARTZ", "10.50", "2031-01-02"]]),
    ("select count(*), count(distinct id) from (select distinct id, note from orders) x", [[1, 1]]),
    ("select case note when 'QUARTZ' then coalesce(null, 'yes') else 'no' end as filter from orders", [["yes"]]),
    ("select id, row_number() over (partition by id order by id), count(*) filter (where id > 0) over () from orders",
     [[1, 1, 1]]),
    ("select id::text, cast(total as numeric(9, 1)), total::int % 3 from orders", [["1", "10.5", 2]]),
    ("select greatest(id, 5), least(id, 5), nullif(id, 1), not (id = 1), -id from orders", [[5, 1, None, False, -1]]),
    ("select to_char(date_trunc('month', placed + interval '40 days'), 'YYYY-MM') from orders", [["2031-02"]]),
    ("select id from orders where note ilike 'qu%' and note not like '%50%%' limit 1 offset 0", [[1]]),
    ("select (select max(id) from parts) from orders group by id having count(*) > 0", [[1000]]),
], ids=["aggregates", "with", "outer-join", "parentheses", "union", "union-inside", "row-in", "rows", "exists", "distinct-from",
        "distinct-on", "count-rows", "case", "windows", "casts", "calls", "dates", "like", "scalar"])
async def test_what_the_reader_writes_is_read_by_the_server(schema, sql, expected):
    assert await rows(schema, sql) == expected


@pytest.mark.parametrize("sql", STATEMENTS)
async def test_what_a_person_asks_is_never_a_syntax_error(schema, sql):
    """Whatever the door lets through of these, the server reads, and answers."""
    answer = await ask(schema, sql)
    assert (answer.detail or {}).get("code") != "syntax", sql
    assert answer.is_error is False, answer.text


@pytest.mark.parametrize("sql, expected", [
    ("select id from (select 1 id from orders union all select null) x order by id nulls first", [[None], [1]]),
    ("select id from (select 1 id from orders union all select null) x order by id desc nulls last", [[1], [None]]),
    ("select .5 + .25, total * .5 from orders", [["0.75", "5.250"]]),
    ("select timestamptz '2031-01-02 10:00+00' at time zone 'America/Lima' from orders", [["2031-01-02 05:00:00"]]),
    ("select count(*) from (select id from parts), (select 1) where id < 9", [[8]]),
    ("select count(*) from (((select id from parts) union (select id from orders)))", [[1000]]),
], ids=["nulls-first", "nulls-last", "point", "zone", "two-unnamed", "unnamed-union"])
async def test_a_phrase_says_to_the_server_what_it_says_to_a_person(schema, sql, expected):
    assert await rows(schema, sql) == expected
