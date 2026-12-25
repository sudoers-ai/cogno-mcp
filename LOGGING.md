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
- **WARNING** — one event, below: something was left out of a turn that went on.
- **INFO / DEBUG** — none from cogno-mcp itself. The underlying `mcp` SDK does its
  own logging under the `mcp` logger namespace (configure it separately if you
  want it).

## What gets logged
Outcomes travel as return values / exceptions, not logs, with one exception:

| event | logger | level | fields | when |
| --- | --- | --- | --- | --- |
| `agent_package_failed` | `cogno_mcp.door.packages` | WARNING | `package`, `step`, `error` | a tool package failed to open for one message; the rest of the door is served. `package` is the name the host wired, `error` the exception's TYPE |

Tool arguments, results, and server URLs are **never** logged by cogno-mcp, and
neither is the message of an exception: it may quote any of them. What an outside
agent asked to do (`cogno_mcp.door.requests`) is somebody else's text: that module
holds no logger, and its records leave the text out of their `repr`. Token
usage is not applicable here (MCP tools execute on the server; metering is the
host's via `cogno-meter`).
