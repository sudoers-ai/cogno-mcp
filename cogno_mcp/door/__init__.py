"""The DOOR: what stands behind a host's own MCP endpoint, where an outside agent comes in.

``MCPDispatcher`` looks outwards — a server's tools, used by our agent. This package looks the
other way: somebody else's agent, let in by a person, using tools the host offers. It owns the
engineering of that side and none of its wiring:

* :mod:`cogno_mcp.door.packages` — how a set of tools enters the door for one message.

The endpoint, the credential of a link, the check of the person behind it, every word a person
types and every sentence a person reads are the host's. See ``docs/DOOR.md``.
"""

from cogno_mcp.door.packages import (
    DoorCall, OpenPackage, PackageAnswer, ToolPackage, open_packages)

__all__ = [
    "DoorCall",
    "OpenPackage",
    "PackageAnswer",
    "ToolPackage",
    "open_packages",
]
