"""The read-only database tools of the door (``cogno_mcp.door.db_tools``).

No database here. ``Fake`` records what a connection is sent and the mode it is in when it arrives,
and it does what a server does with a write: refuses it in a read-only transaction, keeps it
otherwise. What a real server does with the text that is composed is
``tests/integration/test_door_db_tools_postgres.py``.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import random
import re
import time
import types
from decimal import Decimal
from pathlib import Path

import pytest

from cogno_mcp.door import (DatabaseTools, DoorCall, OpenPackage, QueryLimits, QueryRefused,
                            ReadableTable, ToolPackage, open_packages)
from cogno_mcp.door import db_tools
from cogno_mcp.door.db_tools import (ANSWERS, DB_QUERY, DB_SCHEMA, FUNCTIONS, OpenDatabaseTools,
                                     render_rows, scoped_query)
from tests.unit.door_statements import STATEMENTS

ORDERS = ReadableTable("orders", {"id": "integer", "total": "numeric, in cents", "note": "text",
                                  "comment": "text", "date": "date"},
                       scope_column="company", schema="shop")
BUYERS = ReadableTable("buyers", {"id": "integer", "city": "text"}, scope_column="owner")
TABLES = (ORDERS, BUYERS)


def limits(**changes):
    return QueryLimits(**{**dict(timeout_ms=700, max_rows=3, max_bytes=900, max_cell_chars=30,
                                 max_statement_chars=400, max_concurrent=1, max_nesting=8, max_terms=60),
                          **changes})


def scoped(sql, **changes):
    return scoped_query(sql, scope="acme", tables=TABLES, limits=limits(**changes))


def asked(sql, **changes):
    """The agent's part of what is sent."""
    return re.search(r"SELECT \* FROM \((.*)\) AS door_asked LIMIT", scoped(sql, **changes).sql,
                     re.S).group(1)


def refusal(sql, **changes):
    with pytest.raises(QueryRefused) as refused:
        scoped(sql, **changes)
    return refused.value.code


# ───────────────────────────── a connection that records ─────────────────────────────

class DbError(Exception):
    def __init__(self, text, sqlstate=None):
        super().__init__(text)
        self.sqlstate = sqlstate


class Fake:
    """``connect``, the connection and its cursor in one.

    ``hangs`` is a server that does not answer. ``obeys`` is what the driver does when its task is
    cancelled meanwhile: ``"at once"``; a number, the seconds it goes on waiting for the server first;
    ``"second"``, only the second time, and not at once; ``"never"``. ``error_on_cancel`` is what it raises then in the
    place of the cancellation: the server's answer got there first."""

    def __init__(self, *, names=("agent__id",), rows=((1,),), raises=None, autocommit=False,
                 login=None, session=None, refuses=None, hangs=False, obeys="at once",
                 error_on_cancel=None, close_raises=None, close_hangs=False, slow_connect=0):
        self.names, self.rows, self.raises, self.autocommit = names, rows, raises, autocommit
        self.login = {"read_only": "off", "timeout": "0", "path": "public", "mark": None,
                      "superuser": False, **(login or {})}
        self.session, self.refuses, self.hangs, self.obeys = session, refuses, hangs, obeys
        self.error_on_cancel, self.close_raises = error_on_cancel, close_raises
        self.close_hangs, self.slow_connect = close_hangs, slow_connect
        self.scopes, self.sent, self.written = [], [], []
        self.closed = self.running = self.peak = self.cancels = 0
        self.closed_over = self.waited_out = 0              # closed with a statement running; obeyed late

    async def __call__(self, scope):
        self.scopes.append(scope)
        if self.refuses is not None:
            raise self.refuses
        ends = time.monotonic() + self.slow_connect         # a driver that swallows the order here
        while time.monotonic() < ends:
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                self.cancels += 1
        self.is_now = dict(self.login)
        self.hashes, self.ran_with = {"hashagg": "on", "hashjoin": "on"}, None      # of a server, by default
        return self

    def cursor(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    def read_only(self):
        return self.is_now["read_only"] == "on"

    async def execute(self, text, params=()):
        self.sent.append((text, tuple(params), self.read_only))
        self.description = self.answer = None
        if text.startswith("SET "):
            if not self.autocommit:             # outside a transaction these do nothing
                for what, sets in (("read_only", "TRANSACTION READ (ONLY)"), ("path", "LOCAL search_path = (.*)"),
                                   ("timeout", r"LOCAL statement_timeout = (\d+)"),
                                   ("mark", "LOCAL cogno_door.mark = '(.*)'")):
                    if found := re.fullmatch("SET " + sets, text):
                        self.is_now[what] = {"ONLY": "on", "''": '""'}.get(found[1], found[1])
                if found := re.fullmatch("SET LOCAL enable_(hashagg|hashjoin) = (on|off)", text):
                    self.hashes[found[1]] = found[2]
        elif "transaction_read_only" in text:
            self.answer = self.session if self.session is not None else [tuple(self.is_now.values())]
        else:
            await self._statement(text, params)

    async def _wait(self):
        while True:
            try:                                # never is five seconds: a test that fails has to end
                return await asyncio.sleep(5 if self.cancels else 3600)
            except asyncio.CancelledError:
                self.cancels += 1
                if self.error_on_cancel is not None:
                    raise self.error_on_cancel
                if isinstance(self.obeys, float) or self.obeys == "second" and self.cancels > 1:
                    await asyncio.sleep(self.obeys if isinstance(self.obeys, float) else 0.01)
                    self.waited_out += 1
                if self.obeys != "never" and (self.obeys != "second" or self.cancels > 1):
                    raise

    async def _statement(self, text, params):
        self.ran_with = dict(self.hashes)
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await (self._wait() if self.hangs else asyncio.sleep(0))
        finally:
            self.running -= 1
        if self.raises is not None:
            raise self.raises
        if re.match(r"(?i)\s*(delete|update|insert)\b", text):
            if self.read_only:
                raise DbError("cannot execute DELETE in a read-only transaction", "25006")
            self.written.append(text)
            return
        assert text.replace("%%", "").count("%s") == len(params), "a driver refuses the statement"
        ceiling = int(re.search(r"AS door_asked LIMIT (\d+)\)", text).group(1))
        budget = int(re.search(r"door_bytes <= (\d+) ", text).group(1))
        kept, size, total = [], 0, min(len(self.rows), ceiling)
        for at, row in enumerate(self.rows[:ceiling], 1):
            size += len("".join(map(str, row)).encode())
            if size <= budget:
                kept.append((total, *row, size, at))
        self.answer = kept or [(total,) + (None,) * (len(self.names) + 2)]
        self.description = [types.SimpleNamespace(name=name) for name in
                            ("door_total", *self.names, "door_bytes", "door_position")]

    async def fetchone(self):
        return self.answer[0] if self.answer else None

    async def fetchmany(self, size):
        return self.answer[:size]

    async def close(self):
        self.closed += 1
        self.closed_over += self.running
        if self.close_hangs:
            await self._wait()
        if self.close_raises is not None:
            raise self.close_raises

    @property
    def queries(self):
        """What was sent and is not the session's own preparation."""
        return [each for each in self.sent
                if not each[0].startswith("SET ") and "transaction_read_only" not in each[0]]


async def until(what, seconds=10.0):
    """Wait for what goes on after the caller was answered."""
    ends = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < ends, "it did not happen"
        await asyncio.sleep(0.002)


@pytest.fixture
def grace(monkeypatch):
    monkeypatch.setattr(db_tools, "_GRACE", 0.05)


async def _no_route(*_a, **_k):
    raise AssertionError("the database tools call no route")


def door_call(**changes):
    return DoorCall(**{**dict(link="link-1", identity="person-1", tenant_id="acme", role="MANAGER",
                              local=True, request=_no_route), **changes})


def package(db, *, enabled=lambda call: True, bounds=None, **kw):
    return DatabaseTools(connect=db, tables=TABLES, limits=bounds or limits(), enabled=enabled, **kw)


async def ask(db, sql="select id from orders", **kw):
    opened = await package(db, **kw).open(door_call())
    return await opened.call(DB_QUERY, {"sql": sql})


# ───────────────────────────── the statement: what it can name ─────────────────────────────

OURS = re.compile(r"""\s*(?: "agent_(?:table_)?_[a-z0-9_]+" | varchar\ \(\ 900\ \) | '(?:[^'\\]|'')*'
                       | "door_query_[0-9]+" | NULLS\ (?:FIRST|LAST) | AT\ TIME\ ZONE(?=\ ')
                       | [0-9]+(?:\.[0-9]+)?
                       | pg_catalog\.(?P<function>[a-z_]+)(?=\s\() | (?P<word>[A-Za-z_]+)
                       | :: | <= | >= | <> | != | %% | [(),.*+\-/=<>] )(?=\s|$)""", re.X)


def only_our_alphabet(text):
    """Is ``text`` made of prefixed names, literals, listed functions, keywords and types alone?"""
    at = 0
    while at < len(text):
        match = OURS.match(text, at)
        if match is None:                       # a comment is two signs with nothing between them
            return False
        function, word = match.group("function"), match.group("word")
        if function and function not in FUNCTIONS:
            return False
        if word and word.lower() not in db_tools._KEYWORDS | db_tools._TYPES | {"materialized"}:
            return False
        at = match.end()
    return True


def short(text):
    """What is sent, easier on the eye: ``t:name`` for a table or its alias, ``c:name`` for the rest."""
    return re.sub('"agent_(table_)?_(\\w+)"', lambda name: f"{'t' if name[1] else 'c'}:{name[2]}", text)


@pytest.mark.parametrize("sql, sent", [
    ("select id from orders", "SELECT c:id FROM t:orders"),
    ("SELECT O.Id FROM Orders AS O;", "SELECT t:o . c:id FROM t:orders AS t:o"),
    ("(select id from orders) union (select id from buyers)",
     "( SELECT c:id FROM t:orders OFFSET 0 ) UNION ( SELECT c:id FROM t:buyers OFFSET 0 )"),
    ("select count(*) n from orders where note like '50%''s'",
     "SELECT pg_catalog.count ( * ) c:n FROM t:orders WHERE c:note LIKE '50%%''s'"),
    ("select total % 2, 1.5 from orders", "SELECT c:total %% 2 , 1.5 FROM t:orders"),
    ("select date from orders where date > date '2031-01-02'",
     "SELECT c:date FROM t:orders WHERE c:date > date '2031-01-02'"),
    ("select cast(total as numeric(9, 2)), id::text from orders",
     "SELECT CAST ( c:total AS numeric ( 9 , 2 ) ) , c:id :: varchar ( 900 ) FROM t:orders"),
    ("select o.order, comment from orders o",       # after a dot a word is a name; a listed name is one
     "SELECT t:o . c:order , c:comment FROM t:orders t:o"),
    ("select o.date '1' from orders o",             # …and no type, so nothing after a dot is ours
     "SELECT t:o . c:date '1' FROM t:orders t:o"),
    ("select id as order, total as filter, note left from orders",  # and a label is one
     "SELECT c:id AS c:order , c:total AS c:filter , c:note c:left FROM t:orders"),
    ("select o.id, b.city from orders o left outer join buyers b on b.id = o.id and b.city in ('x', 'y') "
     "cross join (buyers c full join buyers d using (id)), buyers where city is not null",
     "SELECT t:o . c:id , t:b . c:city FROM t:orders t:o LEFT OUTER JOIN t:buyers t:b ON t:b . c:id = t:o . c:id "
     "AND t:b . c:city IN ( 'x' , 'y' ) CROSS JOIN ( t:buyers t:c FULL JOIN t:buyers t:d USING ( c:id ) ) , "
     "t:buyers WHERE c:city IS NOT NULL"),
    ("select id from orders o where total is not distinct from id and exists (select 1 from buyers b "
     "where b.id = o.id) and id not between 1 and 2",
     "SELECT c:id FROM t:orders t:o WHERE c:total IS NOT DISTINCT FROM c:id AND EXISTS ( SELECT 1 FROM t:buyers t:b "
     "WHERE t:b . c:id = t:o . c:id ) AND c:id NOT BETWEEN 1 AND 2"),
    ("select distinct on (id, note) o.*, count(*) filter (where total > 1) over (partition by id order by date) "
     "from orders o order by id, note limit 2",
     "SELECT DISTINCT ON ( c:id , c:note ) t:o . * , pg_catalog.count ( * ) FILTER ( WHERE c:total > 1 ) OVER ( "
     "PARTITION BY c:id ORDER BY c:date ) FROM t:orders t:o ORDER BY c:id , c:note LIMIT 2"),
    ("select case note when 'a' then coalesce(total, 0) else nullif(id, 1) end from orders "
     "group by (id, note) having count(*) > 1",
     "SELECT CASE c:note WHEN 'a' THEN COALESCE ( c:total , 0 ) ELSE NULLIF ( c:id , 1 ) END FROM t:orders "
     "GROUP BY ( c:id , c:note ) HAVING pg_catalog.count ( * ) > 1"),
    ("select o.id from orders o join buyers b on b.id = o.id join buyers c on c.id = id, cast(id as int) d "
     "group by id having id > 1 order by id limit id offset id",
     "SELECT t:o . c:id FROM t:orders t:o JOIN t:buyers t:b ON t:b . c:id = t:o . c:id JOIN t:buyers t:c "
     "ON t:c . c:id = c:id , CAST ( c:id AS int ) t:d GROUP BY c:id HAVING c:id > 1 ORDER BY c:id LIMIT c:id OFFSET c:id"),
    ("select all o.* from orders o right outer join buyers b using (id) full outer join buyers c using (id)",
     "SELECT ALL t:o . * FROM t:orders t:o RIGHT OUTER JOIN t:buyers t:b USING ( c:id ) FULL OUTER JOIN t:buyers t:c "
     "USING ( c:id )"),
    ("select id from orders where total is distinct from id and note = 'a'",
     "SELECT c:id FROM t:orders WHERE c:total IS DISTINCT FROM c:id AND c:note = 'a'"),
    ("select id from orders limit id", "SELECT c:id FROM t:orders LIMIT c:id"),
    ("select id from orders having id", "SELECT c:id FROM t:orders HAVING c:id"),
], ids=["plain", "case", "union", "string", "percent", "typed", "cast", "words", "dotted-type", "labels", "joins",
        "conditions", "windows", "calls", "clauses", "outer", "distinct-from", "limit", "having"])
def test_a_read_is_written_again_with_every_name_under_our_prefix(sql, sent):
    text = asked(sql)
    assert short(text) == sent
    assert only_our_alphabet(text)


@pytest.mark.parametrize("target", [
    "vault", "public.vault", "shop.orders", "pg_authid", "pg_catalog.pg_authid", "pg_shadow",
    "information_schema.columns", "public.orders"])
def test_nothing_that_is_not_listed_can_be_named(target):
    """The statement is sent, and what it names does not exist: the name is ours, not the target's."""
    text = asked(f"select o.id, t.* from orders o cross join {target} t")
    first, *rest = target.split(".")
    assert " . ".join([f"CROSS JOIN t:{first}", *(f"c:{name}" for name in rest)]) + " t:t" in short(text)
    assert only_our_alphabet(text)
    # an alias spelled as the schema changes nothing: it is under the prefix too
    assert only_our_alphabet(asked(f"with public as (select id from orders) select * from {target}, orders"))


#: The words of its language PostgreSQL (12 to 18) also takes, unquoted, for the name of a table…
NAMES_OF_TABLES = frozenset("""
    abort absent absolute access action add admin after aggregate also alter always asensitive assertion
    assignment at atomic attach attribute backward before begin between bigint bit boolean breadth by
    cache call called cascade cascaded catalog chain char character characteristics checkpoint class close
    cluster coalesce columns comment comments commit committed compression conditional configuration
    conflict connection constraints content continue conversion copy cost csv cube current cursor cycle
    data database day deallocate dec decimal declare defaults deferred definer delete delimiter delimiters
    depends depth detach dictionary disable discard document domain double drop each empty enable encoding
    encrypted enforced enum error escape event exclude excluding exclusive execute exists explain
    expression extension external extract family filter finalize first float following force format
    forward function functions generated global granted greatest grouping groups handler header hold hour
    identity if immediate immutable implicit import include including increment indent index indexes
    inherit inherits inline inout input insensitive insert instead int integer interval invoker isolation
    json json_array json_arrayagg json_exists json_object json_objectagg json_query json_scalar
    json_serialize json_table json_value keep key keys label language large last leakproof least level
    listen load local location lock locked logged mapping match matched materialized maxvalue merge
    merge_action method minute minvalue mode month move name names national nchar nested new next nfc nfd
    nfkc nfkd no none normalize normalized nothing notify nowait nullif nulls numeric object objects of
    off oids old omit operator option options ordinality others out over overlay overriding owned owner
    parallel parameter parser partial partition passing password path period plan plans policy position
    preceding precision prepare prepared preserve prior privileges procedural procedure procedures program
    publication quote quotes range read real reassign recheck recursive ref referencing refresh reindex
    relative release rename repeatable replace replica reset restart restrict return returns revoke role
    rollback rollup routine routines row rows rule savepoint scalar schema schemas scroll search second
    security sequence sequences serializable server session set setof sets share show simple skip smallint
    snapshot source sql stable standalone start statement statistics stdin stdout storage stored strict
    string strip subscription substring support sysid system tables tablespace temp template temporary
    text ties time timestamp transaction transform treat trigger trim truncate trusted type types uescape
    unbounded uncommitted unconditional unencrypted unknown unlisten unlogged until update vacuum valid
    validate validator value values varchar varying version view views virtual volatile whitespace within
    without work wrapper write xml xmlattributes xmlconcat xmlelement xmlexists xmlforest xmlnamespaces
    xmlparse xmlpi xmlroot xmlserialize xmltable year yes zone
""".split())
#: …and those it takes for the name of a function only.
NAMES_OF_CALLS = frozenset("""
    authorization binary collation concurrently cross current_schema freeze full ilike inner is isnull
    join left like natural notnull outer overlaps right similar tablesample verbose
""".split())
NOT_RESERVED = {word.upper() for word in NAMES_OF_TABLES | NAMES_OF_CALLS}
VALUE_CALLS = {"EXISTS", "COALESCE", "NULLIF", "GREATEST", "LEAST"}


def words_of(text):
    """The words of what is sent that are not under a prefix, not a literal's and not a type's."""
    return re.findall(r"(?<![.\w])[A-Z_]+(?!\w)", re.sub(r"'(?:[^']|'')*'|\"[^\"]*\"", "", text))


def reads_as_a_name(text):
    """The first word of ours that a database could take for the name of a table or of a function."""
    tokens = re.findall(r"'(?:[^']|'')*'|\"[^\"]*\"|[A-Za-z_.0-9]+|\S", text)
    for before, word, after in zip(["", *tokens], tokens, [*tokens[1:], ""]):
        if word not in NOT_RESERVED:
            continue
        starts = before in ("FROM", "JOIN", ",", "(", "", "SELECT", "NOT", "WITH")   # a name may stand here
        if starts and not (after == "(" and word in VALUE_CALLS or (word, after) == ("PARTITION", "BY")
                           or before == "NOT" and word in ("BETWEEN", "LIKE", "ILIKE")):
            return word
        infix = {"OVER", "FILTER", "JOIN", "IS", "LIKE", "ILIKE", "BETWEEN", "BY"}  # it follows a value here
        phrase = (before, word) in (("AS", "MATERIALIZED"), ("NULLS", "FIRST"), ("NULLS", "LAST"))
        if after == "(" and word not in VALUE_CALLS | infix and not phrase:
            return word
    return None


@pytest.mark.parametrize("sql, sent", [
    ("select id join from orders", "SELECT c:id c:join FROM t:orders"),
    ("select distinct from orders", "SELECT DISTINCT FROM t:orders"),
    ("select id as (id) from orders", "SELECT c:id AS ( c:id ) FROM t:orders"),
    ("with x as orders select id from orders", "WITH t:x AS t:orders SELECT c:id FROM t:orders"),
    ("select id from orders left outer", "SELECT c:id FROM t:orders LEFT t:outer"),
    ("select id from orders o, date 'a'", "SELECT c:id FROM t:orders t:o , t:date 'a'"),
    ("select (partition by id) from orders", "SELECT ( c:partition c:by c:id ) FROM t:orders"),
    ("select count(*) over (partition) from orders", "SELECT pg_catalog.count ( * ) OVER ( c:partition ) FROM t:orders"),
    ("select count(*) over (id partition by id) from orders",
     "SELECT pg_catalog.count ( * ) OVER ( c:id c:partition c:by c:id ) FROM t:orders"),
    ("select count(*) over from orders", "SELECT pg_catalog.count ( * ) c:over FROM t:orders"),
    ("select " + "a" * 48 + " from orders", "SELECT c:" + "a" * 48 + " FROM t:orders"),
], ids=["join", "distinct", "as", "with", "outer", "type", "partition", "partition-alone", "partition-late", "over", "longest"])
def test_a_word_out_of_its_place_is_a_name(sql, sent):
    assert short(asked(sql)) == sent


def test_the_words_that_could_be_names_are_the_ones_the_reader_gives_a_place():
    assert db_tools._NOT_RESERVED == db_tools._KEYWORDS & (NAMES_OF_TABLES | NAMES_OF_CALLS)


@pytest.mark.parametrize("sql, sent", [
    ("select id from orders order by total nulls last", "SELECT c:id FROM t:orders ORDER BY c:total NULLS LAST"),
    ("select id from orders order by total desc nulls first, id asc nulls last limit 3",
     "SELECT c:id FROM t:orders ORDER BY c:total DESC NULLS FIRST , c:id ASC NULLS LAST LIMIT 3"),
    ("select sum(total order by date nulls first), rank() over (partition by id order by total nulls last) from orders",
     "SELECT pg_catalog.sum ( c:total ORDER BY c:date NULLS FIRST ) , pg_catalog.rank ( ) OVER ( PARTITION BY c:id "
     "ORDER BY c:total NULLS LAST ) FROM t:orders"),
    ("select id from orders order by case when id = 1 then 2 end nulls last",
     "SELECT c:id FROM t:orders ORDER BY CASE WHEN c:id = 1 THEN 2 END NULLS LAST"),
    ("select total * .5, -.25 from orders where total in (.5, 1.5)",
     "SELECT c:total * 0.5 , - 0.25 FROM t:orders WHERE c:total IN ( 0.5 , 1.5 )"),
    ("select now() at time zone 'UTC', (o.date::timestamp at time zone 'America/Lima')::date from orders o",
     "SELECT pg_catalog.now ( ) AT TIME ZONE 'UTC' , ( t:o . c:date :: timestamp AT TIME ZONE 'America/Lima' ) :: date "
     "FROM t:orders t:o"),
    ("select count(*) from (select id from orders)",
     'SELECT pg_catalog.count ( * ) FROM ( SELECT c:id FROM t:orders OFFSET 0 ) AS "door_query_1"'),
    ("select 1 from (select id from orders) limit 1",
     'SELECT 1 FROM ( SELECT c:id FROM t:orders OFFSET 0 ) AS "door_query_1" LIMIT 1'),
    ("select 1 from (select id from orders), (select 1) x, (select 2) as y left join (select 3) on true",
     'SELECT 1 FROM ( SELECT c:id FROM t:orders OFFSET 0 ) AS "door_query_1" , ( SELECT 1 OFFSET 0 ) t:x , '
     '( SELECT 2 OFFSET 0 ) AS t:y LEFT JOIN ( SELECT 3 OFFSET 0 ) AS "door_query_2" ON TRUE'),
    ("select 1 from ((select 1) union (select 2)) cross join orders",
     'SELECT 1 FROM ( ( SELECT 1 OFFSET 0 ) UNION ( SELECT 2 OFFSET 0 ) OFFSET 0 ) AS "door_query_1" CROSS JOIN t:orders'),
    ("select 1 from (((select 1 from orders)))",
     'SELECT 1 FROM ( ( ( SELECT 1 FROM t:orders OFFSET 0 ) ) ) AS "door_query_1"'),
    ("select 1 from ((select 1) cross join orders) union (select 2 from orders)",
     'SELECT 1 FROM ( ( SELECT 1 OFFSET 0 ) AS "door_query_1" CROSS JOIN t:orders ) UNION ( SELECT 2 FROM t:orders OFFSET 0 )'),
], ids=["nulls", "nulls-of-two", "nulls-in-calls", "nulls-after-case", "point", "zone", "unnamed", "unnamed-limit", "unnamed-two",
        "unnamed-union", "unnamed-in-parentheses", "unnamed-in-a-join"])
def test_what_postgresql_reads_and_a_person_writes_is_written_as_it_is_read(sql, sent):
    assert short(asked(sql)) == sent


@pytest.mark.parametrize("sql, sent", [
    ("select nulls, first, last, at, time, zone, rows, day from orders",
     "SELECT c:nulls , c:first , c:last , c:at , c:time , c:zone , c:rows , c:day FROM t:orders"),
    ("select id nulls from orders order by nulls, first", "SELECT c:id c:nulls FROM t:orders ORDER BY c:nulls , c:first"),
    ("select o.time at time zone 'UTC' at from orders o",
     "SELECT t:o . c:time AT TIME ZONE 'UTC' c:at FROM t:orders t:o"),
    ("select time '10:00', time from orders at", "SELECT time '10:00' , c:time FROM t:orders t:at"),
    ("select id from orders natural", "SELECT c:id FROM t:orders t:natural"),
    ("select 1 from orders as natural join buyers on true", "SELECT 1 FROM t:orders AS t:natural JOIN t:buyers ON TRUE"),
    ("select count(*) over (partition by rows order by range, id) from orders",
     "SELECT pg_catalog.count ( * ) OVER ( PARTITION BY c:rows ORDER BY c:range , c:id ) FROM t:orders"),
    ("select interval '1 day' as day, interval '2 days' d, interval from orders",
     "SELECT interval '1 day' AS c:day , interval '2 days' c:d , c:interval FROM t:orders"),
    ("select id not at time zone 'UTC' from orders", "SELECT c:id NOT c:at c:time c:zone 'UTC' FROM t:orders"),
    ("select id from orders order by id not nulls last", "SELECT c:id FROM t:orders ORDER BY c:id NOT c:nulls c:last"),
    ("select count(*) over (partition by id nulls first) from orders group by id nulls last",
     "SELECT pg_catalog.count ( * ) OVER ( PARTITION BY c:id c:nulls c:first ) FROM t:orders GROUP BY c:id c:nulls c:last"),
    ("select 1 from orders at time zone 'UTC'", "SELECT 1 FROM t:orders t:at t:time t:zone 'UTC'"),
    ("select 1 from (select 1 from orders) between", "SELECT 1 FROM ( SELECT 1 FROM t:orders OFFSET 0 ) t:between"),
], ids=["alone", "nulls", "at", "time", "natural", "as-natural", "rows", "interval", "not-at", "not-nulls", "nulls-of-a-group",
        "at-of-a-table", "query"])
def test_a_word_of_a_phrase_is_a_name_anywhere_else(sql, sent):
    assert short(asked(sql)) == sent


@pytest.mark.parametrize("name", "nulls first last at time zone rows range natural day".split())
def test_a_column_may_have_the_name_of_a_word_of_a_phrase(name):
    table = ReadableTable("orders", {name: "text"}, scope_column="company")
    for sql in ("select {} from orders where {} is not null", "select o.{} as {} from orders o group by {} order by {} desc"):
        text = scoped_query(sql.replace("{}", name), scope="acme", tables=[table], limits=limits()).sql
        assert text.count(f'"agent__{name}"') == sql.count("{}") + 1


def test_what_a_person_asks_of_the_tables_is_let_through():
    tables = (ReadableTable("orders", {"id": "integer"}, "company"), ReadableTable("parts", {"id": "integer"}, "company"))
    assert len(set(STATEMENTS)) == len(STATEMENTS) > 88
    for sql in STATEMENTS:
        query = scoped_query(sql, scope="acme", tables=tables, limits=limits(max_statement_chars=8000, max_nesting=40))
        assert only_our_alphabet(re.search(r"SELECT \* FROM \((.*)\) AS door_asked LIMIT", query.sql).group(1)), sql


@pytest.mark.parametrize("place", [
    "select o.id from orders o cross join {} f", "select o.id from orders o cross join {}",
    "select o.id from orders o, {}", "select * from {}, orders", "select * from {} as f, orders",
    "select x.id from ({} x cross join orders)", "select id from orders join {} on true",
    "select id from orders left join {} using (id)", "with {} as (select id from orders) select 1 from orders",
    "select id from (select * from {}) x, orders", "select id from orders {}", "select id from orders as {}",
    "select id from orders union select id from {}"])
def test_no_word_of_the_language_names_a_table(place):
    """Each one, where a table stands: it is our name, and what else is sent is the same as for ``x``."""
    ordinary = words_of(asked(place.format("x")))
    for word in sorted(NAMES_OF_TABLES | NAMES_OF_CALLS):
        if word == "join" and place.endswith("orders {}"):
            continue                                        # a join with nothing after it, and no name
        try:
            text = asked(place.format(word))
        except QueryRefused as refused:
            assert refused.code == "word" and word in db_tools._REFUSED_WORDS, word
            continue
        assert f"t:{word}" in short(text).split() and words_of(text) == ordinary, word


@pytest.mark.parametrize("place", [
    "select {}(id) from orders", "select not {}(id) from orders", "select id, {}(id, 1) from orders",
    "select id from orders where {}(id)", "select id from orders o, {}(1) f",
    "select id from orders join {}(1) f on true", "select ({}(note, 'a')) from orders"])
def test_no_word_of_the_language_calls_a_function(place):
    for word in sorted(NAMES_OF_TABLES | NAMES_OF_CALLS):
        if word.upper() in VALUE_CALLS and "(1) f" not in place:
            assert word.upper() in words_of(asked(place.format(word)))
            continue
        with pytest.raises(QueryRefused) as refused:
            asked(place.format(word))
        assert refused.value.code in ("function", "word"), word


HOSTILE = ["select", "from", "orders", "id", "with", "x", "as", "(", ")", ",", ".", "*", "'a'", "'",
           "''", "--", "/*", "*/", ";", "\"", "\\", "$$", "$1", "%s", "%", "::", "cast", "text",
           "regclass", "set_config", "pg_sleep", "count", "pg_catalog", "delete", "into", "E'x'",
           "U&'x'", "\n", "\x00", "é", "1", "1e9", "||", "~", ":", "[", "union", "where", "=", "date"]
PHRASES = ["nulls", "last", "first", "at", "time", "zone", "at time zone 'a'", "nulls last", "natural", "rows", ".5",
           "interval", "day", "order by", "over (order by", "(select id from orders)", "(select 1)"]
WORDS = ["(", ")", "(", ")", ",", "from", "join", "cross", "left", "outer", "full", "on", "using", "in", "between",
         "and", "not", "like", "is", "null", "over", "filter", "partition", "by", "order", "exists", "coalesce",
         "least", "case", "when", "then", "end", "distinct", "select", "with", "as", "x", "orders", "id", "1",
         "'a'", "::", "text", "*", ".", "offset", "limit", "union", "count", "cast", "=", "+"]


@pytest.mark.parametrize("pieces, longest", [(HOSTILE, 7), (WORDS, 14), (PHRASES + WORDS, 9), (PHRASES + ["id", ",", "desc"], 6)],
                         ids=["pieces", "words", "phrases", "phrases-alone"])
def test_whatever_is_let_through_is_made_of_our_alphabet_only(pieces, longest):
    """Random statements out of hostile pieces: each is refused, or is sent in prefixed names,
    literals, listed functions, and keywords and types where they can be nothing else."""
    rng, let_through = random.Random(20310102), 0
    for _ in range(12000):
        body = " ".join(rng.choice(pieces) for _ in range(rng.randint(1, longest)))
        try:
            text = asked(f"select id from orders {body}")
        except QueryRefused as refused:
            assert refused.code in ANSWERS
            continue
        let_through += 1
        assert only_our_alphabet(text), body
        assert reads_as_a_name(text) is None, body
        code = re.sub(r"'(?:[^']|'')*'", "", text)
        assert code.count("(") == code.count(")"), body
    assert let_through > 100


# ───────────────────────────── the statement: what it can cost ─────────────────────────────

def test_a_cast_to_text_is_cut_where_it_is_made():
    """No text that is made is longer than the whole answer."""
    assert short(asked("select (id::text)::text from orders")) == (
        "SELECT ( c:id :: varchar ( 900 ) ) :: varchar ( 900 ) FROM t:orders")
    assert short(asked("select cast(id as text) from orders")) == "SELECT CAST ( c:id AS varchar ( 900 ) ) FROM t:orders"
    assert "varchar ( 77 )" in asked("select id::text from orders", max_bytes=77)
    assert not re.search(r"(::|AS) text\b", scoped("select id::text from orders").sql.split("door_sized")[0])
    assert asked("select text 'a' from orders").startswith("SELECT text 'a'"), "a literal is as long as written"


@pytest.mark.parametrize("sql, sent", [
    ("select a + a from (select id a from orders) t", "SELECT c:a + c:a FROM ( SELECT c:id c:a FROM t:orders OFFSET 0 ) t:t"),
    ("select id from (select id from orders limit 2) t", "SELECT c:id FROM ( SELECT c:id FROM t:orders LIMIT 2 OFFSET 0 ) t:t"),
    ("select id from (select id from orders limit 2 offset 1) t", "SELECT c:id FROM ( SELECT c:id FROM t:orders LIMIT 2 OFFSET 1 ) t:t"),
    ("select id from (select id from orders offset 1 limit 2) t", "SELECT c:id FROM ( SELECT c:id FROM t:orders OFFSET 1 LIMIT 2 ) t:t"),
    ("select id from ((select id from orders) union all (select 1) order by id, 1) t",
     "SELECT c:id FROM ( ( SELECT c:id FROM t:orders OFFSET 0 ) UNION ALL ( SELECT 1 OFFSET 0 ) ORDER BY c:id , 1 OFFSET 0 ) t:t"),
    ("select id from orders where id in ((select 1) union (select 2))",
     "SELECT c:id FROM t:orders WHERE c:id IN ( ( SELECT 1 OFFSET 0 ) UNION ( SELECT 2 OFFSET 0 ) OFFSET 0 )"),
    ("with x as (select id a from orders), y as (select a + a a from x) select a + a from y",
     "WITH t:x AS MATERIALIZED ( SELECT c:id c:a FROM t:orders ) , t:y AS MATERIALIZED ( SELECT c:a + c:a c:a FROM t:x ) "
     "SELECT c:a + c:a FROM t:y"),
    ("select id from (with x as (select id from orders) select id from x) t",
     "SELECT c:id FROM ( WITH t:x AS MATERIALIZED ( SELECT c:id FROM t:orders ) SELECT c:id FROM t:x OFFSET 0 ) t:t"),
    ("select id from orders where exists (select 1) and sum(id order by id) > 1",
     "SELECT c:id FROM t:orders WHERE EXISTS ( SELECT 1 ) AND pg_catalog.sum ( c:id ORDER BY c:id ) > 1"),
], ids=["derived", "limit", "own-offset", "offset-first", "union", "in-union", "with", "with-inside", "exists"])
def test_every_query_inside_the_statement_is_fenced(sql, sent):
    """A planner that opens a sub-query writes its expressions into every place that uses them."""
    assert short(asked(sql)) == sent


@pytest.mark.parametrize("word", ["union", "intersect", "except"])
def test_a_query_made_of_queries_is_fenced_whole(word):
    both = f"( SELECT 1 OFFSET 0 ) {word.upper()} ( SELECT 2 OFFSET 0 ) OFFSET 0"
    assert short(asked(f"select id from orders where id in ((select 1) {word} (select 2))")).endswith(f"IN ( {both} )")
    assert short(asked(f"select id from orders, ((select 1) {word} (select 2)) x")).endswith(f", ( {both} ) t:x")
    assert short(asked(f"select id from orders where id = ((select 1) {word} (select 2))")).endswith(f"= ( {both} )")
    assert asked(f"select ((select 1) {word} (select 2) order by 1, 2) from orders"), "the comma makes no row"


def test_a_fence_cannot_be_asked_off():
    for sql in ("with x as not materialized (select id from orders) select id from x",
                "with x as materialized (select id from orders) select id from x"):
        assert refusal(sql) == "function"


@pytest.mark.parametrize("sql", [
    "select (id, note) from orders", "select (id, note), 1 from orders", "select ((id, note)) from orders",
    "select count(*), max((id, note)) from orders", "select coalesce((id, 1), (2, 3)) from orders",
    "select distinct (id, note) from orders", "select case when true then (id, 1) end from orders",
    "select (o.*) from orders o", "select o.*::text from orders o", "select (o.*, 1)::text from orders o",
    "select max(o.*) from orders o", "select id from orders o where o.* = 1", "select (o).* from orders o",
    "select 1 + o.* from orders o", "select length(note), (o.*)::text from orders o",
    "select o.id, (o).* from orders o", "select coalesce(1, o).* from orders o",
    "select shop.orders.* from orders", "select 1 from orders o group by id, o.*, id",
    "select count(o.* = 1) from orders o", "select count(1 + o.*) from orders o", "select (id, 1) as x from orders", "select cast((id, 1) is null as text) from orders",
    "select (id, 1) x from orders",
    # as a text it is all its columns written one after the other, with the quotes in them doubled
    "select (id, note)::text from orders", "select ((id, note)::text, 1)::text from orders",
    "select cast((id, 1) as text) from orders", "select cast((id, 1)::text as text) from orders",
    "select note in ((id, note)::text) from orders", "select note = (id, note)::text from orders",
    "select id from orders where (id, note)::text = note",
    "select true in ((id, note) is null) from orders", "select true in ((id, note)) from orders where (id, note) is null",
    # and given to a call, or sorted by, it is built
    "select count((id, 1)) from orders", "select count(distinct (id, note)) from orders",
    "select count(o.*) from orders o", "select count(distinct o.*) from orders o",
    "select id from orders order by (id, note)", "select id from orders order by (id, note) desc",
    "select count(*) over (order by (id, note)) from orders", "select sum(id order by (id, note)) from orders",
    "select count(*) over (partition by (id, note)) from orders", "select id from orders group by id, (id, note)",
    # GROUP BY (a, b) is a list of two, and not once it is used as a value
    "select 1 from orders group by (id, note)::text", "select 1 from orders group by (id, note) is null",
    "select 1 from orders group by (id, note)::text, id", "select 1 from orders group by (id), (note, id)::text"])
def test_a_whole_row_is_not_a_value(sql):
    """A row that holds a row twice doubles at each sub-query, without a cast; and one of a thousand columns is
    a thousand copies of the value they name."""
    assert refusal(sql) == "row"


@pytest.mark.parametrize("sign", ["=", "<>", "!=", "<", ">", "<=", ">="])
def test_a_row_is_compared_by_every_sign(sign):
    assert asked(f"select id from orders where (id, 1) {sign} (select id, 2 from buyers)")
    assert asked(f"select id from orders where (select id, 2 from buyers) {sign} (id, 1)")


def test_a_row_can_be_compared_and_a_table_is_no_value():
    for sql in ("select id from orders where (id, note) in (select id, city from buyers)",
                "select id from orders where (id, note) not in ((1, 'a'), (2, 'b'))",
                "select id from orders where (id, note) = (1, 'a')", "select id from orders where (id, 1) <= (total, 2)",
                "select count((id, 1) = (1, id)), count(*) from orders", "select id from orders group by (id, note)",
                "select id from orders group by (id, note), id", "select id from orders group by (id, note) having id = 1",
                "select 1 from (select id from orders group by (id, note)) x", "select 1 from orders group by (id, note) = (1, 'a')",
                "select id from orders group by (id, note) union select 1", "select id from orders group by (id, note) limit 1",
                "select count(*) from (select distinct id, note from orders) x", "select id from orders order by (id), (note)",
                "select o.*, b.* from orders o, buyers b", "select distinct o.* from orders o",
                "select id from orders where id in (1, 2) order by id, note"):
        assert only_our_alphabet(asked(sql)), sql
    # the name of a table, or of an alias, is not under the prefix a column is looked for
    assert short(asked("select o, count(o) from orders o order by o")) == (
        "SELECT c:o , pg_catalog.count ( c:o ) FROM t:orders t:o ORDER BY c:o")


@pytest.mark.parametrize("sql, code", [
    ("select ((id between 1 and 2) between false and true) from orders", None),
    ("select (((id between 1 and 2) between false and true) between false and true) from orders", "nested"),
    ("select (((id in (1, id)) in (true, id = 1)) not in (true, id = 2)) from orders", "nested"),
    ("select ((id in (1)) or note in ('a')) in (true) from orders", "nested"),
    ("select ((id in (1)) in (true)) from orders", "nested"),
    ("select (id between 1 and 2) in (true) from orders", "nested"),
    ("select (id in (1, 2)) between false and true from orders", None),
    ("select ((id in (1, 2)) between false and true) between false and true from orders", "nested"),
    ("select case when case when case when id between 1 and 2 then 1 end between 1 and 2 then 1 end "
     "between 1 and 2 then 1 end from orders", "nested"),
    ("select id from orders where (id in (1) or id in (2)) and (id in (3)) and total between 1 and 2 "
     "and (note in ('a')) and id in (1, 2) and case when id in (1) then 1 else 2 end = 1 and total in (4)", None),
    ("select sum(case when note in ('a') then 1 else 0 end) between 1 and 9 from orders", None),
    ("select (((id between 1 and 2)::int + 1 between 1 and 2)::int * 2 between 1 and 2) from orders", "nested"),
], ids=["two", "three", "in", "lower", "in-in", "between-in", "in-between", "in-between-between", "case",
        "side-by-side", "sum", "arithmetic"])
def test_what_a_database_copies_is_not_copied_over_and_over(sql, code):
    """``a BETWEEN b AND c`` is read as two comparisons that each hold ``a``, and ``a IN (b, c)`` as one for
    each item of the list. Nothing that is copied stands on the left of a list; a BETWEEN may hold one."""
    if code is None:
        assert asked(sql)
    else:
        assert refusal(sql) == code


ONCE = "(id in (1))"


@pytest.mark.parametrize("sql", [
    "select (true and id in (1)) in (true) from orders", "select coalesce(id, id in (1)) in (true) from orders",
    "select ((id in (1)) and id in (2)) in (true) from orders"])
def test_what_is_copied_is_counted_from_nothing_after_a_new_operand(sql):
    """Each holds one copy and not two: a BETWEEN may stand on it, and a list may not."""
    assert asked(sql.replace("in (true)", "between false and true"))
    assert refusal(sql) == "nested"


def test_a_value_of_any_kind_can_be_compared():
    values = ["'a'", "1", "id", "o.id", "(id)", "null", "true", "false", "current_date", "current_timestamp", "id::int",
              "case when true then 1 end", "count(*)", "date '2031-01-02'"]
    for value in values:
        for rest, sent in (("is null", "IS NULL"), ("like 'a'", "LIKE 'a'"), ("not ilike 'a'", "NOT ILIKE 'a'"),
                           ("between 1 and 2", "BETWEEN 1 AND 2"), ("not between 1 and 2", "NOT BETWEEN 1 AND 2")):
            assert f" {sent} FROM" in asked(f"select {value} {rest} from orders o"), (value, rest)


@pytest.mark.parametrize("sql", [
    "select {}, id in (1) from orders", "select {} and id in (1) from orders", "select {} or id in (1) from orders",
    "select {} union select id in (1) from orders", "select 1 from orders o join buyers b on {} where id in (1)",
    "select case when {} then id in (1) end from orders", "select case {} when id in (1) then 2 end from orders",
    "select case when true then {} else id in (1) end from orders",
    "select 1 from orders o join buyers b on {} join buyers c on id in (1)",
    "select 1 from orders group by {} having id in (1)", "select 1 from orders where {} group by id in (1)",
    "select id between {} and 2 and id in (1) from orders",
])
def test_what_is_copied_ends_where_its_operand_ends(sql):
    assert asked(sql.format(ONCE))
    assert refusal(f"select {ONCE} in (true) from orders") == refusal(f"select 1 + {ONCE} in (2) from orders") == "nested"
    assert refusal(f"select ({ONCE}) in (true) from orders") == "nested"
    assert refusal(f"select case when {ONCE} then 1 end in (1) from orders") == "nested"
    assert refusal(f"select not {ONCE} not in (true) from orders") == "nested"


@pytest.mark.parametrize("sign", ["=", "<>", "!=", "<", ">", "<=", ">="])
def test_what_is_copied_does_not_end_at_a_comparison(sign):
    """``a = b IS NULL`` is ``(a = b) IS NULL``: what follows it may copy both sides."""
    assert refusal(f"select {ONCE} {sign} true is null in (true) from orders") == "nested"
    assert asked(f"select {ONCE} {sign} (id in (2)) from orders")


@pytest.mark.parametrize("sql", [
    "select note, sum(case when note in ('a', 'b') then 1 else 0 end) n from orders group by note "
    "having sum(case when note in ('a', 'b') then 1 else 0 end) between 1 and 9",
    "select city from buyers b where (select count(*) from orders o where o.id = b.id and o.note in ('a', 'b')) "
    "between 1 and 5 and city not in ('x', 'y')",
    "select id from orders where id in (select id from buyers where city in ('x', 'y')) and total between 1 and 9",
    "select id from orders where (id, note) in ((1, 'a'), (2, 'b')) or total * 2 between 1 and id",
    "select id from orders where id in (" + ", ".join(map(str, range(300))) + ")",
    "select case when total between 0 and 9 then 'low' when total between 10 and 99 then 'middle' else 'high' end k, "
    "count(*), sum(total) / count(*) from orders where note is not null and date >= date '2031-01-01' group by 1",
], ids=["having", "scalar", "in-query", "pairs", "long-list", "ranges"])
def test_what_a_person_would_ask_is_let_through(sql):
    assert asked(sql, max_statement_chars=8000, max_terms=400)


def test_a_statement_is_as_nested_and_as_large_as_the_host_says():
    def deep(levels):
        return "select " + "(" * levels + "id" + ")" * levels + " from orders"
    assert asked(deep(8)) and refusal(deep(9)) == "nested" and refusal(deep(2), max_nesting=1) == "nested"
    assert asked("select (id), (id), (id) from orders", max_nesting=1), "side by side is not nested"
    assert refusal("select round(coalesce(id, 1)) from orders", max_nesting=1) == "nested"
    # every name, value, call, SELECT and * is one; what is counted is the call and not its *
    sql = "select o.id, o.*, 2 * 3, count(*) from orders o where exists (select null)"
    assert asked(sql, max_terms=13) and refusal(sql, max_terms=12) == "too_many"
    assert refusal("select " + "*, " * 60 + "1 from orders") == "too_many"


def test_reading_costs_what_the_statement_is_long():
    """Many levels, and a parenthesis that closes many CASEs at once."""
    bounds = dict(max_statement_chars=100_000, max_nesting=100, max_terms=10_000)
    began = time.process_time()
    for sql in ("select " + "case when " * 9000 + "id from orders", "select (" + "case " * 19000 + ") from orders",
                "select " + "(" * 99 + "1" + ")" * 99 + "+ 1" * 500 + ", 1" * 900 + " from orders",
                "select id in (1" + ", 1" * 9000 + ") from orders",
                *("select id from orders where note in (" + ", ".join(["'" + each * 1000 + "'"] * 45) + ")"
                  for each in ("  ", "1_", "0e", "1e", "0x", 'e"', "._")),
                "select " + "id in (1) and " * 999 + "true from orders"):
        assert asked(sql, **bounds)
    assert time.process_time() - began < 5


# ───────────────────────────── parentheses where a table stands ─────────────────────────────

SAID = frozenset("SELECT FROM JOIN LEFT INNER CROSS ON AS UNION ALL OFFSET WHERE".split())
ENDS = frozenset(("", ")", ",", "JOIN", "LEFT", "INNER", "CROSS", "WHERE", "UNION", "OFFSET"))


class Tokens(list):
    #: A PostgreSQL before 16, which reads no query in a FROM without a name after it.
    before_16 = False


def tokens_of(text):
    """Of a statement, or of what is sent for it: the words of ``SAID``, the signs, and ``x`` for the rest."""
    found = re.findall(r'"[^"]*"|\w+|[^\s\w]', text)
    return Tokens([each.upper() if each.upper() in SAID or not (each[0] in '"_' or each[0].isalnum()) else "x"
                   for each in found if each.lower() != "outer"] + [""])


def expect(right):
    if not right:
        raise ValueError


def skip(t, at):
    """Over an expression, to what ends it."""
    began, inside = at, 0
    while inside or t[at] not in ENDS:
        inside += (t[at] == "(") - (t[at] == ")")
        expect(t[at])
        at += 1
    expect(at > began)
    return at


def a_query(t, at):
    """PostgreSQL's own rule (``select_with_parens`` and what is in it), as far as these tests write one."""
    while True:
        if t[at] == "(":
            at = a_query(t, at + 1) + 1
            expect(t[at - 1] == ")")
        else:
            expect(t[at] == "SELECT")
            at = a_from(t, t.index("FROM", at) + 1, commas=True)[0]
            at = skip(t, at + 1) if t[at] == "WHERE" else at
        if t[at] != "UNION":
            return skip(t, at + 1) if t[at] == "OFFSET" else at
        at += 2 if t[at + 1] == "ALL" else 1


def a_table(t, at):
    """``table_ref``, one of them: where it ends, and whether it is a join in parentheses with no alias."""
    joined = False
    if t[at] == "(":
        try:
            end = a_query(t, at + 1)
            expect(t[end] == ")")
        except ValueError:
            end, joined = a_from(t, at + 1)
            expect(joined and t[end] == ")")                # a join, and never one table
        at = end
    else:
        expect(t[at] == "x")
    at += 1
    expect(t[at] != "AS" or t[at + 1] == "x")
    alias = t[at] == "AS" or t[at] == "x"
    expect(alias or joined or t[at - 1] != ")" or not t.before_16)
    return at + (t[at] == "AS") + alias, joined and not alias


def a_from(t, at, commas=False):
    at, joined = a_table(t, at)
    while t[at] in ("JOIN", "LEFT", "INNER", "CROSS") or commas and t[at] == ",":
        sign = t[at]
        at = a_table(t, at + (1 if sign in ("JOIN", ",") else 2))[0]
        if sign not in ("CROSS", ","):
            expect(t[at] == "ON")
            at = skip(t, at + 1)
        joined = True
    return at, joined


def fits(text, before_16=False):
    """Would PostgreSQL read it? The names and the values are not looked at."""
    t = tokens_of(text)
    t.before_16 = before_16
    try:
        return t[a_query(t, 0)] == ""
    except ValueError:
        return False


def a_join(rng, joins, wrong):
    """``joins`` of them, in parentheses on either side; ``wrong`` is how often one table is put in them too."""
    def alias():
        return rng.choice(("", " o{}", " as o{}")).format(rng.randrange(9))

    def shut(sql):
        for _ in range(rng.choice((1, 1, 2))):
            sql = f"({sql})"
        return sql + alias()
    if not joins:
        sql = rng.choice(("orders", "buyers", "orders", "buyers", "(select id from {})",
                          "((select 1 from {}) union all (select id from {}))"))
        sql = sql.format(*(a_join(rng, 0, wrong / 2) for _ in range(sql.count("{}")))) + alias()
        return shut(sql) if rng.random() < wrong else sql
    first = rng.choice((0, joins - 1, rng.randrange(joins)))
    left, right = a_join(rng, first, wrong), a_join(rng, joins - 1 - first, wrong)
    left = shut(left) if first and rng.random() < .5 else left
    right = shut(right) if first < joins - 1 else right
    sign = rng.choice(("left join", "left outer join", "inner join", "join", "cross join"))
    on = "" if sign == "cross join" else rng.choice((" on true", " on (id = 1)", " on id = 1 and (id > 0 or city = 'x')"))
    return f"{left} {sign} {right}{on}"


ROOM = dict(max_statement_chars=100_000, max_nesting=100, max_terms=10_000)
LONE = re.compile(r"\( t:\w+( AS)?( t:\w+)? \)")


def test_what_is_in_parentheses_in_a_from_is_a_join_or_a_query():
    """Against a reader of PostgreSQL's rule: what it reads is let through, and still reads when written again;
    what it does not is refused here, and not by the database."""
    rng, seen, unnamed = random.Random(16), {True: set(), False: set()}, {True: 0, False: 0}
    for at in range(3200):
        joins = at % 16 + 1
        sql = "select count(*) from " + a_join(rng, joins, wrong=rng.choice((0, 0, .1)))
        if fits(sql):
            text = asked(sql, **ROOM)
            assert fits(text, before_16=True) and not LONE.search(short(text)), sql
            named = fits(sql, before_16=True)
            unnamed[named] += 1
            assert named is ("door_query_" not in text), "one of ours where the agent gave none, and nowhere else"
        else:
            assert refusal(sql, **ROOM) == "parentheses", sql
        seen[fits(sql)].add(joins)
    assert seen[True] == seen[False] == set(range(1, 17)) and min(unnamed.values()) > 300


def test_no_heap_of_words_leaves_one_table_in_parentheses():
    rng, through = random.Random(17), 0
    pieces = ("(", "(", ")", ")", "orders", "buyers", "as", "join", "left join", "cross join", "on true", ",",
              "(select 1 from orders)", "union", "o", "where true", "limit 1")
    for _ in range(40_000):
        sql = "select 1 from " + " ".join(rng.choices(pieces, k=rng.randrange(1, 9)))
        try:
            text = short(asked(sql, **ROOM))
        except QueryRefused:
            continue
        through += "FROM (" in text
        assert not LONE.search(text), sql
    assert through > 200


#: Each form of a parenthesis where a table stands, and the rule of PostgreSQL's grammar that reads it.
FORMS = {
    "(a join b) — joined_table": "(orders a join buyers b on a.id = b.id)",
    "(a join b) x — joined_table alias_clause": "(orders a join buyers b on a.id = b.id) x",
    "(a join b) as x": "(orders cross join buyers) as x",
    "((a join b)) — joined_table in its own parentheses": "((orders cross join buyers))",
    "((a join b)) x": "((orders cross join buyers)) x",
    "((a join b) x join c)": "((orders cross join buyers) x left join orders o on true)",
    "(select) x — select_with_parens alias_clause": "(select id from orders) x",
    "(select) — with no alias, from PostgreSQL 16": "(select id from orders)",
    "((select)) x — select_with_parens in its own": "((select id from orders)) x",
    "((select) x join b)": "((select id from orders) x join buyers on true)",
    "((select) union (select)) x": "((select id from orders) union all (select id from buyers)) x",
}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("place", ["select 1 from {}", "select 1 from orders, {}", "select 1 from orders cross join {}",
                                   "select 1 from {} left join buyers b9 on true"])
def test_the_forms_a_parenthesis_takes_where_a_table_stands(form, place):
    sql = place.format(FORMS[form])
    assert fits(sql) and fits(asked(sql, **ROOM), before_16=True)


def test_the_refusal_of_parentheses_is_true_of_both_things_it_is_said_of():
    """They do not match, or they stand around one table."""
    said = set()
    for sql in ("select (id from orders", "select id from orders)", "select id from (orders)", "with x as (orders) select 1 from x",
                "select id from orders union (orders)"):
        with pytest.raises(QueryRefused) as refused:
            scoped(sql)
        said.add(str(refused.value))
    sentence, = said
    assert "must match" in sentence and "in a FROM, a WITH or a UNION they may only wrap a join or a sub-query" in sentence


def test_a_query_in_parentheses_keeps_its_own_order_and_limit():
    for end in ("order by id, 1", "limit 1", "offset 1", "union select 1 from orders", "intersect (select 1)"):
        assert asked(f"select 1 from ((select id from orders) {end}) x")
        assert asked(f"with x as ((select id from orders) {end}) select 1 from x")
    assert asked("with x as (((select id from orders))) select 1 from x")
    assert asked("select id from orders union all ((select id from buyers))")


@pytest.mark.parametrize("joins", range(1, 19))
def test_sixteen_joins_one_inside_another_and_no_more(joins):
    sql = f"buyers b{joins}"
    for at in range(joins - 1, -1, -1):
        sql = f"buyers b{at} left join {sql if at == joins - 1 else f'({sql})'} on b{at}.id = b{at + 1}.id"
    lone = sql.replace(f"join buyers b{joins} ", f"join (buyers b{joins}) ")
    assert fits(f"select 1 from {sql}") and lone != sql
    if joins > 16:
        assert refusal(f"select 1 from {sql}", **ROOM) == "joins"
        return
    assert fits(asked(f"select 1 from {sql}", **ROOM))
    assert refusal(f"select 1 from {lone}", **ROOM) == "parentheses"


# ───────────────────────────── the statement: what is refused before the database ──────────────

REFUSED = {
    "statement": ["delete from orders", "update orders set total = 0", "insert into orders values (1)",
                  "copy orders to stdout", "set role other", "listen orders", "commit", "begin",
                  "explain select id from orders", "show all", "table orders", "values (1)", "call p()",
                  "do 'x'", "drop table orders", "", "   ", ";", "()", "1", "'select'", None, 7, b"select 1",
                  ["select 1"]],
    "word": ["with x as (delete from orders returning id) select id from x",
             "with x as (update orders set total = 0) select 1 from orders",
             "with x as (insert into orders values (1)) select 1 from orders",
             "with recursive x as (select id from orders) select * from x",
             "select id into other from orders", "select id from orders for update",
             "select id from orders for share", "select id from orders, lateral (select 1) y",
             "select 1 from orders, lateral now() n", "select 1 from orders left join lateral (orders) on true",
             "select id from orders tablesample system (1)", "select values(1) from orders",
             "select id operator(pg_catalog.+) 1 from orders"],
    "function": ["select set_config('a', 'b', true) from orders", "select pg_sleep(9) from orders",
                 "select pg_catalog.count(id) from orders", "select nextval('s') from orders",
                 "select pg_read_file('x') from orders", "select repeat(note, 9) from orders",
                 "select o.lower(note) from orders o", "select dblink('x', 'y') from orders",
                 "select left(note, 3) from orders", "select right(note, 3) from orders",
                 "select id over w from orders where filter (true)", "select id over (partition by id) from orders",
                 "select id from orders o, lower('a') filter (id)", "select id filter (where true) from orders", "select id from coalesce(1, 2) x, orders",
                 "with x(a) as (select id from orders) select a from x"],
    "characters": ["select id from orders; delete from orders", "select id from orders -- x",
                   "select id /* x */ from orders", "select \"id\" from orders", "select $$x$$ from orders",
                   "select $1 from orders", "select 'a\\' from orders", "select 'a from orders",
                   "select note || note from orders", "select note ~ 'a' from orders",
                   "select 1e9 from orders", "select 1x from orders", "select id\x00 from orders",
                   "select '\x00' from orders", "select '\ud800' from orders", "select é from orders",
                   "select ٣ from orders", "select id[1] from orders", "select id from orders where id = :x",
                   "select " + "a" * 49 + " from orders", "select o.5 from orders o", "select 1 .5 from orders", "select 5. from orders",
                   "select ..5 from orders"],
    "type": ["select 'orders'::regclass from orders", "select cast(id as regproc) from orders",
             "select cast(id as 'text') from orders", "select id from orders where id = 1::",
             "select id::pg_catalog.text from orders"],
    "parentheses": ["select id from orders) as x, (select id from orders", "select (id from orders",
                    "select id from orders)",
                    # one table in parentheses, or something that is neither a join nor a query
                    "select 1 from (orders)", "select 1 from (orders o)", "select 1 from (orders as o)",
                    "select 1 from (orders) o", "select 1 from ((orders))", "select 1 from (orders o) x",
                    "select 1 from orders left join (buyers b) on true", "select 1 from orders, (buyers)",
                    "select 1 from ((orders) join buyers on true)", "select 1 from orders, ()",
                    "select 1 from (orders, buyers)", "select 1 from (orders join buyers on true, orders)",
                    "select 1 from ((select 1 from orders) x)", "select 1 from ((select 1) x union select id from orders)",
                    "select 1 from ((orders cross join buyers) x)", "select 1 from orders, (current_date)",
                    "select 1 from orders, (now())", "select 1 from orders, (case when true then 1 end)",
                    "select 1 from (orders where true) x", "select 1 from (orders limit 1) x",
                    "select 1 from ((orders cross join buyers) limit 1) x", "select 1 from ((select 1 from orders) where true) x",
                    "select 1 from (orders union select 1) x",
                    "select 1 from (orders cross join buyers) (select 1)", "select 1 from (select 1) as (orders cross join buyers)",
                    # …and where only a query stands
                    "with x as (orders) select 1 from x", "with x as (orders cross join buyers) select 1 from x",
                    "with x as ((orders cross join buyers)) select 1 from x",
                    "select id from orders union (orders)", "select id from orders union all ((buyers))",
                    "select id from orders except (orders limit 1)", "select id from orders intersect (orders, buyers)"],
    "no_table": ["select 1", "select * from vault", "select id from \n company", "select orders from vault",
                 "select id from public.orders"],
    "nested": ["select " + "(" * 9 + "1" + ")" * 9 + " from orders"],
    "too_many": ["select " + "id, " * 60 + "id from orders"],
    "row": ["select (id, note) from orders", "select (o.*)::text from orders o", "select (id, note)::text from orders",
            "select count(o.*) from orders o"],
    "number": ["select '1e131000'::numeric from orders", "select total + '1e131000' from orders",
               "select " + "1" * 41 + " from orders"],
    "text": ["select '" + "x" * 2001 + "' from orders"],
    "pattern": ["select to_char(id, note) from orders", "select id from orders where note like note"],
    "trim": ["select btrim(note, 'a') from orders"],
    "joins": ["select 1 from orders" + " cross join buyers" * 17],
    "join": ["select 1 from orders natural join buyers", "select 1 from orders o natural left join buyers b",
             "select 1 from orders o join buyers b on true natural join buyers c", "select 1 from (select 1 from orders) natural join buyers",
             "select 1 from (orders o join buyers b)", "select 1 from (orders o join buyers b) x", "select 1 from orders join buyers",
             "select 1 from orders o left join buyers b where o.id = b.id", "select 1 from orders o join buyers b, buyers c",
             "select 1 from orders o join buyers b, buyers c on true", "select 1 from orders o join (buyers b join buyers c) on true",
             "select 1 from orders o join buyers b join buyers c on true", "select 1 from orders o full join buyers b order by 1",
             "select 1 from (select 1 from orders o join buyers b) x", "select id from orders join buyers union select 1 from orders",
             "select 1 from orders cross join buyers on true", "select 1 from orders o join buyers b on true on true",
             "select 1 from orders cross join buyers using (id)", "with x as (select 1 from orders join buyers) select 1 from x",
             "select 1 from orders join buyers union select 1 from orders cross join buyers on true",
             "select 1 from orders cross join buyers on true join buyers b"],
    "frame": ["select sum(id) over (order by id rows between unbounded preceding and current row) from orders",
              "select sum(id) over (order by id rows between 1 preceding and 1 following) from orders",
              "select sum(id) over (partition by id range unbounded preceding) from orders",
              "select sum(id) over (order by id desc groups current row) from orders", "select sum(id) over (rows unbounded preceding) from orders",
              "select sum(id) over (order by id nulls last rows 1 preceding) from orders"],
    "interval": ["select interval '1' day from orders", "select id from orders where date > now() - interval '7' day",
                 "select id from orders where date > now() - interval '7' days", "select date + interval 1 month from orders",
                 "select interval '1' year to month from orders", "select cast('1' as interval hour) from orders",
                 "select '1'::interval minute from orders", "select interval '1 day' day from orders"],
    "zone": ["select now() at time zone note from orders", "select now() at time zone lower('utc') from orders",
             "select date at time zone interval '3 hours' from orders", "select now() at time zone from orders",
             "select now() at time zone ('utc') from orders", "select now() at time zone"],
    "conditions": ["select not not true from orders", "select id from orders where not not not (id = 1)"],
}


@pytest.mark.parametrize("code, sql", [(code, sql) for code, each in REFUSED.items() for sql in each],
                         ids=[f"{code}-{at}" for code, each in REFUSED.items() for at, _ in enumerate(each)])
async def test_what_is_not_one_plain_read_never_reaches_the_database(code, sql):
    bounds = limits(max_statement_chars=4000)
    with pytest.raises(QueryRefused) as refused:
        scoped_query(sql, scope="acme", tables=TABLES, limits=bounds)
    assert refused.value.code == code and str(refused.value) == ANSWERS[code]
    db = Fake()
    answer = await ask(db, sql, bounds=bounds)
    assert (answer.is_error, answer.status, answer.detail) == (True, 400, {"code": code})
    assert db.scopes == [] and db.sent == []


def test_a_statement_is_bounded_before_it_is_read():
    sql = "select id from orders"
    assert scoped(sql, max_statement_chars=len(sql))
    with pytest.raises(QueryRefused) as refused:
        scoped(sql + " ", max_statement_chars=len(sql))
    assert refused.value.code == "too_long"


# ───────────────────────────── whose rows ─────────────────────────────

def test_each_table_that_is_read_is_set_apart_to_one_company_first():
    query = scoped("select o.id from orders o join buyers b on b.id = o.id join orders p on p.id = o.id")
    assert query.sql.startswith(
        'WITH "agent_table__orders" AS MATERIALIZED (SELECT "id" AS "agent__id", "total" AS "agent__total", '
        '"note" AS "agent__note", "comment" AS "agent__comment", "date" AS "agent__date" '
        'FROM "shop"."orders" WHERE "company" = %s), '
        '"agent_table__buyers" AS MATERIALIZED (SELECT "id" AS "agent__id", "city" AS "agent__city" '
        'FROM "public"."buyers" WHERE "owner" = %s), door_rows AS MATERIALIZED (')
    assert query.params == ("acme", "acme") and query.tables == ("orders", "buyers")
    assert "acme" not in query.sql, "the scope is a parameter and never text"
    alone = scoped("select city from buyers")
    assert alone.params == ("acme",) and "shop" not in alone.sql


def test_the_scope_and_the_statement_are_not_in_a_repr():
    query = scoped("select id from orders where note = 'QUARTZ'")
    assert "QUARTZ" in query.sql and repr(query) == "ScopedQuery(tables=('orders',))"


@pytest.mark.parametrize("scope", ["", "  ", "\n", None, 0, 7, ["acme"]], ids=repr)
async def test_there_is_no_call_without_a_scope(scope, caplog):
    with pytest.raises(ValueError):
        scoped_query("select id from orders", scope=scope, tables=TABLES, limits=limits())
    tools = package(Fake())
    with pytest.raises(ValueError):
        OpenDatabaseTools(tools, scope=scope, local=True)
    assert await open_packages([tools], door_call(tenant_id=scope)) == ()
    with pytest.raises(TypeError):
        scoped_query("select id from orders", tables=TABLES, limits=limits())
    with pytest.raises(TypeError):
        OpenDatabaseTools(tools, local=True)


async def test_the_scope_is_the_links_and_an_argument_does_not_change_it():
    db = Fake()
    opened = await package(db).open(door_call(tenant_id="globex"))
    await opened.call(DB_QUERY, {"sql": "select id from orders", "scope": "acme", "company": "acme"})
    assert db.scopes == ["globex"] and db.queries[0][1] == ("globex",)


# ───────────────────────────── what the host may list ─────────────────────────────

SECRETS = """
    password user_password passwd db_passwd passphrase passcode pass_code dbpass db_pass userpass smtppass pass pass2 pwd
    adminpwd pw psw pswd api_key apikey api_key2 access_key accesskey secret_key privatekey private_key privkey signingkey
    encryptionkey sshkey masterkey passkey publickey license_key keys keypair keystore keytab secret client_secret secrets
    secret_question token access_token refreshtoken tokens credential credentials password_hash pwhash salt digest otp
    totp mfa_code user_2fa pin userpin_code pin_code pincode cvv cvv2 cvc nonce csrf dsn conn_str connstr
    connection_string database_url dburl private_note encrypted_body cipher_text jwt oauth oauth2 oauth_state auth
    auth_code authorization proxy_authorization authorisation authentication bearer signature seed seed_phrase
    recovery_code backupcodes verification_code access_code security_code one_time_code cookie session_cookie session_id
    sessionid php_sessid session_key session_uuid sid cert certificate client_pem webhook_url
    senha senha_hash codigo_de_senha codigodesenha minhasenha nova_senha2 chave chave_api chave_privada chaveprivada
    minhachave chaves credencial credenciais segredo frase_secreta palavra_passe palavrapasse id_sessao sessao_id
    autorizacao autenticacao codigo_acesso codigo_de_verificacao codigo_seguranca
    contrasena contrasenas clave claves clave_privada claveacceso miclave credenciales secreto secretos palabra_de_paso
    id_sesion sesion_id autorizacion autenticacion codigo_de_verificacion codigo_seguridad secretary_key hashtag_token
    """.split()
ORDINARY = """
    passenger passengers passenger_count passage passed passed_at passive passport_country bypass compass overpass
    encompass author authors author_id authored_by authority authorized_by authorities monkey monkeys turkey donkey
    hockey jockey whiskey keyboard keyboard_layout keyword keywords keynote keystone key_note_x hashtag hashtags
    secretary secretary_name secretaria secretarias secretario secretariat session session_date training_session
    sessions_attended pinned_at spin shipping pint opinion sidewalk side inside reside seeds seedling salted basalt
    certified_on digested privately deprived tokio stoke title_fa top10 street2
    desenha desenhado desenhadas desenhador desenho resenha resenha_do_livro ordenha senhor senhora chaveiro
    chaveamento enclave conclave autoclave_id clavel esclavo passageiro passagem passaporte_pais pasaje pasajero autor
    autora autoria credito crediario codigo codigo_postal codigo_produto contrato contrasta segregado secador
    city total note placed company customer amount status created_at description quantity price discount
    """.split()


@pytest.mark.parametrize("name", SECRETS)
def test_a_name_that_looks_like_a_secret_cannot_be_listed(name):
    with pytest.raises(ValueError, match="secret"):
        ReadableTable("people", {"id": "integer", name: "text"}, scope_column="company")
    with pytest.raises(ValueError, match="secret"):
        ReadableTable(name, {"id": "integer"}, scope_column="company")
    assert ReadableTable("people", {name: "text"}, scope_column="company", not_secret=frozenset({name}))


def test_an_ordinary_name_is_not_taken_for_a_secret():
    taken = [name for name in ORDINARY if db_tools._looks_secret(name)]
    assert taken == ["key_note_x"], "the word «key» alone is one, whatever stands beside it"
    assert ReadableTable("shipping", {"author": "", "passenger": ""}, scope_column="api_key"), (
        "the scope column is not shown")


@pytest.mark.parametrize("kw, error", [
    (dict(columns={}), ValueError), (dict(columns=["id"]), ValueError), (dict(columns={"*": ""}), ValueError),
    (dict(columns={"Id": ""}), ValueError), (dict(columns={"id\n": ""}), ValueError),
    (dict(columns={'a" from x': ""}), ValueError), (dict(columns={7: ""}), ValueError),
    (dict(columns={"a" * 49: ""}), ValueError), (dict(columns={"order": ""}), ValueError),
    (dict(name=""), ValueError), (dict(name="shop.orders"), ValueError), (dict(name="group"), ValueError),
    (dict(schema='a"b'), ValueError), (dict(schema=""), ValueError), (dict(scope_column=""), ValueError),
    (dict(scope_column=None), ValueError), (dict(scope_column="a or true"), ValueError),
    (dict(not_secret="api_key"), TypeError),
], ids=lambda value: None if isinstance(value, type) else "-".join(value))
def test_a_table_is_declared_in_plain_names(kw, error):
    with pytest.raises(error):
        ReadableTable(**{**dict(name="orders", columns={"id": ""}, scope_column="company"), **kw})


def test_a_table_cannot_be_declared_without_its_scope_nor_changed_later():
    with pytest.raises(TypeError):
        ReadableTable("orders", {"id": ""})
    columns = {"id": "integer"}
    table = ReadableTable("orders", columns, scope_column="company")
    columns["note"] = "text"
    assert dict(table.columns) == {"id": "integer"}
    with pytest.raises(TypeError):
        table.columns["note"] = "text"


LIMITS = ["timeout_ms", "max_rows", "max_bytes", "max_cell_chars", "max_statement_chars", "max_concurrent",
          "max_nesting", "max_terms"]


@pytest.mark.parametrize("value", [0, -1, True, None, "5", 1.5, float("nan"), float("inf"), 2 ** 31 - 1, 10 ** 5000],
                         ids=["zero", "negative", "true", "none", "text", "float", "nan", "inf", "large", "huge"])
@pytest.mark.parametrize("name", LIMITS)
def test_every_limit_is_a_positive_number_the_host_writes(name, value):
    with pytest.raises(ValueError, match=name):
        limits(**{name: value})
    given = dict(vars(limits()))
    del given[name]
    with pytest.raises(TypeError):
        QueryLimits(**given)


def test_every_limit_has_a_ceiling_of_its_own_and_the_page_says_it():
    assert set(db_tools._CEILINGS) == set(LIMITS) == set(vars(limits()))
    page = (Path(__file__).resolve().parents[2] / "docs" / "DOOR.md").read_text("utf-8")
    listed = {name: int(most.replace(",", "")) for name, most in
              re.findall(r"^\| `(\w+)` \| ([\d,]+) \|", page, re.M)}
    assert listed == dict(db_tools._CEILINGS)
    for name, most in db_tools._CEILINGS.items():
        assert getattr(limits(**{name: most}), name) == most
        with pytest.raises(ValueError, match=f"{name} must be a positive integer of at most {most}$"):
            limits(**{name: most + 1})
    assert db_tools._CEILINGS["max_bytes"] <= 10 * 1024 * 1024, "a longer varchar(n) is an error"
    assert db_tools._CEILINGS["timeout_ms"] <= 10 * 60 * 1000


# ───────────────────────────── the transaction ─────────────────────────────

async def test_the_statement_runs_last_in_a_transaction_that_was_asked_what_it_is():
    db = Fake()
    answer = await ask(db)
    assert answer.is_error is False and answer.detail == {"tables": ["orders"]}
    texts = [text for text, _, _ in db.sent]
    assert texts[:6] == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 700",
                         "SET LOCAL search_path = ''", "SET LOCAL enable_hashagg = off",
                         "SET LOCAL enable_hashjoin = off", "SET LOCAL cogno_door.mark = 'open'"]
    for asked_of in ("transaction_read_only", "statement_timeout", "search_path", "cogno_door.mark", "rolsuper"):
        assert asked_of in texts[6]
    assert len(texts) == 8 and db.sent[7] == (scoped("select id from orders").sql, ("acme",), True)
    assert db.closed == 1


@pytest.mark.parametrize("sql", [
    "select id, (id in (select b.id from buyers b, buyers c where b.id + 0 = b.id)) is null from orders",
    "select b.id from buyers b, buyers c except select id from orders",
    "select b.id from buyers b, buyers c intersect all select id from orders",
    "select count(*) from orders o join (select b.id from buyers b, buyers c) x on x.id * 0 = o.id * 0",
    "select id, count(*) from orders group by id", "select distinct note from orders"],
    ids=["in", "except", "intersect", "join-on-one-value", "group", "distinct"])
async def test_what_keeps_its_rows_in_memory_runs_with_no_hash_in_the_transaction_that_was_marked(sql):
    """The hash of an EXCEPT, or of a join whose rows have all one value, never goes to disk. Both are turned off
    before the statement, in its own transaction: the mark that is asked for comes after them, so a session that
    has the mark has them too, and one that commits by itself has none of the three and runs nothing."""
    db = Fake()
    assert (await ask(db, sql)).is_error is False
    texts = [text for text, _, _ in db.sent]
    off = [texts.index(f"SET LOCAL enable_{name} = off") for name in ("hashagg", "hashjoin")]
    began, marked, ran = texts.index("SET TRANSACTION READ ONLY"), texts.index("SET LOCAL cogno_door.mark = 'open'"), len(texts) - 1
    assert began < min(off) and max(off) < marked < ran and texts[ran] == scoped(sql).sql
    assert db.ran_with == {"hashagg": "off", "hashjoin": "off"} and len(db.scopes) == db.closed == 1
    assert not [text for text in texts if text.upper().startswith(("COMMIT", "ROLLBACK", "BEGIN", "RESET"))]
    by_itself = Fake(autocommit=True)                       # CONTROL: there a SET LOCAL does nothing
    assert (await ask(by_itself, sql)).detail["code"] == "session"
    assert by_itself.ran_with is None and set(by_itself.hashes.values()) == {"on"}


#: A login that brings from home what the session is asked for, on a connection that commits by itself.
AT_HOME = dict(read_only="on", timeout="700", path='""', mark=None)


@pytest.mark.parametrize("kw", [
    dict(autocommit=True), dict(autocommit=True, login={**AT_HOME, "path": "public"}),
    dict(autocommit=True, login=AT_HOME), dict(autocommit=True, login={**AT_HOME, "mark": ""}),
    dict(login=dict(superuser=True)), dict(login=dict(superuser=None)), dict(login=dict(superuser=0)),
    dict(session=[("off", "700", '""', "open", False)]), dict(session=[("on", "0", '""', "open", False)]),
    dict(session=[("on", "700", "public", "open", False)]), dict(session=[("on", "700", None, "open", False)]),
    dict(session=[("on", "700", '"", public', "open", False)]), dict(session=[("on", "700", '""', None, False)]),
    dict(session=[("on", "700", '""', "open")]), dict(session=[("on", "700", '""', "open", False, False)]),
    dict(session=[]), dict(session=[{"a": "on", "b": "700", "c": '""', "d": "open", "e": False}]),
], ids=["autocommit", "autocommit-public", "autocommit-all-set", "autocommit-pooled", "superuser", "unknown-login",
        "zero", "writable", "no-timeout", "a-schema", "no-path", "two-schemas", "no-transaction", "short", "long",
        "nothing", "mapping"])
async def test_a_session_that_is_not_the_one_asked_for_runs_nothing(kw, caplog):
    db = Fake(**kw)
    answer = await ask(db)
    assert (answer.is_error, answer.status, answer.detail["code"]) == (True, 503, "session")
    assert db.queries == [] and db.closed == 1
    assert [r.getMessage() for r in caplog.records] == [
        "event=agent_database_failed code=session error=SessionCheck"]


def test_the_login_of_the_control_differs_only_in_what_a_transaction_holds():
    """Without the mark, the third case above would be served."""
    prepared = dict(read_only="on", timeout="700", path='""', mark="open")
    assert {name for name in prepared if prepared[name] != AT_HOME[name]} == {"mark"}


async def test_a_write_that_got_past_the_reader_is_stopped_by_the_transaction(monkeypatch):
    """The reader is taken out: what is left is the transaction."""
    raw = db_tools.ScopedQuery(sql="DELETE FROM shop.orders", params=(), tables=("orders",))
    monkeypatch.setattr(db_tools, "scoped_query", lambda *_a, **_k: raw)
    db = Fake()
    answer = await ask(db)
    assert db.queries == [("DELETE FROM shop.orders", (), True)] and db.written == []
    assert answer.is_error and answer.detail["code"] == "not_allowed"
    # CONTROL: the same statement on a connection nobody made read-only is kept
    await (await db("acme")).execute("DELETE FROM shop.orders")
    assert db.written == ["DELETE FROM shop.orders"]


# ───────────────────────────── the database's words stay ─────────────────────────────

class NoException(BaseException):
    """What a group of a driver's tasks may raise."""


class Unwritable:
    """A value the double measures once, and that cannot be written in the answer."""

    measured = False

    def __str__(self):
        if self.measured:
            raise IndexError("QUARTZ")
        self.measured = True
        return ""


@pytest.mark.parametrize("kw, code, status", [
    (dict(refuses=DbError("no route to QUARTZ")), "unavailable", 503),
    (dict(raises=DbError("row QUARTZ is bad")), "failed", 500),
    (dict(raises=DbError("row QUARTZ is bad", "XX000")), "failed", 500),
    (dict(raises=DbError("row QUARTZ is bad", ["42601"])), "failed", 500),
    (dict(raises=DbError('column "QUARTZ" does not exist', "42703")), "unknown_name", 400),
    (dict(raises=DbError('invalid input for integer: "QUARTZ"', "22P02")), "types", 400),
    (dict(raises=DbError("canceling QUARTZ", "57014")), "timeout", 504),
    (dict(raises=TimeoutError("QUARTZ")), "timeout", 504),
    (dict(raises=IndexError("QUARTZ")), "failed", 500),
    (dict(raises=NoException("QUARTZ")), "failed", 500),
    (dict(raises=asyncio.CancelledError("QUARTZ")), "failed", 500),
    (dict(rows=((Unwritable(),),)), "failed", 500),
], ids=["connect", "plain", "other-state", "odd-state", "column", "value", "server-timeout", "timeout", "other-class",
        "no-exception", "cancelled-by-itself", "value-with-no-text"])
async def test_a_failure_is_a_closed_code_and_a_class_for_the_agent_and_for_the_log(kw, code, status, caplog):
    with caplog.at_level(logging.DEBUG):
        answer = await ask(db := Fake(**kw), "select id from orders where note = 'FELDSPAR'")
    error = type(kw.get("refuses") or kw.get("raises") or IndexError()).__name__
    assert answer.is_error and answer.status == status
    assert answer.text == f"{ANSWERS[code]} ({code}: {error})"
    assert answer.detail == {"code": code, "error": error}
    record, = caplog.records
    assert (record.name, record.levelno) == ("cogno_mcp.door.db_tools", logging.WARNING)
    assert record.getMessage() == f"event=agent_database_failed code={code} error={error}"
    assert record.exc_info is None, "a traceback would carry the message"
    assert db.closed == (0 if "refuses" in kw else 1)


def test_every_code_the_database_can_become_has_its_sentence():
    assert set(db_tools._SQLSTATES.values()) | set(db_tools._STATUS) <= set(ANSWERS)
    assert all("{" not in said and "%" not in said for said in ANSWERS.values()), "they quote nothing"
    page = (Path(__file__).resolve().parents[2] / "docs" / "DOOR.md").read_text("utf-8")
    listed = page.split("### The codes", 1)[1].split("`ANSWERS`", 1)[0]
    assert set(re.findall(r"`(\w+)`", listed)) == set(ANSWERS), "the page lists the codes there are"


@pytest.mark.parametrize("error", [DbError("QUARTZ"), NoException("QUARTZ")], ids=["error", "no-exception"])
async def test_a_connection_that_does_not_close_does_not_lose_the_answer(error, caplog):
    db = Fake(close_raises=error)
    tools = package(db)
    answer = await (await tools.open(door_call())).call(DB_QUERY, {"sql": "select id from orders"})
    assert answer.is_error is False and tools._slots._value == 1 and db.closed == 1
    await until(lambda: not tools._tasks)
    gc.collect()
    assert [r.getMessage() for r in caplog.records] == [
        f"event=agent_database_failed code=close error={type(error).__name__}"]


# ───────────────────────────── time, slots, rows and bytes ─────────────────────────────

async def test_a_statement_that_does_not_end_is_left_and_its_connection_closed():
    db = Fake(hangs=True)
    answer = await ask(db, bounds=limits(timeout_ms=30))
    assert answer.detail == {"code": "timeout", "error": "TimeoutError"} and answer.status == 504
    await until(lambda: (db.closed, db.running) == (1, 0))


async def test_a_cancelled_call_closes_its_connection_and_stays_cancelled(caplog):
    db = Fake(hangs=True)
    task = asyncio.ensure_future(ask(db))
    await until(lambda: db.running)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await until(lambda: db.closed == 1)
    assert caplog.records == []


SLOW = dict(argnames="obeys", argvalues=["at once", 5.0, "second", "never"], ids=["at-once", "late", "second", "never"])


@pytest.mark.parametrize(**SLOW)
async def test_a_driver_that_does_not_obey_holds_neither_the_caller_nor_the_next_company(obeys, grace):
    """The only slot, a server that does not answer, and a driver that waits for it all the same."""
    db = Fake(hangs=True, obeys=obeys)
    tools = package(db, bounds=limits(timeout_ms=60))
    began = time.monotonic()
    answer = await (await tools.open(door_call())).call(DB_QUERY, {"sql": "select id from orders"})
    assert 0.05 < time.monotonic() - began < 1 and answer.detail["code"] == "timeout"

    first, db.hangs = db.closed, False                      # the server answers the others
    assert first <= 1 and db.running == (0 if db.closed else 1)
    other = await tools.open(door_call(tenant_id="globex"))
    answer = await other.call(DB_QUERY, {"sql": "select id from orders"})
    assert answer.is_error is False and db.queries[-1][1] == ("globex",), "its slot was given back"

    over = db.closed_over
    await until(lambda: db.closed == 2)                     # the abandoned one is closed too, over its driver
    assert db.cancels == {"at once": 1, 5.0: 1, "second": 2, "never": 2}[obeys]
    if first == 0:
        assert db.closed_over - over == (1 if obeys == "never" else 0), "one that obeys is closed after it"
    assert db.waited_out == (1 if obeys == "second" else 0)
    db.obeys = "at once"
    [task.cancel() for task in tools._tasks]
    await until(lambda: not tools._tasks and not db.running)
    assert tools._slots._value == 1, "given back once, and not twice"


async def test_a_driver_that_obeys_in_its_time_is_not_told_twice():
    db = Fake(hangs=True, obeys=0.05)
    tools = package(db, bounds=limits(timeout_ms=30))
    answer = await (await tools.open(door_call())).call(DB_QUERY, {"sql": "select id from orders"})
    assert answer.detail["code"] == "timeout"
    await until(lambda: not tools._tasks)
    assert (db.cancels, db.waited_out, db.closed, db.closed_over) == (1, 1, 1, 0)


async def test_a_closing_that_was_interrupted_is_done_again(grace, caplog):
    db = Fake(close_hangs=True)
    tools = package(db, bounds=limits(timeout_ms=40))
    answer = await (await tools.open(door_call())).call(DB_QUERY, {"sql": "select id from orders"})
    assert answer.is_error is False
    await until(lambda: not tools._tasks)
    assert (db.closed, db.cancels) == (2, 2) and [r.getMessage() for r in caplog.records] == [
        "event=agent_database_failed code=close error=TimeoutError"]


@pytest.mark.parametrize(**SLOW)
async def test_a_cancelled_caller_is_let_go_at_once(obeys, grace):
    db = Fake(hangs=True, obeys=obeys)
    tools = package(db)
    opened = await tools.open(door_call())
    task = asyncio.ensure_future(opened.call(DB_QUERY, {"sql": "select id from orders"}))
    await until(lambda: db.running)
    began = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - began < 1 and tools._slots._value == 1
    await until(lambda: db.closed == 1)
    db.obeys = "at once"
    [task.cancel() for task in tools._tasks]
    await until(lambda: not tools._tasks)


@pytest.mark.parametrize("how", ["timeout", "cancelled"])
async def test_an_error_that_races_the_cancellation_is_written_nowhere(how, caplog, grace):
    """The server answers the abandoned statement with an error that quotes a row. A loop writes down the
    exception of a task that nobody asks about, with its message."""
    caplog.set_level(logging.DEBUG)
    asyncio.get_running_loop().set_debug(True)
    db = Fake(hangs=True, error_on_cancel=DbError("duplicate key: (note)=(QUARTZ)", "23505"))
    tools = package(db, bounds=limits(timeout_ms=30 if how == "timeout" else 700))
    opened = await tools.open(door_call())
    task = asyncio.ensure_future(opened.call(DB_QUERY, {"sql": "select id from orders where note = 'FELDSPAR'"}))
    await until(lambda: db.running)
    if how == "cancelled":
        task.cancel()
    answer, = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(answer, asyncio.CancelledError) if how == "cancelled" else answer.detail["code"] == "timeout"
    await until(lambda: db.closed == 1 and not tools._tasks)
    del task, answer
    for _ in range(3):                                      # the loop writes when the task is collected
        gc.collect()
        await asyncio.sleep(0)
    said = [(record.name, record.getMessage(), record.exc_info) for record in caplog.records]
    assert "QUARTZ" not in caplog.text and "FELDSPAR" not in caplog.text and "QUARTZ" not in repr(said), said
    assert not [each for each in said if "never retrieved" in each[1]]
    assert [each[1] for each in said if each[0].startswith("cogno_mcp")] == (
        ["event=agent_database_failed code=timeout error=TimeoutError"] if how == "timeout" else [])


async def test_no_task_of_ours_ends_holding_a_row_or_an_error(caplog):
    """A loop in debug mode writes down what a slow task ended with."""
    for db in (Fake(rows=(("QUARTZ",),)), Fake(raises=DbError("QUARTZ")), Fake(refuses=DbError("QUARTZ"))):
        tools, ended = package(db), []
        start = tools._start

        def watched(work, start=start, ended=ended):
            task = start(work)
            task.add_done_callback(ended.append)
            return task
        tools._start = watched
        await (await tools.open(door_call())).call(DB_QUERY, {"sql": "select id from orders"})
        await until(lambda: len(ended) == 1)
        assert ended[0].result() is None and "QUARTZ" not in repr(ended[0])
    assert "QUARTZ" not in repr(db_tools._Read(["QUARTZ"], [("QUARTZ",)], False)) and "QUARTZ" not in caplog.text


async def test_nothing_more_is_sent_for_an_abandoned_call(grace):
    """A driver may swallow the order to stop and go on: while it connects, or between two statements."""
    db = Fake(slow_connect=0.4)
    answer = await ask(db, bounds=limits(timeout_ms=40))
    assert answer.detail["code"] == "timeout" and db.sent == []
    await until(lambda: db.closed == 1)
    assert db.cancels == 2 and db.sent == []

    class Deaf(Fake):
        async def execute(self, text, params=()):
            await super().execute(text, params)
            ends = time.monotonic() + (0.4 if "read_only" in text else 0)
            while time.monotonic() < ends:
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    self.cancels += 1
    db = Deaf()
    tools = package(db, bounds=limits(timeout_ms=40))
    answer = await (await tools.open(door_call())).call(DB_QUERY, {"sql": "select id from orders"})
    assert answer.detail["code"] == "timeout"
    await until(lambda: not tools._tasks)                   # the driver has gone on, and ended
    assert db.cancels == 2 and len(db.sent) == len(db_tools._PREPARE) + 1 == 7 and db.queries == [] and db.closed == 1

    db, call = Fake(), db_tools._Call()                     # and while it waits for its place
    call.abandoned = True
    tools = package(db)
    with pytest.raises(asyncio.CancelledError):
        await tools._run(scoped("select id from orders"), "acme", call)
    assert db.scopes == [] and tools._slots._value == 1


@pytest.mark.parametrize("ending", [KeyboardInterrupt, SystemExit, GeneratorExit])
async def test_an_order_to_end_the_program_goes_through(ending):
    db, call = Fake(hangs=True), db_tools._Call()
    tools = package(db)
    running = tools._run(scoped("select id from orders"), "acme", call)
    running.send(None)
    assert db.running == 1
    with pytest.raises(ending):
        running.throw(ending())
    assert call.outcome is None and db.closed == 1 and tools._slots._value == 1


async def test_a_connection_that_does_not_end_does_not_hold_the_answer(caplog, grace):
    db = Fake(close_hangs=True, obeys="never")
    tools = package(db, bounds=limits(timeout_ms=60))
    opened = await tools.open(door_call())
    began = time.monotonic()
    answer = await opened.call(DB_QUERY, {"sql": "select id from orders"})
    assert answer.is_error is False and json.loads(answer.text)["rows"] == [[1]]
    assert time.monotonic() - began < 1 and tools._slots._value == 1
    await until(lambda: caplog.records)
    assert [r.getMessage() for r in caplog.records] == [
        "event=agent_database_failed code=close error=TimeoutError"]
    db.obeys = "at once"
    [task.cancel() for task in tools._tasks]
    await until(lambda: not tools._tasks)


@pytest.mark.parametrize("slots", [1, 2])
async def test_no_more_statements_run_at_once_than_the_host_says(slots):
    db = Fake()
    opened = await package(db, bounds=limits(max_concurrent=slots)).open(door_call())
    answers = await asyncio.gather(*(opened.call(DB_QUERY, {"sql": "select id from orders"})
                                     for _ in range(6)))
    assert not any(answer.is_error for answer in answers)
    assert db.peak == slots and len(db.queries) == 6


async def test_the_wait_for_a_slot_is_on_the_same_clock():
    db = Fake(hangs=True)
    opened = await package(db, bounds=limits(timeout_ms=40)).open(door_call())
    answers = await asyncio.gather(*(opened.call(DB_QUERY, {"sql": "select id from orders"})
                                     for _ in range(3)))
    assert {answer.detail["code"] for answer in answers} == {"timeout"} and db.closed <= 2


@pytest.mark.parametrize("rows, count, cut", [
    ((), 0, False), (((1,), (2,)), 2, False), (((1,), (2,), (3,)), 3, False),
    (((1,), (2,), (3,), (4,)), 3, True), ((("x" * 2000,),), 0, True),
    ((("x" * 500,), ("y" * 500,)), 1, True),
], ids=["none", "some", "exactly", "one-more", "too-large", "second-too-large"])
async def test_the_answer_says_when_there_was_more(rows, count, cut):
    db = Fake(names=("agent__total",), rows=rows)
    answer = await ask(db)
    said = json.loads(answer.text)
    assert (said["columns"], said["row_count"], said["cut"]) == (["total"], count, cut)
    assert len(said["rows"]) == count
    assert "AS door_asked LIMIT 4)" in db.queries[0][0] and "door_bytes <= 900 " in db.queries[0][0]


async def test_columns_come_back_under_the_names_the_agent_wrote():
    db = Fake(names=("agent__id", "count", "agent__n"), rows=((1, 2, Decimal("3.50")),))
    said = json.loads((await ask(db)).text)
    assert said == {"columns": ["id", "count", "n"], "rows": [[1, 2, "3.50"]], "row_count": 1, "cut": False}


def rendered(rows, *, columns=("a",), more=False, **kw):
    return render_rows(columns, rows, more=more, **{**dict(max_bytes=900, max_cell_chars=30), **kw})


def test_a_cell_is_plain_and_bounded():
    row = (None, True, 7, 1.5, float("nan"), float("-inf"), b"abc", memoryview(b"ab"), {"k": ["é"]},
           "z" * 31, "half \ud800")
    text = rendered([row], columns=[str(at) for at in range(len(row))])
    cells = json.loads(text, parse_constant=lambda name: pytest.fail(f"{name} is not JSON"))["rows"][0]
    assert cells == [None, True, 7, 1.5, "nan", "-inf", "<3 bytes>", "<2 bytes>", '{"k": ["é"]}',
                     "z" * 30 + "…[31 chars]", "half ?"]


def test_the_document_is_whole_and_never_over_its_bytes():
    rng = random.Random(7)
    for _ in range(300):
        rows = [["é" * rng.randint(0, 40), rng.randint(0, 10 ** 6)] for _ in range(rng.randint(0, 40))]
        size = rng.randint(120, 1500)
        text = rendered(rows, columns=["a", "b"], max_bytes=size)
        said = json.loads(text)
        assert len(text.encode()) <= size
        assert said["row_count"] == len(said["rows"]) and said["cut"] is (len(said["rows"]) < len(rows))
    assert json.loads(rendered([[1]], more=True))["cut"] is True


async def test_an_answer_whose_columns_alone_do_not_fit_is_refused():
    db = Fake(names=tuple(f"agent__column_{at}" for at in range(90)), rows=())
    answer = await ask(db)
    assert answer.is_error and answer.detail == {"code": "too_large"}


# ───────────────────────────── through the door ─────────────────────────────

@pytest.mark.parametrize("said", [False, None, 0, 1, "", "true", "false", object()],
                         ids=["false", "none", "zero", "one", "empty", "text", "no", "object"])
async def test_only_true_opens_the_tools(said):
    asked_of = []
    tools = package(Fake(), enabled=lambda call: asked_of.append(call) or said)
    call = door_call()
    assert await tools.open(call) is None and asked_of == [call]


async def test_a_switch_that_fails_closes_the_tools():
    def broken(call):
        raise RuntimeError("QUARTZ")
    assert await open_packages([package(Fake(), enabled=broken)], door_call()) == ()


async def test_the_query_answers_this_machine_unless_the_host_says_otherwise():
    async def far(db, local, **kw):
        opened = await package(db, **kw).open(door_call(local=local))
        assert (await opened.call(DB_SCHEMA, {})).is_error is False
        return await opened.call(DB_QUERY, {"sql": "select id from orders"})
    for local in (False, None, 1, "yes"):
        for kw in ({}, dict(local_only=None), dict(local_only=0), dict(local_only="")):
            db = Fake()
            answer = await far(db, local, **kw)
            assert answer.detail == {"code": "local_only"} and db.scopes == []
    assert (await far(Fake(), False, local_only=False)).is_error is False


async def test_the_schema_is_the_hosts_list_and_asks_the_database_nothing():
    db = Fake()
    opened = await package(db).open(door_call())
    said = json.loads((await opened.call(DB_SCHEMA, {})).text)
    assert said == {"tables": [{"name": "orders", "columns": dict(ORDERS.columns)},
                               {"name": "buyers", "columns": dict(BUYERS.columns)}]}
    assert json.loads((await opened.call(DB_SCHEMA, {"table": "buyers"})).text) == {"tables": said["tables"][1:]}
    for table in ("vault", "Orders", 7, ["orders"], "company"):
        answer = await opened.call(DB_SCHEMA, {"table": table})
        assert answer.is_error and answer.detail == {"code": "unknown_table"}
    assert db.scopes == [] and "company" not in json.dumps(said) and "shop" not in json.dumps(said)


@pytest.mark.parametrize("tool, args, code", [("db_drop", {}, "unknown_tool"), (DB_QUERY, None, "statement"),
                                              (DB_QUERY, {}, "statement")], ids=["tool", "none", "empty"])
async def test_a_call_that_is_not_one_of_ours_is_an_answer_and_no_exception(tool, args, code):
    opened = await package(Fake()).open(door_call())
    assert (await opened.call(tool, args)).detail == {"code": code}


async def test_the_tools_say_what_bounds_them():
    tools = package(Fake(), extra_args={"why": {"type": "string"}})
    opened = await tools.open(door_call())
    assert isinstance(tools, ToolPackage) and isinstance(opened, OpenPackage)
    assert (tools.name, opened.instructions) == ("database", "")
    schema, query = opened.specs
    assert (schema["name"], query["name"]) == (DB_SCHEMA, DB_QUERY)
    assert schema["inputSchema"] == {
        "type": "object", "properties": {"table": {"type": "string"}, "why": {"type": "string"}},
        "required": ["why"], "additionalProperties": False}
    assert query["inputSchema"]["required"] == ["sql", "why"]
    said = query["description"]
    assert "3 rows, 900 bytes and 700 ms" in said and said.endswith("Local callers only.")
    assert all(name in said for name in FUNCTIONS)
    far = await package(Fake(), local_only=False).open(door_call())
    assert "Local callers only" not in far.specs[1]["description"]


@pytest.mark.parametrize("kw, error", [
    (dict(connect="QUARTZ"), TypeError), (dict(enabled=True), TypeError), (dict(limits={}), TypeError),
    (dict(tables=()), ValueError), (dict(tables=("orders",)), ValueError),
    (dict(tables=(ORDERS, ORDERS)), ValueError), (dict(extra_args={"sql": {}}), ValueError),
], ids=["address", "switch", "limits", "no-table", "name", "twice", "argument"])
def test_what_the_host_wires_is_checked_when_it_is_wired(kw, error):
    given = dict(connect=Fake(), tables=TABLES, limits=limits(), enabled=lambda call: True)
    with pytest.raises(error) as raised:
        DatabaseTools(**{**given, **kw})
    assert "QUARTZ" not in str(raised.value)
    for name in given:
        with pytest.raises(TypeError):
            DatabaseTools(**{key: value for key, value in given.items() if key != name})
