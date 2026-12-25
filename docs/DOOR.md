# The door — an outside agent, let in by a person

`MCPDispatcher` looks outwards: a server's tools, used by **your** agent. The door is the other
direction: a person of a company gives **their own** agent (any MCP client) a link, and that agent
uses tools **your host** offers. `cogno_mcp.door` owns the engineering that side needs, and none of
its wiring.

| the library owns | the host owns |
| --- | --- |
| the seam by which a set of tools enters the door (`cogno_mcp.door.packages`) | the endpoint, the link and its secret, who may hold one, the trail |
| the life of what the agent asked to do: the rules, the store's contract, a store in memory (`cogno_mcp.door.requests`) | the database store, the words that approve, every sentence a person reads, running what was approved |
| a schema and one SELECT over your database, for one company (`cogno_mcp.door.db_tools`) | the connection and its login, which tables and columns are listed, every limit, who may use it |

## Packages — how a set of tools enters

A door takes a list of packages. Each is asked, on **every** message, what this link may use now:

```python
from cogno_mcp.door import DoorCall, PackageAnswer, open_packages

class Stock:
    name = "stock"                                   # for the log

    async def open(self, call: DoorCall):            # None → closed for this link, this message
        return OpenStock(call) if call.role == "MANAGER" else None

class OpenStock:
    instructions = ""                                # a sentence for `initialize`, or ""
    specs = [{"name": "count_stock", "description": "...", "inputSchema": {"type": "object"}}]

    def __init__(self, call): self._call = call

    async def call(self, tool, args):
        status, text = await self._call.request("GET", "/tenant/{tenant_id}/stock", {})
        return PackageAnswer(text=text, is_error=status >= 400, status=status)

opened = await open_packages([Stock()], call)        # in the order wired
```

- **Asked every time.** A role, a plan or a switch that changed counts at once, with nothing to
  invalidate.
- **One that fails is closed for this message**, and the rest of the door is served. The failure is
  the library's one log event (`LOGGING.md`): the package's name and the exception's type, never its
  message.
- **`DoorCall.request` is the only way into the host** a package is given. The host fills the company
  in from the link and never takes it from `params`; that is the host's to enforce, because the
  callable is the host's.
- **`PackageAnswer`** separates what the agent reads (`text`) from what the trail keeps (`status`,
  `action`, `detail`: names, ids and numbers). `text` is out of its `repr`.

## Requests — what the agent asked to do waits for the person

An outside agent never acts. It **proposes**: the door files a request — one action, or a plan of
several — and the person who generated the link reads it and approves or refuses it **by its number**.
The queue files, decides and closes; it offers no tool, reads no phrase, sends nothing and logs
nothing.

```python
from cogno_mcp.door import (AgentRequestItem, AgentRequestLimits, AgentRequestRules,
                            InMemoryAgentRequestStore)

store = InMemoryAgentRequestStore(AgentRequestRules(
    validity_hours=..., max_items=..., max_people=...,
    limits=AgentRequestLimits(requests_per_hour=..., sends_per_hour=...),
    stalled_minutes=..., visible=my_visible_text))

asked = await store.propose(tenant_id="acme", identity_id="u-1", link_id="link-7", persona_id="P",
                            role="MANAGER", reason="...", now=now, items=[AgentRequestItem(
                                tool="send_note", args={"to": "u-2", "text": "..."},
                                summary="...", person_id="u-2")])
asked.request.number                                     # what the person will answer with

took = await store.approve("acme", "u-1", 12, now=now)   # took.refusal: a closed code, or ""
if await store.begin("acme", 12, now=now) is not None:   # None → somebody else runs it: run NOTHING
    ...                                                  # each of took.request.approved_items
    await store.finish("acme", 12, ["done"], now=now)
```

| step | who calls it | from → to |
| --- | --- | --- |
| `propose` | the door | → `pending`, with the company's next `number` |
| `approve` / `refuse` | the host's chat, for the link's own person | `pending` → `approved` / `refused` |
| `begin` | whoever executes, right before the first action | `approved` → `executing` |
| `finish` | the same, with one closed code per approved item | `executing` → `done` / `failed` |
| `cancel_open` | the host, when the person cancels the link | `pending` → `cancelled` |
| `expire_due` | the host's periodic sweep; each request is returned once | `pending` → `expired` |
| `record_done` | a host that lets a change be written as it is asked for | → `done`, from birth |

### The limits, and who decides each

A number that is a decision of the product has **no default**: leaving it out is a `TypeError` when the
queue is built, never a queue without that limit.

| limit | parameter | default | when it is passed |
| --- | --- | --- | --- |
| how long a request waits | `validity_hours` | none | `expired`; it is never approved nor begun |
| actions in one plan | `max_items` | none | `too_many_items`, nothing is filed |
| messages to people in one plan | `max_people` | none | `too_many_people`, nothing is filed |
| requests one **company** files in an hour | `limits.requests_per_hour` | none | `hourly_limit`, nothing is filed |
| messages to people one **company** releases in an hour | `limits.sends_per_hour` | none | `hourly_limit`; the request stays `pending` |
| a process that died | `stalled_minutes` | none | reads `not_executed` or `unknown`; it is never begun again |
| the agent's own sentence | `max_reason_chars` | 200 | cut there |
| age of a row | `prune_older_than(days)` | none | deleted; dry unless `dry_run=False` |

The hourly two are counted over the company's rows and not the link's, so a new link does not start the
hour again. Both may be overridden per call (`limits=`), and `AgentRequestLimits.from_mapping` reads
them from a stored configuration: a value nobody can read is the `default` you give.

### What a host has to know

- **One winner per step.** `approve` and `begin` each succeed once, whatever arrives together. They are
  two steps because they answer two questions after a crash: an approval nobody began is
  `not_executed` (nothing went out); an execution nobody finished is `unknown` (something may have), so
  it is never run again. A reader asks `request_state(request, now, stalled_minutes=…)` with the number
  the queue was built with: what a person is told and what `begin` does are then the same rule.
- **Whose.** Only the identity that generated the link reads or decides a request. To anybody else the
  number is `unknown`, the answer a number that does not exist gets. `role` is what it was when the agent
  asked: read the live role, and everything else that may have changed, before acting.
- **Check the tool's name before filing.** The queue does not: it stores the name you give, and a tool's
  name is the one part of an item that is in its `repr`.
- **`person_id` is what counts.** The ceilings on messages count by it and forgetting a person finds the
  row by it, so an item that writes to somebody without it is neither counted nor found. Whoever an
  action is only ABOUT goes in `people`.
- **The words are yours.** The queue holds no sentence. It takes a number and answers one of
  `PROPOSE_REFUSALS`, `DECISION_REFUSALS` or an item code; your own reasons go in `extra_codes`, and
  whatever is not a known code is kept as `error`, so a sentence never enters by that door.
- **What the person sees is what runs.** `visible` is your function that drops the characters no screen
  shows. The queue applies it to the agent's sentence; clean the arguments with the same function before
  you show and file them.
- **The text stays in the row.** What the agent wrote is third-party text: it is out of the records'
  `repr`, and the module holds no logger. Log the number, the `link_id` and the codes.

### A store over a database

Implement `AgentRequestStore` with the pure functions the in-memory store uses (`check_plan`,
`check_done`, `clean_reason`, `decision_refusal`, `pick_items`, `over_send_ceiling`, `settle`,
`request_state`), so the two cannot differ on a rule. Each move is one conditional `UPDATE … WHERE
status = …`, whose row lock picks the winner; `propose` and `approve` also **count** the company's rows
before writing, so they need a lock per company. `tests/unit/door_requests_contract_test.py` is the
contract, written to run over any store: subclass it, supply a `store` built with its `RULES`.

## Database tools — one SELECT, over one company

`DatabaseTools` is a package with two tools: `db_schema`, which answers from the list you wrote, and
`db_query`, which runs one `SELECT` the outside agent wrote. PostgreSQL 12 or later, through a
connection you open; the library imports no driver.

```python
from cogno_mcp.door import DatabaseTools, QueryLimits, ReadableTable

async def connect(company: str):                         # one connection per statement; it is CLOSED after
    return await psycopg.AsyncConnection.connect(MY_READER_ADDRESS)

tools = DatabaseTools(
    connect=connect,
    tables=[ReadableTable("orders", {"id": "integer", "total": "numeric", "placed": "date"},
                          scope_column="company_id")],
    limits=QueryLimits(timeout_ms=..., max_rows=..., max_bytes=..., max_cell_chars=...,
                       max_statement_chars=..., max_concurrent=..., max_nesting=..., max_terms=...),
    enabled=lambda call: call.role == "MANAGER")         # asked on every message; only True opens it
```

What the agent wrote is never sent. It is read word by word and written again, and that text is what
the database receives:

| | how it holds |
| --- | --- |
| **only what is listed** | every name the agent writes is sent quoted and under a prefix of the library's. The listed tables are declared under that prefix at the head of the statement; a schema, a catalog or any other table has no way to be written. A word PostgreSQL would also take for a name (`filter`, `between`, `left`, …) is sent as that word only where its own construction puts it, and as a name under the prefix anywhere else. `*` is the listed columns. |
| **only one company** | each table is declared `WHERE scope_column = <the link's company>`, as a parameter, and `MATERIALIZED`: that company's rows are set apart before any condition of the agent's is evaluated. No scope, or an empty one, is an error; a statement that reads no listed table is refused. |
| **only reading** | the first word is `SELECT` or `WITH`, and the words, functions, types and signs accepted are closed lists: no second statement, comment, quoted name, `COPY`, `SET`, `LISTEN`, `EXPLAIN`, locking or transaction word, and no function that is not in the tool's description. Behind that, the transaction is `READ ONLY`. |
| **bounded** | a clock over the whole call and the same number as the database's `statement_timeout`; rows and bytes cut in the database; how long, how nested and how large a statement is; how many run at once. |
| **no text or expression doubles** | a cast to `text` is sent as `varchar(max_bytes)`; a row of values is refused as a value, given to a call, sorted by or cast to `text` (it can be compared), and so is a table's whole row; every sub-query is fenced (`MATERIALIZED`, or `OFFSET 0`), so its expressions are not written into each place that uses them. A product of numbers still adds up their digits, as far as PostgreSQL lets a `numeric` grow. **Columns do double**: a query that reads another one twice (`select a.*, b.*`, or `select *` over the two) gives twice as many, up to the 1,664 PostgreSQL allows, so a `*` is counted as the columns it stands for (below). |
| **no long value is made** | a value is copied whole each time it is used, and `'1e130000'::numeric` is a hundred and thirty thousand digits written in ten characters. A number has at most 40 digits and an exponent of at most 40, out of quotes or in them: PostgreSQL reads a text as a number wherever a number is due, so the text is looked at and not the cast (`number`). A text that is only compared may have more digits, as a bar code has. In a statement that casts to `numeric`, no other text may hold a long exponent, and no format of `to_char` may write one. A text has at most 2,000 characters (`text`). No function repeats, pads or joins texts, and the format of `to_char` is a text in quotes (`pattern`). |
| **what the server copies is counted before it is sent** | PostgreSQL writes the left side of `IN` once for each item of the list and that of `BETWEEN` twice, and a planner copies each sub-query whole and plans an `EXISTS` in two ways; most of that is done without looking at a clock. The door counts the length of the statement with those copies written out, ten more for each column a query gives or reads, once for each table that carries it and four times for each window (a `*` is the columns it stands for), 5,000 for a text that holds a long exponent, and all of it again for each `FULL JOIN`, whose merged column is one of each table. More than 100,000 characters is refused (`too_many`). What holds such a copy does not stand on the left of `IN` (`nested`); a `BETWEEN` may stand on one, as in `sum(case when a in (1, 2) then 1 end) between 1 and 9`. At most two `EXISTS` are open one inside another (`nested`); side by side they are as many as the terms allow. |
| **joins are bounded** | a statement has at most 16 joins, those of its sub-queries included (`joins`), and what follows the `ON` of each is counted once more for each outer join beside it: PostgreSQL 16 and later may change their order, and keep a copy of it for each. |
| **parentheses in a `FROM`** | hold a join or a query and nothing else, as in PostgreSQL: `(a join b on …)`, `((select …) union (select …))`, each with an alias after it or none, and again in parentheses. Each JOIN has its `ON` or its `USING`, a `CROSS JOIN` has none, and `NATURAL JOIN` is not read (`join`). Around one table (`(a)`, `(a x)`), a list (`(a, b)`) or a join that has its alias inside (`((a join b on …) x)`) they are refused before the database is reached (`parentheses`), and so are those of a `WITH` or a `UNION` around anything that is no query. `LATERAL` is not read (`word`). A query that the agent gave no name is given one of the library's (`door_query_1`), because PostgreSQL reads none without it before its version 16. |
| **what is written another way is said, and not sent** | what an agent writes in the SQL of other databases, or of a longer one, is refused with the sentence that says what to write: a window frame (`ROWS`, `RANGE`, `GROUPS`: `frame`), the unit of an interval out of its quotes (`interval '1' day`: `interval`), a zone that is no text in quotes (`zone`). `NULLS FIRST`, `NULLS LAST`, `AT TIME ZONE 'UTC'` and a number that begins with its point (`.5`, sent as `0.5`) are read. |
| **conditions are bounded** | a planner turns a `NOT` round, and writes again each condition under it. So `NOT` does not follow `NOT`, a statement has at most 1,000 of `AND`, `OR` and `NOT`, those of its sub-queries included (`conditions`), and what is in the parentheses of a `NOT` is counted once more for each. |
| **no one call that the clock cannot stop** | a server looks at a clock between two calls and not inside one, so none may go over a long value once for each character of another. `btrim` takes the text alone (`trim`), and the pattern of `LIKE` and `ILIKE` is a text in quotes, alone or inside `lower(…)` or `upper(…)` (`pattern`). Products and quotients, which cost the digits of one number times the digits of the other, are a hundred in a statement at most, copies included, and `stddev` and `variance` twenty (`too_many`). |
| **a long number that is there is not used many times** | the agent writes none, but a table may hold one, eight characters in the middle of a hash read as one (`1e99999`) when they are cast to `numeric`, and a few products one over another make one. The longest that PostgreSQL has is 74 kilobytes, 147 as a text, and whatever a row makes is held until the row ends. So each sign, cast and call adds to the same count, once for each copy: `+`, `-`, `::`, `cast`, `coalesce` and the like 100, a cast to `numeric` 300, one to `text` 400, a call and `ILIKE` 300, a product 1,000, a deviation 5,000. In a statement that casts to `numeric`, has four products, rounds to more than 40 digits or writes a text of more than 100 bytes that is not only compared, each column a query gives, reads from another query or sorts by adds 150 for each step that holds it (a table is one, a window four), and each column of the answer 1,300: some sixty columns are what such a statement can ask for, or fewer when it joins. So `select a.*, b.*` over two wide tables with one cast to `numeric` is refused, and the sentence says to select fewer columns, by their names. |
| **answered on the clock** | when the clock ends the agent is told `timeout`, and when the call is cancelled the caller is let go, without waiting for the driver or the server. The place of the statement goes to the next one at once. The driver is told to stop; if it does not obey, it is told again a second later, and a second after that its connection is closed over it. |
| **no words of the database** | the agent gets a closed code with a fixed sentence, and the class of the exception; the log gets the code and the class. No task of the library's ends holding an exception, so a loop has none to write down. |

Before the agent's statement, the session is **asked** what it is, and one that is not all of this runs
nothing (`session`): in the transaction the library prepared, read-only, with the timeout of the limits, with
an **empty** `search_path`, and of a login that is no superuser. A connection that commits by itself ignores
the preparation without an error; it is found by a mark that only a transaction holds, so a login whose own
settings already look right does not pass for one.

### Before a second company uses the door

With one company, a mistake shows that company its own rows. With two, it shows one the rows of the other, and
one can use up what both wait for. The library keeps its side of each point below; it cannot do any of them for
you, and it notices only a superuser, a `search_path` that is not empty and a connection that commits by itself.

What a statement can cost is bounded by the library **for one statement**. Everything else is yours, and each of
these is a condition for the door to be open, not advice:

1. The door **does not limit by caller**: you MUST bound how many statements of one link and of one company run at
   once, and how many each sends in a minute.
2. A statement that was abandoned **goes on in the server** until the server looks at its clock, while its place in
   the door is given to the next one: you MUST count it as running until its connection has ended.
3. The login of the door MUST have only `SELECT`, and only on the listed tables.
4. The login MUST have a `CONNECTION LIMIT`, a small `work_mem`, a `hash_mem_multiplier` of 1 where there is one, a
   `temp_file_limit` and `jit = off`.
5. Each process of the server MUST have a bound on its memory, set by the operating system.

What the count lets through holds **130 megabytes at most for one row**. This is an **estimate**, by the longest number
PostgreSQL has and by how many copies of a value its executor keeps, and not a measure of your server: over random
statements the heaviest one that was let through came to some 110. It is for tables whose values have some two kilobytes at
most, and it is for ONE ROW. An aggregate or a hash holds something of many rows at once, and two statements that were
let through took some 800 megabytes when they were measured (below): what a server keeps of all the rows is bounded by
the timeout, by the settings of the login and by the operating system, and not by this number.
Multiply it by the `CONNECTION LIMIT`, and not by `max_concurrent`, to know what the door may take from the server.

**Your code, in front of the package**

- **The company comes from the link and from nowhere else.** `DoorCall.tenant_id` is what the link's own record
  says, and never an argument, a header or a word of the agent's.
- **The role, the switch and the link are read again on every message.** `enabled` is asked each time: answer it
  from the store, and not from what was true when the agent connected.
- **A new connection for each statement, with `autocommit` off, that ends when it is closed.** `close()` is called
  after every statement, and on one that was abandoned with its statement still running: a pool must **discard**
  that one and not lend it again, and roll back and reset what was set on the others.
- **A quota for each link and each company** (1 and 2 above). The places of `max_concurrent` are common to all, so a
  company that keeps them busy makes the others wait, each on its own clock. Count statements at once, statements in a
  minute and seconds, by link and by company, before the package is asked.
- **A driver that logs nothing.** The library writes a code and a class; what a driver logs under its own name
  quotes the statement and the values it met, and you configure it.

**The login of the database**

- **`SELECT` on the listed tables, and nothing else.** The read-only transaction is a second lock, not a reason to
  give the login more. It is a member of no role, because it would have whatever that role is given later, and it
  has neither `SUPERUSER` nor `BYPASSRLS`. It owns none of the tables: a policy does not hold for an owner.
- **Row-level security as the second lock**: on each listed table, a policy for this login over the company that
  `connect(company)` sets on the connection. The door already reads one company; the policy is for the day one of
  the two is wrong. Turning it on changes what every other login of the table sees, so theirs comes first.
- **An empty `search_path`** (`ALTER ROLE … SET search_path = ''`). The library sets it in every transaction too,
  and refuses a session where it did not hold.
- **A `CONNECTION LIMIT` a little above `max_concurrent`.** A server looks at `statement_timeout` between steps and
  not inside one function call, so an abandoned statement may hold its connection for a while after its place was
  given away.
- **What the rows of a statement take is bounded by the login's settings, and not by the door.** The door counts what
  one ROW can make a server hold. For all of them together it does one thing: it turns off, in the transaction of
  each statement, the two hashes that keep rows in memory without a bound (`SET LOCAL enable_hashagg = off`,
  `SET LOCAL enable_hashjoin = off`): that of an `EXCEPT` or an `INTERSECT`, and that of a join whose rows have all one
  value. What a statement groups, joins and subtracts is then sorted, or gone over in a loop, and a sort goes to disk.
  The rest is yours:

  | setting | what it bounds | what it does not |
  | --- | --- | --- |
  | `work_mem` | what **each** sort and each query kept for later holds in memory before it goes to disk. A statement may have hundreds (`count(distinct …)` sorts by itself), so keep it small | how many there are; the size of one value or one row |
  | `hash_mem_multiplier` (PostgreSQL 13 and later; 2 by default from 15) | how much a hash is **expected** to take, in times `work_mem`, for the planner to choose it. Keep it at 1 | what a hash takes once it was chosen, when the planner was wrong |
  | `temp_file_limit` | what a statement's sorts write to disk; past it, it fails (`failed`) | memory |
  | `statement_timeout` | how long all of it goes on. The door sets it to `timeout_ms` in each transaction, over the one of the login; the login's is for whatever else it is used for | what is held meanwhile |
  | the memory of each server process, or of the container, from the operating system | everything, and the two that nothing else does: the hash of an `IN (SELECT …)`, and the size of a value | |

- **The hash of an `IN (SELECT …)` is not bounded by the door.** PostgreSQL has no setting that turns it off. In
  `(a in (select …)) is null` and in `not in (select …)` the rows of the query are kept in a hash, chosen by how many a
  planner expects, and it grows in memory with those that come, without going to disk, until the statement ends or its
  clock does. So a short `timeout_ms` and the bound of the operating system are what hold it.
- **What was measured, and what it says of the timeout.** Twenty statements that the door accepts, one that does nothing
  and the heaviest of each kind that were found, were run through it on a PostgreSQL 16 with a `timeout_ms` of 3,000,
  each over a company with 3,000 rows, some of them with values of 2 kilobytes, and over a company with one. The number is
  the peak of resident memory of the server's process that ran the statement, and the one that does nothing takes 18
  megabytes. **38 of the 40 runs stayed under 128 megabytes, and two did not**, both over the 3,000 rows:

  | what was accepted | peak | how it ended |
  | --- | --- | --- |
  | an `IN (SELECT …)` kept in a hash, over values the query builds: `(id in (select a.id * 10000 + b.id from …)) is null` | about 830 MB | answered, at the end of its 3 seconds |
  | many sums over values the query builds, each in an order of its own: `sum(x order by x + 1), sum(x order by x + 2), …` | about 800 MB | cut by the timeout |

  Those two grow with **time**, by some 270 megabytes for each second on that machine, so what bounds them is the
  timeout and not the estimate for one row. At that rate a timeout of 10 seconds lets them take about three times as
  much; only 3 seconds were measured. Eleven of the other runs were ended by the clock or by a full disk, so their peak is
  what they had taken by then. So:
  - keep `timeout_ms` short, a few seconds: its ceiling of 600,000 is what the library accepts and not what it advises;
  - cap the memory of each process of the database, or of its container;
  - set `work_mem`, `hash_mem_multiplier` and `temp_file_limit` on the login of the door;
  - limit how many calls of one link and of one company run at once, for each may take that peak.
- **`jit = off`.** To compile a long expression may take longer than to run it, and the clock waits meanwhile.
- **A ceiling on the memory of each of the server's processes, from the operating system.** The settings above bound
  sorts and files; none of them bounds the size of a value or of a row. Leave room above the 130 megabytes and above
  the longest value you list.

### What you decide

- **There is no default** for a limit, a table, a scope column, the connection or `enabled`: leaving one
  out is an error when the tools are built. Each limit also has a ceiling of its own (the table below), and
  a number above it is a `ValueError`.
- **A column that keeps a secret is not listed.** A table or a column whose name looks like a password, a
  token, a key, a session, a hash or the like is a `ValueError`; the words are English, Portuguese and
  Spanish, and are found inside a longer one (`dbpass`, `privatekey`). `not_secret={"token_count"}` lets one
  name through: write it only after reading what the column holds. The rule reads **names** and knows only
  the words it was given: a JSON column or a log is readable whole, whatever is in it, so list a view that
  takes out what may be read.
- **A table with no company column cannot be listed**; give it a view that has one. A name that is a word
  of the statement (`order`, `group`, `left`) or is not plain lower case also needs a view.
- **`db_query` answers callers on this machine.** `local_only=False` answers every holder of the link.
- **`connect` receives the company**, so a policy per row can be set on the connection too.
- **Keep the statement in your trail, not in your log.** It is the agent's text; `PackageAnswer.detail`
  holds the tables that were read, or the code. `extra_args` adds an argument of your own to both tools.

### The limits

| limit | at most | what it bounds |
| --- | --- | --- |
| `timeout_ms` | 600,000 | the whole call: the wait for a place, the connection, the statement |
| `max_rows` | 100,000 | rows of the answer |
| `max_bytes` | 10,485,760 | the answer in UTF-8, and the characters of a value cast to `text` |
| `max_cell_chars` | 1,000,000 | one value in the answer; a longer one is cut and says so |
| `max_statement_chars` | 100,000 | what the agent wrote |
| `max_concurrent` | 100 | statements at once; one that was abandoned no longer counts |
| `max_nesting` | 100 | parentheses open at once: sub-queries, calls and casts alike |
| `max_terms` | 10,000 | names, values, calls, `SELECT`s and `*` in one statement, all together |

The limits multiply. One row can have 1,664 columns, whatever `max_terms` says, because a few `*` one inside
another double them; and each can be as wide as the widest value of a listed table. What the statement itself
makes is counted (above); how long the values of your tables are is not, for the library does not know it. So
list no very long column that is not needed, keep `max_bytes` small, and keep the last two limits near what a
person would write: a dozen levels and a few hundred terms.

Some bounds are the library's and not a limit of yours: 40 digits and an exponent of 40 in a number, 2,000
characters in a text, 16 joins and 1,000 of `AND`, `OR` and `NOT` in a statement, two `EXISTS` one inside another.

**A known gap**: a cast to `timestamp with time zone`, written in those words (`placed::timestamp with time zone`), is
accepted by the door and refused by PostgreSQL. The agent gets the code of a failure of the database (`syntax`) with the
class of its error, and not a refusal that says what to write. `timestamptz` is the same type and is read.

### The codes

Refused before the database is reached: `statement`, `too_long`, `characters`, `word`, `function`, `type`,
`parentheses`, `nested`, `too_many`, `row`, `number`, `text`, `pattern`, `trim`, `joins`, `conditions`, `join`, `frame`, `interval`, `zone`,
`no_table`, `unknown_table`, `unknown_tool`, `local_only`. After:
`timeout`, `unavailable`, `session`, `syntax`, `unknown_name`, `ambiguous_name`, `grouping`, `types`,
`division_by_zero`, `not_allowed`, `too_large`, `failed`. `ANSWERS` holds the sentence of each.
