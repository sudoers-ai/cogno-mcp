# Changelog

## Unreleased

- feat(door): `cogno_mcp.door` — the library now also owns what stands behind a host's own MCP
  endpoint, where an outside agent comes in. First piece, `door.packages`: `ToolPackage`,
  `OpenPackage`, `DoorCall`, `PackageAnswer` and `open_packages`, the seam by which a set of tools
  enters the door for one message. A package that fails to open is closed alone and logged by name
  and exception type (`agent_package_failed`, the library's first log event).
- feat(door): `door.requests` — the queue where what an outside agent asked to do waits for the person
  who let it in. `AgentRequestStore` (the contract), `InMemoryAgentRequestStore`, and the pure rules a
  database store shares with it. `AgentRequestRules` takes the numbers: how long a request waits, how
  much a plan holds, what a company may ask for in an hour and when a silent process counts as dead have
  no default, and leaving one out is an error at construction. `request_state` asks for that last one
  too, so what a reader is told and what `begin` does are one rule. The text cleaner, the host's own item
  codes and every word a person types or reads are the host's; the module holds no logger.
- feat(door): `door.db_tools` — `DatabaseTools`, a package with `db_schema` and `db_query`: one `SELECT`
  written by an outside agent, over the tables and columns the host lists (`ReadableTable`) and the rows
  of the link's company. The statement is read word by word and written again: every name goes under a
  prefix that only the listed tables answer to, each table is set apart to the company first, and words,
  functions and types are closed lists. A cast to text is cut to the bytes of the answer, sub-queries are
  fenced and a whole row is no value, so no text or expression doubles at each level. What a server copies
  before it looks at a clock (the left side of `IN` and `BETWEEN`, a sub-query, the columns of a `*`) is counted before the
  statement is sent, and one that would be too long with its copies written out is refused. `EXISTS` is nested
  twice at most, because a planner plans each one twice. Nothing that
  goes over one long value for each character of another is let through: `btrim` takes one argument, a
  pattern of `LIKE` is written in quotes, products and deviations are counted. No long value is made: a number
  has at most 40 digits and an exponent of at most 40, in quotes too, a text at most 2,000 characters, the format
  of `to_char` is written in quotes, and a row is compared and never cast, counted or sorted by. One that a table
  holds is counted each time a sign, a cast, a call or a column uses it. What the count lets through is 130 megabytes
  at most for one row, by an estimate. Parentheses in a `FROM` hold a
  join or a query, as in PostgreSQL, and are refused around one table; a query with no name after it is given one.
  `NULLS LAST`, `AT TIME ZONE` with a zone in quotes and `.5` are read; a window frame, `NATURAL JOIN`, a JOIN with no
  `ON` and the unit of an interval out of its quotes are refused with the sentence that says what to write. A statement has at most 16 joins and 1,000
  of `AND`, `OR` and `NOT`, and `NOT` does not follow `NOT`. It runs in a
  read-only transaction whose mode, timeout, `search_path` (which must be empty) and login are asked before
  it, and in which the two hashes that keep rows in memory without a bound (`enable_hashagg`, `enable_hashjoin`)
  are off. The agent is answered when the clock ends and a cancelled caller is let go at once, whatever the driver
  does; the connection is then closed over it. `QueryLimits`, the scope and the list have no default, and
  each limit has a ceiling; a name that looks like a secret's, in English, Portuguese or Spanish, cannot be
  listed. A failure reaches the agent and the log (`agent_database_failed`) as a closed code and the
  exception's class. `docs/DOOR.md` says what the host's code and the database login have to be before a
  second company uses it. Measured on a PostgreSQL 16 with a timeout of 3 seconds: 38 of 40 runs of the heaviest accepted
  statements stayed under 128 megabytes, and a hashed `IN (SELECT …)` and a list of ordered sums reached some 800, which
  grow with the timeout and are not bounded by the estimate for one row. Known gap: a cast to `timestamp with time zone`
  is accepted and then refused by PostgreSQL (`syntax`); `timestamptz` is read.

## 0.1.3 — 2026-11-11

- fix(transports): when the `mcp` SDK is installed but fails to import (e.g. an incompatible
  `pydantic`), the real `ImportError` is now surfaced with its original cause instead of being
  swallowed into a generic `MCPUnavailableError` ("SDK not installed"). Installation is
  detected with `importlib.util.find_spec`, which locates the package without executing it, so
  a present-but-broken SDK is told apart from an absent one. A genuinely missing SDK still
  raises `MCPUnavailableError` with the install hint.

## 0.1.2 — 2026-11-06 — release to PyPI of the changes merged since 0.1.1

- feat(dispatcher): o portão C atravessa a ponte — o `_meta` do bloco, medido antes de escolhido (#12)
- fix(dispatcher): um delete RECUSADO era carimbado como delete (#11)

## 0.1.1 — 2026-08-02

Dependency fix. **0.1.0 is broken for a fresh install** — upgrade.

- Cap the `mcp` SDK below 2.0 (both the `[mcp]` and `[dev]` extras). The SDK
  published 2.0.0 and moved `mcp.server.fastmcp`, so an unbounded `mcp>=1.0`
  resolved to a version the transports cannot import.

## 0.1.0 — 2026-07-25

First public release on PyPI.

Bridge an MCP (Model Context Protocol) server's tools to cogno-anima's tool contract — MCPDispatcher implements ToolDispatcher + ToolPolicyDispatcher so the EGO/cogno-soma see MCP tools as ordinary tools. SDK-free mapping; thin stdio/HTTP/SSE transports over the official mcp SDK.
