"""Two read-only DATABASE tools for the agent of a person a host let in: a schema, and one SELECT.

An outside agent writes the statement, so nothing here trusts it. The statement is not checked and
passed on: it is READ word by word (:func:`scoped_query`) and written again, and what the database
receives is this module's text.

* **It can only name what the host listed.** Every name the agent writes — a table, a column, an
  alias, whatever stands before a dot — is sent quoted and under a prefix of ours, so it can meet
  nothing but the listed tables (:class:`ReadableTable`), which are declared under that prefix at
  the head of the statement, and the agent's own aliases. A schema, a catalog or a table that is not
  listed has no way to be written. A word of the language that a database would also take for a name
  is written as that word only where its own construction puts it; anywhere else it is a name too.
* **It can only see one company.** Each listed table is declared with the condition on the column
  that says whose the row is, bound to the scope of the call. The declaration is MATERIALIZED: the
  company's rows are set apart first, and no condition of the agent's is ever evaluated over
  another's. There is no call without a scope, and an empty one is an error.
* **It can only read.** The words, functions, types and characters accepted are closed lists. Behind
  them the transaction is READ ONLY, and the session is ASKED before the agent's statement runs: one
  that is not in the transaction we prepared, is not read-only, has another timeout, looks names up
  in any schema or belongs to a superuser runs nothing.
* **It is bounded.** Time, rows, bytes, how long, how large and how nested a statement is and how many
  run at once are :class:`QueryLimits`, and none has a default. Rows and bytes are cut IN the
  database, and no text or expression the agent can write doubles at each step.
* **It makes no long value.** A few characters can stand for a hundred thousand digits, and a server copies
  a value whole each time it is used, with no clock looked at. So a number of more than forty digits, a text
  of more than two thousand characters and a row as a text are refused where they are read; and what a server
  copies or holds of the rest (the left side of an ``IN``, a sub-query, the columns of a ``*``, what each sign,
  cast and call makes) is counted, before the statement is sent.
* **The caller is answered on the clock.** When it ends, or when the call is cancelled, the answer
  does not wait for the driver or for the server: the statement is abandoned, its place is given to
  the next one, and its connection is closed.
* **The database's words stay here.** The agent is given a closed code and the exception's class;
  the log, the same two. No task of ours ends holding an exception that a loop could write down.

The connection is the host's (``connect(scope)``): no address of a database enters this module.

What the HOST MUST do, for nothing here can (``docs/DOOR.md`` says how):

* it MUST bound how many statements of ONE company run at once, and how many it sends in a minute. The door
  does not limit by caller: ``max_concurrent`` is common to all;
* it MUST count a statement that was abandoned as one that still runs. The place is given to the next one at
  once, and the server goes on until it looks at its clock;
* the LOGIN the door connects with MUST have ``SELECT`` on the listed tables and nothing else, a ``CONNECTION
  LIMIT``, a small ``work_mem``, a ``temp_file_limit`` and ``jit = off``;
* each process of the server MUST have a bound on its memory, from the operating system. What the count lets
  through holds 130 megabytes at most for ONE ROW: an estimate, worked out from what PostgreSQL keeps of a value and
  not measured, for tables whose values have some two kilobytes at most. The rows of a statement are not in it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Coroutine, Mapping, Optional, Sequence

from cogno_mcp.door.packages import DoorCall, PackageAnswer

logger = logging.getLogger(__name__)

DB_SCHEMA = "db_schema"
DB_QUERY = "db_query"

#: What each code tells the agent. The first group is refused before the database is reached.
ANSWERS: "Mapping[str, str]" = MappingProxyType({
    "statement": "sql must be one SELECT, or WITH followed by a SELECT",
    "too_long": "the statement is too long",
    "characters": "the statement holds something this door does not read: write one statement, with "
                  "no comment, quoted name, backslash or dollar sign",
    "word": "only reading is accepted: the statement holds a word of another kind of statement",
    "function": "only the functions named in this tool's description can be called",
    "type": "only a plain type can follow a cast",
    "parentheses": "parentheses must match, and in a FROM, a WITH or a UNION they may only wrap a join or a sub-query",
    "nested": "the statement is nested too deep; write it with fewer parentheses inside one another",
    "too_many": "the statement names or carries too many things: select fewer columns, name them instead of using *, "
                "or ask for less in one statement",
    "row": "a whole row is not a value here: name its columns, or compare it with another row",
    "number": "a number has at most 40 digits and an exponent of at most 40, in quotes too",
    "text": "a text in quotes has at most 2000 characters",
    "pattern": "the pattern of LIKE and the format of to_char are a text in quotes, written right there",
    "joins": "a statement has at most 16 joins, those of its sub-queries included",
    "conditions": "one NOT does not follow another, and a statement has at most 1000 of AND, OR and NOT",
    "join": "a JOIN takes an ON or a USING of its own, a CROSS JOIN takes none, and NATURAL JOIN is not read",
    "frame": "a window takes PARTITION BY and ORDER BY and no frame: ROWS, RANGE and GROUPS are not read",
    "interval": "the unit of an interval goes inside the quotes: interval '1 day'",
    "zone": "AT TIME ZONE takes the name of a zone in quotes, written right there: at time zone 'UTC'",
    "trim": "btrim takes one argument: the text whose spaces it removes",
    "no_table": "the statement reads none of the tables db_schema lists",
    "unknown_table": "unknown table; call db_schema without `table`",
    "unknown_tool": "unknown tool",
    "local_only": "db_query answers local callers only",
    "too_large": "the answer does not fit; select fewer columns",
    # — and these are what became of a statement that was sent
    "timeout": "the query took too long",
    "unavailable": "the database cannot be reached from this door",
    "session": "the database session is not the read-only one this door needs",
    "syntax": "the database could not read the statement",
    "unknown_name": "the statement names a table or a column db_schema does not list",
    "ambiguous_name": "a name in the statement could be more than one column",
    "grouping": "a column must be grouped or aggregated",
    "types": "a value does not have the type its place asks for",
    "division_by_zero": "the statement divides by zero",
    "not_allowed": "the database does not allow it",
    "failed": "the query failed",
})

#: A database's own condition codes, as the closed codes above; any other is ``failed``.
_SQLSTATES: "Mapping[str, str]" = MappingProxyType({
    "57014": "timeout", "42601": "syntax", "42703": "unknown_name", "42P01": "unknown_name",
    "42702": "ambiguous_name", "42712": "ambiguous_name", "42803": "grouping", "42804": "types",
    "42883": "types", "22P02": "types", "22007": "types", "22008": "types", "22003": "types",
    "22012": "division_by_zero", "42501": "not_allowed", "25006": "not_allowed"})
_STATUS = {"timeout": 504, "unavailable": 503, "session": 503, "failed": 500}


class QueryRefused(ValueError):
    """The call is refused. ``code`` is a key of :data:`ANSWERS` and the message is its sentence,
    which quotes nothing of what was asked."""

    def __init__(self, code: str) -> None:
        super().__init__(ANSWERS[code])
        self.code = code


class _Failed(Exception):
    """A step of ours that failed: the code, and the class of what was raised."""

    def __init__(self, code: str, error: str) -> None:
        super().__init__(code)
        self.code, self.error = code, error


# ───────────────────────────── what the host declares ─────────────────────────────

#: The words of a statement that are written as they are. Closed: what is not here is a name.
_KEYWORDS = frozenset("""
    select distinct all as from where group by having order asc desc limit offset join inner left
    right full outer cross on using union intersect except with and or not in is null true false like
    ilike between exists any case when then else end cast coalesce nullif greatest least over
    partition filter current_date current_timestamp""".split())
#: Those of them PostgreSQL does not reserve. Out of its construction it would read each as the name
#: of a table, a column or a function, so :meth:`_Reader._in_its_place` says where each is a word.
_NOT_RESERVED = frozenset("""
    by over partition filter between exists coalesce nullif greatest least
    join inner left right full outer cross is like ilike""".split())
#: The functions, all of the database's own catalog. None writes, waits, or reads a file or a setting; none
#: goes over one of its values once for each character of another, which is why BTRIM is called with the text
#: alone; and none makes a text longer than what it is given (``repeat``, ``lpad``, ``rpad``, ``format``,
#: ``string_agg``, ``array_fill`` and ``generate_series`` are not here) but TO_CHAR, which writes a few
#: characters for each one of its format: that is why the format is a text in quotes.
FUNCTIONS = frozenset("""
    count sum avg min max stddev variance bool_and bool_or abs round ceil floor trunc lower upper
    length btrim substr date_trunc date_part to_char now row_number rank dense_rank lag lead
    first_value last_value""".split())
_TYPES = frozenset("""
    text integer int bigint numeric boolean date time timestamp timestamptz interval""".split())
#: Words that open or belong to a statement that is not a plain read. As a name they would do
#: nothing; they are refused so that the agent is told, and nothing is sent.
_REFUSED_WORDS = frozenset("""
    insert update delete merge into returning copy truncate create alter drop comment grant revoke
    set reset show explain analyze vacuum cluster reindex refresh lock load import security
    listen unlisten notify begin start commit rollback abort savepoint release
    prepare execute deallocate declare fetch move close discard checkpoint call do for share nowait
    table values recursive lateral tablesample operator collate""".split())

#: What PostgreSQL reads after ``interval '1'`` as its unit, and what else is written there for one.
_UNITS = frozenset("""
    year month day hour minute second years months days hours minutes seconds""".split())

_NAME = re.compile(r"[a-z_][a-z0-9_]{0,47}")
_MAX_WORD = 48

#: What a name that keeps a secret is made of. The names are the host's, so the words come in English,
#: Portuguese and Spanish. A name is read three ways: with its underscores taken out, these anywhere in it…
_SECRET_ANYWHERE = tuple("""
    password passwd passphrase passcode pwd secret token apikey credential credencial credenciais hash
    encrypted cipher cookie bearer senha segredo contrasena contrasenia palavrapasse palabrapaso palabradepaso
    authorization authorisation authentication authcode autorizacao autorizacion autenticacao autenticacion
    sessionid sessionuuid sessiondata sessionkey sessid sessaoid idsessao sesionid idsesion
    connectionstring connstr databaseurl dburl dburi jdbcurl stringconexao cadenaconexion webhookurl
    privkey keystore keypair keyring keytab keyfile chaveprivada chavesecreta chaveacesso chaveapi
    claveprivada claveacceso claveapi
    pincode onetimecode accesscode securitycode verificationcode recoverycode recoveryphrase backupcode
    resetcode logincode unlockcode seedphrase codigoacesso codigodeacesso codigoverificacao
    codigodeverificacao codigoseguranca codigodeseguranca codigoacceso codigodeacceso codigoverificacion
    codigodeverificacion codigoseguridad codigodeseguridad""".split())
#: …these as one of its words, digits at the ends aside…
_SECRET_WORDS = frozenset("""
    key keys pass salt digest otp totp hotp mfa tfa 2fa pin cvv cvc dsn jwt oauth auth authn authz
    signature seed mnemonic nonce csrf xsrf sid private cert certificate pem pfx ppk pw psw
    pswd chave chaves clave claves""".split())
#: …and these at the end of a word.
_SECRET_ENDINGS = ("key", "keys", "pass", "chave", "clave")
#: Ordinary words that hold one of the above by accident. The WHOLE word, so that nothing is hidden
#: behind one: ``de_senha`` and ``codigodesenha`` are not ``desenha``.
_ORDINARY = re.compile(
    "secretar(?:y|ies|iat|ias?|ios?)|hashtags?|desenha(?:r|d[oa]s?|dor(?:a|es|as)?)?|resenhas?"
    "|(?:monkey|turkey|donkey|hockey|jockey|whiskey|enclave|conclave|autoclave)s?"
    "|(?:by|over|under|sur|tres|com|encom)pass")


def _looks_secret(name: str) -> bool:
    written = name.split("_")
    words = [word.strip("0123456789") for word in written]
    joined = "".join("-" if _ORDINARY.fullmatch(word) else word for word in words)
    return (any(part in joined for part in _SECRET_ANYWHERE)
            or not _SECRET_WORDS.isdisjoint([*written, *words])
            or any(word.endswith(_SECRET_ENDINGS) and not _ORDINARY.fullmatch(word) for word in words))


@dataclass(frozen=True)
class ReadableTable:
    """One table (or view) an outside agent may read, and the columns of it. What is not named here
    does not exist for the agent.

    ``columns`` maps each readable column to what the agent is told about it: its type, its meaning.
    ``scope_column`` is the column that holds whose the row is; it need not be a readable one. A
    table that has none cannot be listed: give it a view that does.

    A table or a column whose name looks like a secret's (a password, a token, a key, a hash…) is
    refused with a ``ValueError``. ``not_secret`` lets a name through — ``token_count`` — and is
    unsafe to fill without reading what the column holds: whatever is listed is given to somebody
    else's agent. A column that holds a document (JSON, a log) is readable whole, under any name.
    """

    name: str
    columns: "Mapping[str, str]"
    scope_column: str
    schema: str = "public"
    not_secret: "frozenset[str]" = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.columns, Mapping) or not self.columns:
            raise ValueError("a readable table names its columns")
        if not isinstance(self.not_secret, (set, frozenset)):
            raise TypeError("not_secret is a set of names")
        for name in (self.name, self.scope_column, self.schema, *self.columns):
            if not isinstance(name, str) or not _NAME.fullmatch(name):
                raise ValueError("a readable table takes plain lower-case names of up to 48 characters")
        for name in (self.name, *self.columns):
            if name in _KEYWORDS:
                raise ValueError(f"{name!r} is a word of the statement; give the table a view that renames it")
            if _looks_secret(name) and name not in self.not_secret:
                raise ValueError(f"{name!r} looks like it holds a secret, so an outside agent cannot read it")
        object.__setattr__(self, "columns", MappingProxyType(dict(self.columns)))


#: The most each limit can be: a slip of the keyboard, or a number that stands for «none», is no limit.
_CEILINGS: "Mapping[str, int]" = MappingProxyType({
    "timeout_ms": 600_000, "max_rows": 100_000,
    "max_bytes": 10_485_760,            # also the longest varchar(n) there is
    "max_cell_chars": 1_000_000, "max_statement_chars": 100_000, "max_concurrent": 100,
    "max_nesting": 100, "max_terms": 10_000})


@dataclass(frozen=True)
class QueryLimits:
    """What bounds one statement. Every number is a decision of the host: none has a default, and
    zero, a negative, a boolean, anything that is not an ``int`` or a number above the limit's own
    ceiling (``docs/DOOR.md`` lists them) is a ``ValueError``."""

    timeout_ms: int             #: the whole call: the wait for a slot, the connection, the rows
    max_rows: int
    max_bytes: int              #: of the answer, in UTF-8; and the characters of a value cast to text
    max_cell_chars: int         #: a longer value is cut there, and says so
    max_statement_chars: int
    max_concurrent: int         #: statements that run at once; a further one waits, on its own clock
    max_nesting: int            #: parentheses open at once, a function's and a sub-query's alike
    max_terms: int              #: names, values, calls, SELECTs and ``*`` in one statement, all together

    def __post_init__(self) -> None:
        for each in fields(self):
            value, ceiling = getattr(self, each.name), _CEILINGS[each.name]
            if type(value) is not int or not 0 < value <= ceiling:
                raise ValueError(f"{each.name} must be a positive integer of at most {ceiling}")


# ───────────────────────────── the statement ─────────────────────────────

#: Every name the agent writes is sent under one of these: a table's or an alias of one, and any
#: other. They never meet, so the name of a table does not stand for its whole row as a value. Our own
#: names begin with ``door_``.
_TABLE = "agent_table__"
_PREFIX = "agent__"
_TOKEN = re.compile(r"""
    (?P<space>[ \t\r\n]+)
  | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<number>(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?![A-Za-z0-9_.]))
  | (?P<string>'(?:[^'\\\x00]|'')*')
  | (?P<sign>::|<=|>=|<>|!=|-(?!-)|/(?!\*)|[(),.*+%=<>])""", re.X)


@dataclass(frozen=True)
class ScopedQuery:
    """What is sent: ``sql`` with one ``%s`` per table, ``params`` with the scope for each. Both are
    out of the ``repr``: one holds the agent's text, the other says whose data it is."""

    sql: str = field(repr=False)
    params: "tuple[str, ...]" = field(repr=False)
    tables: "tuple[str, ...]"


def _tokens(sql: Any, limits: QueryLimits) -> "list[tuple[str, str]]":
    if not isinstance(sql, str):
        raise QueryRefused("statement")
    if len(sql) > limits.max_statement_chars:
        raise QueryRefused("too_long")
    text = sql.strip().rstrip("; \t\r\n")
    out, at = [], 0
    while at < len(text):
        match = _TOKEN.match(text, at)
        if match is None:
            raise QueryRefused("characters")
        at = match.end()
        kind = str(match.lastgroup)
        if kind != "space":
            out.append((kind, match.group().lower() if kind == "word" else match.group()))
    opening = next((token for token in out if token != ("sign", "(")), None)
    if opening not in (("word", "select"), ("word", "with")):
        raise QueryRefused("statement")
    return out


#: A parenthesis after one of these holds a list, and its commas make no row.
_LISTS = FUNCTIONS | frozenset("over filter by using on cast exists coalesce nullif greatest least".split())
_COMPARES = frozenset(("=", "<>", "!=", "<", ">", "<=", ">="))
#: The words that are a value by themselves.
_VALUES = frozenset("null true false current_date current_timestamp".split())
_JOINS = frozenset(("join", "inner", "cross", "left", "right", "full", "outer"))
#: A left side of BETWEEN or IN ends where one of these stood, looking back. No sign of comparison is
#: here, nor the AND of a BETWEEN: ``a = b IS NULL IN (c)`` is read as ``((a = b) IS NULL) IN (c)``.
_NEW_OPERAND = frozenset(", and or select where when then else on having by".split())
_CLAUSE_ENDS = frozenset("where group having order limit offset union intersect except".split())
_SETS = frozenset(("union", "intersect", "except"))
#: Those that may follow a query in parentheses.
_AFTER_A_QUERY = _SETS | {"order", "limit", "offset"}
#: What may stand before a parenthesis that holds a table's place in a FROM.
_BEFORE_A_TABLE = frozenset(("from", ",", "join", "("))
#: The most digits of a number the agent writes, and its largest exponent…
_MAX_DIGITS = 40
#: …and the most characters of a text. Who reads the tables of a company needs no more, and a value is what the
#: server copies whole each time it is used: ``'1e130000'::numeric`` is a hundred and thirty thousand digits.
_MAX_TEXT = 2_000
#: What a database reads as a number when a text is given where one is due, with a cast or without.
_NUMBER = re.compile(r"[-+]?(?P<digits>0[xob][0-9a-f_]+|[0-9_]*(?:\.[0-9_]*)?)(?:e[-+]?(?P<power>[0-9_]+))?", re.I)
#: A format of TO_CHAR that may write a digit, an E and a digit, as ``9"e"99999`` does: something that is no
#: space, no sign that is always written and no letter in quotes (``~``, see ``_Reader._format``) on both sides of it.
#: A comma is none of those: before the first digit it writes nothing, and ``"1",e"13000"`` is ``1e13000``.
_WRITES_EXPONENT = re.compile(r"[^~\s;:/()e]e[-+]?[^~\s;:/()e]", re.I)
#: What the reader remembers of a token that is not a word or a sign of the statement.
_A_NAME, _A_VALUE, _A_TYPE = "a name", "a value", "a type"
#: How many BETWEEN and IN may stand one on the left side of another (see ``_Level.copies``). A BETWEEN
#: makes two copies whatever is written in it, so it may stand on one more: ``sum(case when a in (1, 2)
#: then 1 end) between 1 and 9`` is a plain question.
_MAX_COPIED = 1
#: How many EXISTS may be open at once. A planner that cannot turn one into a join plans it in two ways, with
#: all that is in it: each one inside another doubles the plannings. Two say «who has them all».
_MAX_EXISTS = 2
#: How many JOINs a statement may have, in all its queries together. A planner that can change the order of outer
#: joins (PostgreSQL 16 and later) keeps a copy of the condition of each for the others: ``_Level.on``.
_MAX_JOINS = 16
#: How many AND, OR and NOT a statement may have. A planner turns a NOT round: it writes again each of the
#: conditions under it, so what is in the parentheses of one is counted once more, as in a query. ``NOT NOT``,
#: which would do it with no parenthesis to count, is not read.
_MAX_CONDITIONS = 1_000
#: How long, in characters, a statement may be once every copy the server makes is written out
#: (``_Reader.written_out``). It is the ceiling of ``max_statement_chars``, so what is refused here is refused for
#: its copies. A character copied is some hundred bytes in a server, and what ``_COSTS``, ``_CELL`` and ``_COLUMN``
#: add is priced at 1,300 bytes each at most, for the longest number there is. So the bound is some 130 megabytes for
#: ONE ROW, and it is an estimate: the tests work it out again from the copies a server makes, and measure none.
_MAX_WRITTEN_OUT = _CEILINGS["max_statement_chars"]
#: The most columns PostgreSQL gives one query.
_MOST_COLUMNS = 1_664
#: What each of these adds to that length, once for each copy of it. The agent writes no long number, but a table
#: may hold one, a cast of a text that a table holds (``'1e99999'`` in the middle of a hash) is one, and products of
#: products are. The longest has 131,072 digits before its point and 16,383 after: 74 kilobytes, and 147 as a
#: text. Each sign, cast and call makes a value of its own, and all those of a row are held until the row ends. A
#: cast from or to a text writes it twice, a call may hold a sum of it (295 kilobytes) and ILIKE a copy in lower
#: case. A product is dearer: it goes over every digit of one number for each digit of the other, a deviation
#: squares each and takes a root, and a clock is looked at only between two of them. So: a hundred in a statement.
_COSTS: "Mapping[str, int]" = MappingProxyType({
    "*": 1_000, "/": 1_000, "%": 1_000, "stddev": 5_000, "variance": 5_000,
    "+": 100, "-": 100, "::": 100, "cast": 100, "coalesce": 100, "nullif": 100, "greatest": 100, "least": 100,
    "ilike": 300, "zone": 300, **{name: 300 for name in FUNCTIONS - {"stddev", "variance"}}})
_CAST_COSTS: "Mapping[str, int]" = MappingProxyType({"text": 300, "numeric": 200})
#: From how many products on a number may be long: each one of another doubles the digits, and three make some
#: six hundred out of the eighty that a number with an exponent stands for.
_PRODUCTS = 4
#: A longer text than this, in bytes, is a long value too, and so is what TO_CHAR writes with a longer format (a
#: ``J`` is seven characters); and what ROUND or TRUNC write when they are asked for more digits than
#: ``_MAX_DIGITS``, up to sixteen thousand zeros, or for as many as an expression says.
_SHORT_TEXT = 100
#: What each column costs in a statement that may hold a long value: for each step that holds it, and each column of
#: the answer besides. That row is kept by three steps of ours and written as a text twice, to be measured and to be
#: sent, each time in a buffer that doubles: some 1.4 megabytes for each long number in it.
_CELL, _ANSWER_CELL = 150, 1_300
#: What each column costs in ANY statement, for each step that carries it: a table may hold a text of some kilobytes,
#: and every step keeps the row.
_COLUMN = 10
#: How many steps a window is. It stores the rows, and keeps besides the first of them, the one it is at and those it
#: compares.
_WINDOW = 4
#: A number with an exponent, inside a text: ``'1e130000'::numeric::text`` is so many characters, and a
#: planner that works out what is constant keeps them in each copy.
_EXPONENT = re.compile(r"[0-9._]e[-+]?[0-9][0-9_]{2}", re.I)
_LONG_NUMBER = 5_000


def _in_quotes(tokens: "list[tuple[str, str]]") -> bool:
    """Do ``tokens`` begin with a text the agent wrote, alone or as all that LOWER or UPPER is given?"""
    (kind, text), (_, opening), (given, _), (_, closing) = (tokens + [("", "")] * 4)[:4]
    return kind == "string" or (
        text in ("lower", "upper") and (opening, given, closing) == ("(", "string", ")"))


@dataclass
class _Level:
    """One open parenthesis, one open CASE, or the statement itself (the first)."""

    kind: str                   #: statement, query, tables, list, in, group or case
    opener: str = ""            #: what stood before the parenthesis
    clause: str = ""            #: with, select or from while in one; "" anywhere else
    cte: str = ""               #: in a WITH: the last name it gave
    condition: bool = False     #: in a FROM: after an ON, where names are columns again
    query: bool = False
    offset: bool = False        #: the query says its own OFFSET
    cast: bool = False
    #: What the parenthesis can hold, where it may not hold just anything: a query, or a join too. PostgreSQL
    #: reads none around one table, so it is refused here, and is not the database's to refuse.
    must: "tuple[str, ...]" = ()
    said: int = 0               #: the words and signs of this level, its own ``)`` among them…
    held: str = ""              #: …what the last parenthesis inside it held (a query, a join)…
    joined: bool = False        #: …and whether a JOIN is one of its words
    row: bool = False           #: a list of values that is no call's and no clause's: a row
    #: A database reads ``a BETWEEN b AND c`` and ``a IN (b, c)`` as comparisons that each hold a copy
    #: of ``a``. This is how many deep such copies are in the operand being read…
    copies: int = 0
    deepest: int = 0            #: …and in this whole level.
    between: bool = False       #: a BETWEEN waits for the AND of its own
    base: int = 0               #: in a CASE: the length of what stands before the first WHEN
    items: int = 1              #: what the commas of a list, or of a select list, separate
    depth: int = 1              #: the queries around: a planner copies each one whole before it reads it
    #: The characters, with the copies written out, of the operand being read…
    operand: int = 0
    built: int = 0              #: …and of the level before it.
    cells: int = 0              #: In the same two, the columns that would hold a long number, one for each…
    kept: int = 0               #: …step that carries it: a query is copied with the operand it is in.
    #: Of the FROM being read: its tables, their aliases, and the columns they have in all.
    names: "set[str]" = field(default_factory=set)
    width: int = 0
    given: int = 0              #: …and those of them that a query of the agent's gives, and no table
    waiting: int = 0            #: its JOINs that have not had their ON or their USING yet
    ordering: bool = False      #: the keys being read are those of an ORDER BY
    keys: int = 0               #: what an ORDER BY, a GROUP BY and the like sort by: a column more, each
    sorting: bool = False       #: …and the commas here separate such
    on: int = 0                 #: the length of what follows its ONs…
    outer: int = 0              #: …and its outer joins, for each of which a planner may write that again
    steps: int = 0              #: the tables and the windows: a plan has a step for each…
    stars: "list[str]" = field(default_factory=list)    #: …and this is whose columns its ``*`` stand for
    columns: int = 0            #: the most columns a query of this level gives

    @property
    def naming(self) -> bool:
        """Is a bare name here a table's, or an alias of one?"""
        return self.clause == "with" or (self.clause == "from" and not self.condition)


class _Reader:
    """The statement in this module's words. One pass; each token is looked at once.

    ``written_out`` is what the server has to build before it runs anything, in characters: every one the
    agent wrote, once for each query around it and once more for each copy of the operand it is in, and one
    for each column a ``*`` stands for or a join or a window carries."""

    def __init__(self, tables: "Sequence[ReadableTable]", limits: QueryLimits) -> None:
        self._listed = frozenset(name for table in tables for name in (table.name, *table.columns))
        self._limits = limits
        self._widths = {table.name: len(table.columns) for table in tables}     # and each WITH, as it ends
        self._withs: "set[str]" = set()
        self._products = 0
        self.out: "list[str]" = []
        self.tables: "set[str]" = set()         # every name that stood where a table's does
        self._levels = [_Level("statement")]
        self._open = self._terms = self._exists = self._full = self._joins = self._conditions = 0
        self._before = self._before_that = ""
        self._then = ""                         # the token after the next
        self._unnamed = 0                       # the queries in a FROM that were given no name
        self._ended = False                     # did a value, or a table, end just before?
        self._type_next = False
        self._item = self._named = ""           # what stood before the last name, and the name
        self._exponent = self._to_numeric = False       # a text holds a long one; and something is cast
        self._long = False                              # a value of another kind may be long
        self.written_out = 0

    def read(self, tokens: "list[tuple[str, str]]") -> str:
        for at, (kind, text) in enumerate(tokens):
            (after_kind, after), (_, then) = (tokens[at + 1:at + 3] + [("", "")] * 2)[:2]
            self._then = then
            self._levels[-1].said += 1
            self._add(self._levels[-1], len(text) * self._levels[-1].depth)
            if self._type_next and text not in _TYPES:
                raise QueryRefused("type")
            if kind == "string":
                # ends in ASCII quotes and holds no backslash: a literal under any setting
                try:
                    text.encode("utf-8")
                except UnicodeEncodeError:
                    raise QueryRefused("characters") from None
                self._count()
                self._literal(text[1:-1], after)
                self._levels[-1].operand += _LONG_NUMBER * bool(_EXPONENT.search(text))
                self._write(text.replace("%", "%%"), _A_VALUE, ended=True)
            elif kind == "number":
                self._count()
                if len(text) - ("." in text) > _MAX_DIGITS:
                    raise QueryRefused("number")
                if text[0] == "." and (self._ended or self._before == "."):     # ``o.5``: after a value it is no number
                    raise QueryRefused("characters")
                self._write("0" * (text[0] == ".") + text, _A_VALUE, ended=True)
            elif kind == "sign":
                if text == "," and self._levels[-1].opener == "to_char":
                    if (after_kind, then) != ("string", ")"):
                        raise QueryRefused("pattern")
                    self._format(after[1:-1])
                elif text == "," and self._levels[-1].opener in ("round", "trunc"):
                    self._long |= (after_kind, then) != ("number", ")") or float(after) > _MAX_DIGITS
                self._sign(text, after)
            else:
                self._word(text, after_kind, after)
                if self._before in ("like", "ilike") and not _in_quotes(tokens[at + 1:at + 5]):
                    raise QueryRefused("pattern")           # it is tried at every place of the text
        if self._type_next:
            raise QueryRefused("type")
        if self._open:
            raise QueryRefused("parentheses")
        self._joined(self._levels[0])
        if self._exponent and self._to_numeric:             # SUBSTR may take the number out of the text
            raise QueryRefused("number")
        self._selected(whole := self._levels[0])            # what is in a CASE nobody ended is no statement
        long = self._long or self._to_numeric or self._products >= _PRODUCTS
        whole.built += ((whole.kept + whole.cells) * _CELL + whole.columns * _ANSWER_CELL) * long
        # a column FULL JOIN … USING merges is written as one of each table, wherever it is named
        self.written_out = (whole.built + whole.operand) * (1 + self._full)
        if self.written_out > _MAX_WRITTEN_OUT:
            raise QueryRefused("too_many")
        return " ".join(self.out)

    def _write(self, text: str, said: str, *, ended: bool = False) -> None:
        self.out.append(text)
        self._before_that, self._before, self._ended = self._before, said, ended

    def _count(self) -> None:
        self._terms += 1
        if self._terms > self._limits.max_terms:
            raise QueryRefused("too_many")

    def _add(self, level: _Level, length: int) -> None:
        level.operand += length
        if level.clause == "from" and level.condition:
            level.on += length

    def _copy(self, level: _Level, times: int) -> None:
        self._add(level, level.operand * (times - 1))
        level.cells *= times

    def _new_operand(self, level: _Level) -> None:
        level.built += level.operand
        level.kept += level.cells
        level.copies = level.operand = level.cells = 0

    @staticmethod
    def _joined(level: _Level) -> None:
        """A FROM, or one of the tables between its commas, ends here: has each of its JOINs had what joins it?"""
        if level.waiting:
            raise QueryRefused("join")

    def _selected(self, level: _Level) -> None:
        """A SELECT ends here, and its FROM is known: what its stars stand for and its steps carry. A star
        of a table that is not in its FROM is one of a query around it."""
        columns = level.items - len(level.stars) + sum(
            level.width if star in level.names or not star else _MOST_COLUMNS for star in level.stars)
        level.built += (columns + level.width) * max(level.steps, 1) * level.depth * _COLUMN + level.on * level.outer
        level.columns = max(level.columns, min(columns, _MOST_COLUMNS))
        level.kept += (min(columns, _MOST_COLUMNS) + level.given + level.keys) * max(level.steps, 1)
        level.items, level.width, level.steps, level.names, level.stars = 1, 0, 0, set(), []
        level.given = level.keys = level.on = level.outer = 0

    # — values

    def _literal(self, text: str, after: str) -> None:
        """No text the agent writes is long, or stands for a long number. One that is only compared is not cast,
        so it may have more digits (a bar code has), and hold an exponent by accident (a UUID does)."""
        if len(text) > _MAX_TEXT:
            raise QueryRefused("text")
        compared = after != "::" and (self._before in _COMPARES or self._before in ("like", "ilike")
                                      or self._levels[-1].kind == "in")
        self._long |= not compared and len(text.encode()) > _SHORT_TEXT
        number = _NUMBER.fullmatch(text.strip())
        if number is not None and number["digits"].strip("._"):
            power = (number["power"] or "").replace("_", "")
            if int(power or 0) > _MAX_DIGITS or (
                    not compared and sum(map(str.isalnum, number["digits"])) > _MAX_DIGITS):
                raise QueryRefused("number")
        elif not compared and _EXPONENT.search(text):
            self._exponent = True

    def _format(self, text: str) -> None:
        written = re.sub('"([^"]*)"', lambda words: re.sub("[a-df-z]", "~", words[1], flags=re.I), text)
        self._exponent = self._exponent or bool(_WRITES_EXPONENT.search(written))

    # — signs

    def _sign(self, text: str, after: str) -> None:
        level = self._levels[-1]
        if text == "(":
            self._opening(level, after)
        elif text == ")":
            self._closing(after)
            return
        elif text == ",":
            if level.opener == "btrim":
                raise QueryRefused("trim")
            if level.must and not level.query:
                raise QueryRefused("parentheses")           # ``from (a, b)``: neither a join nor a query
            self._joined(level)
            self._new_operand(level)
            level.condition = False
            level.items += level.kind == "in" or level.clause == "select"
            level.keys += level.sorting
            if (level.kind == "group" or level.opener == "by") and not level.query:
                level.row = True
        elif text == "." and self._before != _A_NAME:
            self._item = ""
        elif text == "*" and self._before != "(":           # ``count(*)``
            self._count()
        if text == "*" and not (self._ended and after not in (",", "from", ")")):
            self._star(level, after)
        elif text in _COSTS:
            level.operand += _COSTS[text]
            self._products += text in ("*", "/")
        self._write("%%" if text == "%" else text, text)
        self._type_next = text == "::"

    def _opening(self, level: _Level, after: str) -> None:
        self._open += 1
        if self._open > self._limits.max_nesting:
            raise QueryRefused("nested")
        opener, clause = self._before, ""
        if opener == "exists":
            self._exists += 1
            if self._exists > _MAX_EXISTS:
                raise QueryRefused("nested")
        if after in ("select", "with"):
            kind = "query"
        elif (opener in _LISTS and (opener != "by" or self._before_that == "group")) or opener == _A_TYPE:
            kind = "list"                                   # ORDER BY (a, b) sorts by a row, and builds it
        elif level.naming:
            kind, clause = "tables", "from"
        elif opener == "in":
            kind = "in"
        else:
            kind = "group"
        must: "tuple[str, ...]" = ()
        if opener in _SETS or opener in ("all", "distinct") and self._before_that in _SETS:
            must = ("query",)
        elif kind == "tables":
            must = ("query",) if level.clause == "with" else ("query", "join")
        if kind in ("query", "tables") and level.naming and level.clause == "from" and (
                opener not in _BEFORE_A_TABLE):
            raise QueryRefused("parentheses")
        # the first of a GROUP BY (a, b) was counted with its BY, and that of a DISTINCT ON was not
        sorting = kind == "list" and (opener == "by" or (opener, self._before_that) == ("on", "distinct"))
        self._levels.append(_Level(kind, opener, clause, query=kind == "query", cast=opener == "cast",
                                   must=must,
                                   sorting=sorting, keys=sorting and opener == "on",
                                   # two at once may be a query made of queries
                                   depth=level.depth + (after in ("select", "with", "(")) + (opener == "not")))

    def _closing(self, after: str) -> None:
        while self._levels[-1].kind == "case":              # never ended: the database will say so
            self._leave()
        if len(self._levels) == 1:
            raise QueryRefused("parentheses")
        self._open -= 1
        level = self._levels[-1]
        # with two words, its own parenthesis is all there is around another, which says what it holds
        holds = "query" if level.query else "join" if level.joined else level.held if level.said == 2 else ""
        if level.must and holds not in level.must:
            raise QueryRefused("parentheses")
        self._joined(level)
        self._leave()
        self._levels[-1].held = holds
        self._exists -= level.opener == "exists"
        parent = self._levels[-1]
        if level.row and (after == "::" or not (
                after in _COMPARES or after in ("in", "not") or level.opener in _COMPARES
                or parent.kind == "in" and after in (",", ")")
                or level.kind == "list" and (after in ("", ",", ")") or after in _CLAUSE_ENDS))):
            raise QueryRefused("row")                       # compared, column by column, it is never built
        if level.query and not level.offset and level.opener not in ("exists", "as"):
            # A fence: without it a planner may write what is selected here into every place outside
            # that uses it, and that doubles at each level. EXISTS selects nothing, and what follows
            # AS is already MATERIALIZED.
            self.out.append("OFFSET 0")
        self._write(")", ")", ended=True)
        if holds == "query" and parent.clause == "from" and parent.naming and not (
                # with two words, the parentheses around are all there is, or hold what is made of this one
                parent.kind == "tables" and parent.said == 1 and (after == ")" or after in _AFTER_A_QUERY)
                or self._names_it(parent, after)):
            self._unnamed += 1                              # PostgreSQL reads none without a name before its 16
            self.out.append(f'AS "door_query_{self._unnamed}"')

    def _names_it(self, level: _Level, after: str) -> bool:
        """Is ``after`` the name of the query that ended, or the AS before it?"""
        return after == "as" or _NAME.fullmatch(after) is not None and not (
            after in _KEYWORDS and self._in_its_place(level, after, self._then))

    def _leave(self) -> _Level:
        level = self._levels.pop()
        parent = self._levels[-1]
        parent.copies = max(parent.copies, level.deepest)
        parent.deepest = max(parent.deepest, level.deepest)
        if level.query:
            self._selected(level)
            parent.columns = max(parent.columns, level.columns)
            level.width, level.steps, level.given, level.keys = level.columns, 1, level.columns, 0
        if level.opener == "as" and parent.clause == "with":
            self._widths[parent.cte] = max(level.width, self._widths.get(parent.cte, 0))
            self._withs.add(parent.cte)
        elif parent.naming or not level.query:
            parent.width += level.width
            parent.given += level.given
            parent.keys += level.keys
            parent.on += level.on
            parent.outer += level.outer
            parent.steps += level.steps
            parent.names |= level.names
        if parent.naming and level.kind == "list" and level.opener != "using":  # a call, where a table stands
            parent.width, parent.steps, parent.given = parent.width + 1, parent.steps + 1, parent.given + 1
        if level.kind == "in":
            self._copy(parent, level.items)
        self._add(parent, (level.built + level.operand) * (2 if level.opener == "exists" else 1))
        parent.cells += level.kept + level.cells
        return level

    def _star(self, level: _Level, after: str) -> None:
        if level.clause == "select":
            level.stars.append(self._named if self._before == "." else "")
        if self._before == "." and not (
                level.clause == "select" and after in (",", "from")
                and self._item in ("select", "all", "distinct", ",", ")")):
            raise QueryRefused("row")                       # ``t.*`` in an expression is a whole row

    # — words

    def _word(self, text: str, after_kind: str, after: str) -> None:
        level = self._levels[-1]
        plain = self._before not in (".", "as")             # after either, any word is a name
        if text == "interval" and self._before != "." and (
                (after_kind in ("string", "number") and self._then in _UNITS) or self._type_next and after in _UNITS):
            raise QueryRefused("interval")
        if self._type_next:
            self._type_next = False
            level.operand += _CAST_COSTS.get(text, 0)
            self._to_numeric = self._to_numeric or text == "numeric"
            # cut where it is made: a text that holds a text doubles its quotes, each time
            self._write(f"varchar ( {self._limits.max_bytes} )" if text == "text" else text, _A_TYPE,
                        ended=True)
        elif plain and text in _TYPES and after_kind == "string" and not level.naming:
            self._write(text, _A_TYPE)
        elif plain and text in _KEYWORDS and self._in_its_place(level, text, after):
            self._keyword(level, text, after)
        elif plain and self._in_a_phrase(level, text, after_kind, after):
            level.operand += _COSTS.get(text, 0)
            self._write(text.upper(), text)
        elif after == "(":
            if text not in FUNCTIONS or not plain:
                raise QueryRefused("word" if text in _REFUSED_WORDS else "function")
            self._count()
            level.operand += _COSTS[text]
            self._products += text in ("stddev", "variance")
            self._write(f"pg_catalog.{text}", text)
        elif (text in _REFUSED_WORDS and text not in self._listed) or len(text) > _MAX_WORD:
            raise QueryRefused("word" if text in _REFUSED_WORDS else "characters")
        else:
            self._name(level, text, after)

    def _name(self, level: _Level, text: str, after: str) -> None:
        self._count()
        dotted = self._before == "."
        self._item, self._named = self._before, text
        if level.clause == "with":
            level.cte = text
        elif level.naming:
            level.names.add(text)
            if not self._ended and self._before != "as":    # …or it is the alias of what ended
                level.width, level.steps = level.width + self._widths.get(text, 0), level.steps + 1
                level.given += self._widths[text] if text in self._withs else 0
        table = not dotted and (after == "." or level.naming)
        if table:
            self.tables.add(text)
        self._write(f'"{_TABLE if table else _PREFIX}{text}"', _A_NAME, ended=True)

    def _in_its_place(self, level: _Level, word: str, after: str) -> bool:
        """Is ``word`` the word of a construction here? A reserved one can be nothing else."""
        before = self._before
        after_a_table = level.clause == "from" and self._ended and before != "not"
        after_a_value = self._ended and not level.naming
        if word not in _NOT_RESERVED:
            return True
        if word == "join":
            return after_a_table or before in _JOINS - {"join"}
        if word == "outer":
            return before in ("left", "right", "full") and after == "join"
        if word in _JOINS:
            return after_a_table and after in ("join", "outer")
        if word == "by":
            return before in ("group", "order", "partition")
        if word == "partition":
            return before == "(" and level.opener == "over" and after == "by"
        if word in ("over", "filter"):
            return before == ")" and after == "(" and after_a_value
        if word in ("between", "is", "like", "ilike"):
            return after_a_value and (word, before) != ("is", "not")
        return after == "(" and not level.naming            # EXISTS, COALESCE, NULLIF, GREATEST, LEAST

    def _in_a_phrase(self, level: _Level, word: str, after_kind: str, after: str) -> bool:
        """Is ``word`` a word of NULLS FIRST, NULLS LAST or AT TIME ZONE? In any other place it is a name, and a column
        may have it (``time``), so none of these is in ``_KEYWORDS``. What PostgreSQL would read here as a construction
        that this door does not read is refused, with the sentence that says what to write."""
        before, ended = self._before, self._ended and self._before != "not"     # ``a NOT``: ``a`` still ended
        if word == "natural" and level.clause == "from" and self._ended and after in _JOINS:
            raise QueryRefused("join")
        if word in ("rows", "range", "groups") and level.opener == "over" and (
                self._ended or before in ("(", "asc", "desc", "first", "last")):
            raise QueryRefused("frame")
        if word == "nulls":
            return level.ordering and (ended or before in ("asc", "desc")) and after in ("first", "last")
        if word in ("first", "last"):
            return before == "nulls"
        if word == "at":
            return ended and not level.naming and (after, self._then) == ("time", "zone")
        if word == "zone" and before == "time" and after_kind != "string":
            raise QueryRefused("zone")
        return (before, word) in (("at", "time"), ("time", "zone"))

    def _keyword(self, level: _Level, word: str, after: str) -> None:
        said, ended = word.upper(), word in _VALUES
        if ended:
            self._count()
            if level.naming:                                # CURRENT_DATE is a table of one column here
                level.width, level.steps = level.width + 1, level.steps + 1
        if word in ("and", "or", "not"):
            self._conditions += 1
            if self._conditions > _MAX_CONDITIONS or word == self._before == "not":
                raise QueryRefused("conditions")
        if word in ("in", "between"):
            level.copies += 1
            if level.copies > _MAX_COPIED + (word == "between"):
                raise QueryRefused("nested")
            level.deepest = max(level.deepest, level.copies)
            if word == "between":
                level.between = True
                self._copy(level, 2)
        elif word == "and" and level.between:
            level.between = False
        elif word in _NEW_OPERAND:
            if word == "when":                              # a constant is copied into each comparison
                level.base = level.base or level.operand
                level.built += level.base
            self._new_operand(level)
        level.steps += _WINDOW * (word == "over")
        level.operand += _COSTS.get(word, 0)
        if word == "by" or word in _CLAUSE_ENDS or word == "select":
            level.sorting = word == "by"
            level.ordering = (self._before, word) == ("order", "by")
            level.keys += level.sorting
        if word == "not":
            ended = self._ended                             # ``a NOT BETWEEN``: ``a`` still ended
        elif word == "case":
            self._levels.append(_Level("case", cast=level.cast, depth=level.depth))
        elif word == "end":
            ended = True
            if level.kind == "case":
                self._leave()
        elif word in ("select", "with"):
            level.clause = word
            if word == "select":
                self._count()
                self._selected(level)                       # the one before a UNION
        elif word == "from" and not (self._before == "distinct" and self._before_that in ("is", "not")):
            level.clause, level.condition = word, False
        elif word in ("on", "using") or word in _JOINS:
            if word in ("on", "using") and level.clause == "from":
                level.waiting -= 1
                if level.waiting < 0:
                    raise QueryRefused("join")
            level.waiting += word == "join" and self._before != "cross"
            level.condition = word == "on" or word == "using" and level.condition
            self._full += word == "full"
            self._joins += word == "join"
            level.joined = level.joined or word == "join"
            level.outer += word in ("left", "right", "full")
            if self._joins > _MAX_JOINS:
                raise QueryRefused("joins")
        elif word in _CLAUSE_ENDS:
            if level.must and not level.query and (
                    (level.said, level.held) != (2, "query") or word not in _AFTER_A_QUERY):
                raise QueryRefused("parentheses")           # ``(a where …)``, ``(a union select …)``
            self._joined(level)
            level.clause = ""
            level.offset = level.offset or word == "offset"
            level.query = level.query or level.kind in ("group", "tables", "in")
        elif word == "as":
            self._type_next = level.cast
            if after == "(" and level.clause == "with":
                said = "AS MATERIALIZED"                    # a WITH of the agent's, fenced too
        self._write(said, word, ended=ended)


def _check_scope(scope: Any) -> str:
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("a database tool needs the company it reads for")
    return scope


def scoped_query(sql: Any, *, scope: str, tables: "Sequence[ReadableTable]",
                 limits: QueryLimits) -> ScopedQuery:
    """The agent's ``sql`` as the statement that is sent, or :class:`QueryRefused`. PURE.

    A statement that names no listed table is refused, so what is sent always carries the scope as a
    parameter; with a parameter, a driver uses the protocol that takes ONE statement. Names are read
    without case, as a database reads an unquoted name.
    """
    _check_scope(scope)
    reader = _Reader(tables, limits)
    asked = reader.read(_tokens(sql, limits))
    used = [table for table in tables if table.name in reader.tables]
    if not used:
        raise QueryRefused("no_table")
    declared = ", ".join(
        f'"{_TABLE}{table.name}" AS MATERIALIZED (SELECT '
        + ", ".join(f'"{column}" AS "{_PREFIX}{column}"' for column in table.columns)
        + f' FROM "{table.schema}"."{table.name}" WHERE "{table.scope_column}" = %s)'
        for table in used)
    # The answer is always one row or more: how many rows there were (one past the ceiling, at most)
    # beside each row that fits, or beside nothing when none does.
    return ScopedQuery(
        sql=(f"WITH {declared}, "
             f"door_rows AS MATERIALIZED (SELECT * FROM ({asked}) AS door_asked "
             f"LIMIT {limits.max_rows + 1}), "
             "door_sized AS (SELECT door_rows.*, "
             "pg_catalog.sum(pg_catalog.octet_length(CAST(door_rows AS text))) "
             "OVER (ROWS UNBOUNDED PRECEDING) AS door_bytes, "
             "pg_catalog.row_number() OVER () AS door_position FROM door_rows) "
             "SELECT door_count.door_total, door_sized.* "
             "FROM (SELECT pg_catalog.count(*) AS door_total FROM door_rows) AS door_count "
             f"LEFT JOIN door_sized ON door_sized.door_bytes <= {limits.max_bytes} "
             "ORDER BY door_sized.door_position"),
        params=(scope,) * len(used), tables=tuple(table.name for table in used))


# ───────────────────────────── the answer ─────────────────────────────

def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _cell(value: Any, max_chars: int) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    text = _dumps(value) if isinstance(value, (dict, list)) else str(value)
    if len(text) > max_chars:
        text = f"{text[:max_chars]}…[{len(text)} chars]"
    return text.encode("utf-8", "replace").decode("utf-8")      # half a surrogate pair is no text


def render_rows(columns: "Sequence[str]", rows: "Sequence[Sequence[Any]]", *, more: bool,
                max_bytes: int, max_cell_chars: int) -> str:
    """The answer as ONE valid JSON document of at most ``max_bytes``: rows are left out from the end
    until it fits, and ``cut`` says that there were more. PURE."""
    out: "list[list[Any]]" = []
    size = len(_dumps({"columns": list(columns), "rows": [], "row_count": len(rows),
                       "cut": False}).encode("utf-8"))
    if size > max_bytes:
        raise QueryRefused("too_large")
    for row in rows:
        cells = [_cell(value, max_cell_chars) for value in row]
        size += len(_dumps(cells).encode("utf-8")) + 2
        if size > max_bytes:
            more = True
            break
        out.append(cells)
    return _dumps({"columns": list(columns), "rows": out, "row_count": len(out), "cut": more})


# ───────────────────────────── the tools ─────────────────────────────

#: What prepares the session. The last one is a mark of ours, which holds in a transaction and nowhere
#: else: a connection that commits by itself does none of the six, and says nothing of it.
#:
#: The two before it are what the ROWS of a statement are bounded by. A hash keeps them in memory: that of an
#: EXCEPT or an INTERSECT whatever it takes, and that of a join when they all have one value (``on a.x * 0 = b.x * 0``),
#: since a planner chooses a hash by the rows it EXPECTS. With both off, what a statement groups, joins and
#: subtracts is sorted, or gone over in a loop, and a sort goes to disk past ``work_mem`` and stops at
#: ``temp_file_limit``, which are the login's. No setting turns off the hash of an ``IN (SELECT …)``: ``docs/DOOR.md`` says what bounds it.
_PREPARE = ("SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = {timeout_ms}",
            "SET LOCAL search_path = ''", "SET LOCAL enable_hashagg = off", "SET LOCAL enable_hashjoin = off",
            "SET LOCAL cogno_door.mark = 'open'")
#: What the session IS, asked after it was prepared and before the agent's statement…
_SESSION = ("SELECT pg_catalog.current_setting('transaction_read_only'), "
            "(SELECT setting FROM pg_catalog.pg_settings WHERE name = 'statement_timeout'), "
            "pg_catalog.current_setting('search_path'), "
            "pg_catalog.current_setting('cogno_door.mark', true), "
            "(SELECT pg_catalog.bool_or(rolsuper) FROM pg_catalog.pg_roles "
            "WHERE rolname IN (session_user, current_user))")
#: …and how a database writes that no schema is searched.
_NO_SCHEMA = '""'

#: How long, in seconds, a driver has to obey each time an abandoned statement is told to stop. Nobody
#: waits for it: neither the caller nor the next statement.
_GRACE = 1.0
#: What a task may end with. Anything else that is raised, an ``Exception`` or not, stops at our line:
#: its text may quote a row.
_ENDINGS = (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt, SystemExit)

#: ``connect(scope)`` → an open connection of the shape of psycopg 3's ``AsyncConnection``: rows as
#: tuples, ``%s`` parameters, a transaction that opens with the first statement (no autocommit).
Connect = Callable[[str], Awaitable[Any]]


class DatabaseTools:
    """The package (:class:`~cogno_mcp.door.packages.ToolPackage`): ``db_schema`` and ``db_query``.

    ``connect`` is awaited once per statement with the company's id, so a host that also isolates
    inside the database — a policy per row, a login per company — sets that on the connection it
    returns. The connection is closed after the statement and never committed. One whose statement was
    abandoned is closed too, so ``close()`` has to end it: a pool must not lend it again.

    ``enabled`` is asked on every message; only ``True`` opens the tools. ``db_query`` answers a
    caller on this machine; ``local_only=False`` answers every holder of the link, which is unsafe
    where the link travels: whoever reads it reads the company's listed tables.

    ``extra_args`` are JSON-schema properties every tool also asks for, all required, that the tools
    do not read: the host's, for its trail.
    """

    name = "database"

    def __init__(self, *, connect: Connect, tables: "Sequence[ReadableTable]", limits: QueryLimits,
                 enabled: "Callable[[DoorCall], bool]", local_only: bool = True,
                 extra_args: "Optional[Mapping[str, Mapping[str, Any]]]" = None) -> None:
        if not callable(connect) or not callable(enabled):
            raise TypeError("connect and enabled are functions: an address is never given here")
        if not isinstance(limits, QueryLimits):
            raise TypeError("limits is a QueryLimits")
        self._tables = tuple(tables)
        if not self._tables or not all(isinstance(table, ReadableTable) for table in self._tables):
            raise ValueError("tables is a list of ReadableTable, and not an empty one")
        if len({table.name for table in self._tables}) != len(self._tables):
            raise ValueError("a table is listed once")
        self._extra = dict(extra_args or {})
        if not {"sql", "table"}.isdisjoint(self._extra):
            raise ValueError("sql and table are the tools' own arguments")
        self._connect, self._limits, self._enabled = connect, limits, enabled
        self._local_only = local_only is not False
        self._slots = asyncio.Semaphore(limits.max_concurrent)
        self._tasks: "set[asyncio.Future[None]]" = set()     # a loop alone does not keep them alive

    async def open(self, call: DoorCall) -> "Optional[OpenDatabaseTools]":
        if self._enabled(call) is not True:
            return None
        return OpenDatabaseTools(self, scope=call.tenant_id, local=call.local)

    def _specs(self) -> "tuple[dict[str, Any], ...]":
        def spec(name: str, description: str, own: "dict[str, Any]", required: "list[str]"
                 ) -> "dict[str, Any]":
            return {"name": name, "description": description,
                    "inputSchema": {"type": "object", "properties": {**own, **self._extra},
                                    "required": [*required, *self._extra],
                                    "additionalProperties": False}}

        limits = self._limits
        return (
            spec(DB_SCHEMA,
                 "The tables db_query can read and what each column holds; no rows. Without `table`, "
                 "every table; with it, that one.",
                 {"table": {"type": "string"}}, []),
            spec(DB_QUERY,
                 "Run ONE SELECT (or WITH ... SELECT) on the tables db_schema lists; PostgreSQL syntax. "
                 "It sees only the rows of this link's company and can write nothing. At most "
                 f"{limits.max_rows} rows, {limits.max_bytes} bytes and {limits.timeout_ms} ms; `cut` "
                 "says that there were more rows. No comments, quoted names or schema names. Functions: "
                 f"{', '.join(sorted(FUNCTIONS))}."
                 + (" Local callers only." if self._local_only else ""),
                 {"sql": {"type": "string"}}, ["sql"]))

    async def _ask(self, query: ScopedQuery, scope: str) -> "_Read | _Failed":
        """What the statement gave, or the code of what went wrong. Whoever waits here is answered when
        the clock ends, and let go when cancelled, whatever the driver and the server are doing."""
        call = _Call()
        task = self._start(self._run(query, scope, call))
        try:
            await asyncio.wait({task}, timeout=self._limits.timeout_ms / 1000)
        finally:
            if not task.done():
                call.abandoned = True
                task.cancel()
                self._free(call)
                self._start(self._put_out(task, call))
        if call.outcome is not None:                    # …which may be there while the connection closes
            return call.outcome
        return (_Failed("timeout", "TimeoutError") if call.abandoned
                else _Failed("failed", "CancelledError"))

    def _start(self, work: "Coroutine[Any, Any, None]") -> "asyncio.Future[None]":
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _free(self, call: "_Call") -> None:
        if call.slot:
            call.slot = False
            self._slots.release()

    async def _run(self, query: ScopedQuery, scope: str, call: "_Call") -> None:
        """One statement, from its slot to the end of its connection. It leaves ``call.outcome`` and it
        RETURNS nothing and RAISES nothing but its own cancellation: a loop writes down what a task
        ended with when nobody asks, and an exception of the database's quotes a row."""
        await self._slots.acquire()
        call.slot = True
        try:
            call.outcome = await self._read(query, scope, call)
        except _ENDINGS:
            raise
        except BaseException as exc:  # noqa: BLE001 — a group of a driver's may be no Exception
            call.outcome = _failure(exc)
        finally:
            try:
                await self._close(call)
            finally:
                self._free(call)

    async def _read(self, query: ScopedQuery, scope: str, call: "_Call") -> "_Read":
        limits = self._limits
        call.go_on()
        try:
            call.conn = await self._connect(scope)
        except Exception as exc:  # noqa: BLE001 — its message may hold the address
            raise _Failed("unavailable", type(exc).__name__) from None
        async with call.conn.cursor() as cur:
            for text in (*_PREPARE, _SESSION):
                call.go_on()
                await cur.execute(text.format(timeout_ms=limits.timeout_ms))
            said = tuple(await cur.fetchone() or ())
            if (said[:-1] != ("on", str(limits.timeout_ms), _NO_SCHEMA, "open")
                    or said[-1] is not False):
                raise _Failed("session", "SessionCheck")
            call.go_on()
            await cur.execute(query.sql, query.params)
            columns = [str(each.name).removeprefix(_PREFIX) for each in cur.description]
            rows = await cur.fetchmany(limits.max_rows + 1)
        kept = [row[1:-2] for row in rows if row[-1] is not None][:limits.max_rows]
        return _Read(columns[1:-2], kept, rows[0][0] > len(kept))

    async def _close(self, call: "_Call") -> None:
        if call.conn is None:
            return
        try:
            await call.conn.close()
        except _ENDINGS:
            raise
        except BaseException as exc:  # noqa: BLE001 — the answer is already read, or already failed
            _log("close", type(exc).__name__)
        call.conn = None

    async def _put_out(self, task: "asyncio.Future[None]", call: "_Call") -> None:
        """An abandoned statement, out of everybody's way. Its task was told to stop: a driver may wait
        for the server to agree, so it is told once more, and then its connection is closed over it."""
        await asyncio.wait({task}, timeout=_GRACE)
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=_GRACE)
        if call.conn is not None:
            closing = self._start(self._close(call))
            await asyncio.wait({closing}, timeout=_GRACE)
            if not closing.done():
                closing.cancel()
                _log("close", "TimeoutError")


@dataclass(frozen=True)
class _Read:
    """The rows of a statement that ran, out of the ``repr``."""

    columns: "list[str]" = field(repr=False)
    rows: "list[Any]" = field(repr=False)
    more: bool


class _Call:
    """What the task of one statement and whoever waits for it both know."""

    def __init__(self) -> None:
        self.conn: Any = None
        self.outcome: "_Read | _Failed | None" = None
        self.slot = self.abandoned = False

    def go_on(self) -> None:
        """Nothing more is sent for a call that was abandoned, even if its driver swallowed the order."""
        if self.abandoned:
            raise asyncio.CancelledError


class OpenDatabaseTools:
    """The two tools for ONE message and ONE company (``scope``, which is never empty)."""

    instructions = ""

    def __init__(self, tools: DatabaseTools, *, scope: str, local: bool) -> None:
        self._tools, self._scope, self._local = tools, _check_scope(scope), local is True

    @property
    def specs(self) -> "tuple[dict[str, Any], ...]":
        return self._tools._specs()

    async def call(self, tool: str, args: "Mapping[str, Any]") -> PackageAnswer:
        args = args if isinstance(args, Mapping) else {}
        try:
            if tool == DB_SCHEMA:
                return self._schema(args.get("table"))
            if tool == DB_QUERY:
                return await self._query(args.get("sql"))
            raise QueryRefused("unknown_tool")
        except QueryRefused as refused:
            return PackageAnswer(text=str(refused), is_error=True, status=400,
                                 detail={"code": refused.code})

    def _schema(self, table: Any) -> PackageAnswer:
        """From the host's own list: the database is not asked, so it shows nothing it was not told."""
        listed = [each for each in self._tools._tables if table in (None, "", each.name)]
        if not listed:
            raise QueryRefused("unknown_table")
        return PackageAnswer(text=_dumps({"tables": [{"name": each.name, "columns": dict(each.columns)}
                                                     for each in listed]}))

    async def _query(self, sql: Any) -> PackageAnswer:
        tools, limits = self._tools, self._tools._limits
        if tools._local_only and not self._local:
            raise QueryRefused("local_only")
        query = scoped_query(sql, scope=self._scope, tables=tools._tables, limits=limits)
        read = await tools._ask(query, self._scope)
        if isinstance(read, _Read):
            try:
                text = render_rows(read.columns, read.rows, more=read.more, max_bytes=limits.max_bytes,
                                   max_cell_chars=limits.max_cell_chars)
                return PackageAnswer(text=text, detail={"tables": list(query.tables)})
            except QueryRefused:
                raise
            except Exception as exc:  # noqa: BLE001 — a value that cannot be written; it is not quoted
                read = _failure(exc)
        _log(read.code, read.error)
        return PackageAnswer(text=f"{ANSWERS[read.code]} ({read.code}: {read.error})", is_error=True,
                             status=_STATUS.get(read.code, 400),
                             detail={"code": read.code, "error": read.error})


def _failure(exc: BaseException) -> _Failed:
    """The closed code and the CLASS of what was raised; never its words."""
    if isinstance(exc, _Failed):
        return _Failed(exc.code, exc.error)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return _Failed("timeout", type(exc).__name__)
    state = getattr(exc, "sqlstate", None)
    return _Failed(_SQLSTATES.get(state, "failed") if isinstance(state, str) else "failed",
                   type(exc).__name__)


def _log(code: str, error: str) -> None:
    logger.warning("event=agent_database_failed code=%s error=%s", code, error)


__all__ = ["ANSWERS", "Connect", "DB_QUERY", "DB_SCHEMA", "DatabaseTools", "FUNCTIONS",
           "OpenDatabaseTools", "QueryLimits", "QueryRefused", "ReadableTable", "ScopedQuery",
           "render_rows", "scoped_query"]
