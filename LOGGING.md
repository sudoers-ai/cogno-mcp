# Logging in cogno-mcp

This library follows the Cogno house rule: **libraries emit, the host configures.**

- Any module that logs does `logger = logging.getLogger(__name__)` and emits lazy
  `key=value` messages. The library installs **no** handlers/formatters and never
  calls `basicConfig`.
- The host attaches its handler and sets the level per package, e.g.
  `logging.getLogger("cogno_mcp").setLevel(logging.INFO)`.

## Level policy
- **ERROR** — never emitted. A transport/protocol fault becomes a raised
  `MCPDispatchError` (the EGO propagates it); a tool-level error becomes a
  recoverable `ToolResult(ok=False)`; a missing SDK raises `MCPUnavailableError`.
  The host decides how to surface failures.
- **WARNING** — two events, below: something was left out, or did not answer, and the rest went on.
- **INFO / DEBUG** — none from cogno-mcp itself. The underlying `mcp` SDK does its
  own logging under the `mcp` logger namespace (configure it separately if you
  want it).

## What gets logged
Outcomes travel as return values / exceptions, not logs, with two exceptions:

| event | logger | level | fields | when |
| --- | --- | --- | --- | --- |
| `agent_package_failed` | `cogno_mcp.door.packages` | WARNING | `package`, `step`, `error` | a tool package failed to open for one message; the rest of the door is served. `package` is the name the host wired, `error` the exception's TYPE |
| `agent_database_failed` | `cogno_mcp.door.db_tools` | WARNING | `code`, `error` | a statement of an outside agent that was sent, or a connection for it, failed. `code` is one of the closed codes of `docs/DOOR.md`, or `close` (the connection did not close, or not in time; the answer is not lost); `error` the exception's TYPE, or `SessionCheck`. A statement refused before the database is not logged, and neither is a call its caller cancelled |

Tool arguments, results, and server URLs are **never** logged by cogno-mcp, and
neither is the message of an exception: it may quote any of them. What an outside
agent asked to do (`cogno_mcp.door.requests`) is somebody else's text: that module
holds no logger, and its records leave the text out of their `repr`. The same holds for
the statement it writes for `cogno_mcp.door.db_tools`, for the company it runs for and for
what the database says of it: no task of that module ends holding an exception or a row, so
the event loop's own logger (`asyncio`) has neither to write. Token
usage is not applicable here (MCP tools execute on the server; metering is the
host's via `cogno-meter`).
