"""How a set of tools enters a door: the seam between the host's MCP endpoint and its packages.

A door takes a LIST of packages. A package is one object: its name, and :meth:`ToolPackage.open`,
asked on EVERY message, which answers what this link may use now, or ``None``. Adding a set of
tools is one module and one line in the host's list; the door is not edited.

What the door keeps for itself, and a package cannot change: which companies are served, the check
that reads the person, the trail of every call, and the calls into the host's own routes
(:attr:`DoorCall.request` — each with a credential for this link's company, one method and one
route; a package is given no other way in).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DoorCall:
    """The link one message came through, as the door read it a moment ago."""

    link: Any
    #: The link's person, at the role the link ACTS as.
    identity: Any
    tenant_id: str
    #: The role the link acts as, in the host's own vocabulary.
    role: str
    #: Did the request come from this machine?
    local: bool
    #: ``request(method, template, params, *, query, headers, content) -> (status, text)``: one
    #: call on a route of the host. ``template`` is the route as mounted; the company is filled in
    #: from the link and never taken from ``params``.
    request: "Callable[..., Awaitable[tuple[int, str]]]"


@dataclass(frozen=True)
class PackageAnswer:
    """What a package's tool answered. ``text`` goes to the agent; the rest is for the trail, which
    holds names, ids and numbers and never a text of the company or of the agent. ``text`` is out of
    the ``repr``, so an answer that reaches a log line whole does not take it along."""

    text: str = field(repr=False)
    is_error: bool = False
    status: int = 200
    #: The action the trail's row is filed under; blank → an ordinary read.
    action: str = ""
    detail: "Optional[Mapping[str, Any]]" = None


@runtime_checkable
class OpenPackage(Protocol):
    """The tools of one package for ONE message."""

    @property
    def specs(self) -> "Sequence[Mapping[str, Any]]": ...    # MCP tool specs, in listing order

    @property
    def instructions(self) -> str: ...                       # a sentence for ``initialize``, or ""

    async def call(self, tool: str, args: "Mapping[str, Any]") -> PackageAnswer: ...


@runtime_checkable
class ToolPackage(Protocol):
    """One set of tools."""

    @property
    def name(self) -> str: ...                               # for the log: a name the host wrote

    async def open(self, call: DoorCall) -> "Optional[OpenPackage]": ...


async def open_packages(packages: "Sequence[ToolPackage]", call: DoorCall
                        ) -> "tuple[OpenPackage, ...]":
    """The packages that open for this link, in the order they were wired. One that fails to answer
    is closed for this message and does not take the door with it."""
    out = []
    for package in packages:
        try:
            opened = await package.open(call)
        except Exception as exc:  # noqa: BLE001 — its tools are not offered; the others are
            logger.warning("event=agent_package_failed package=%s step=open error=%s",
                           package.name, type(exc).__name__)
            continue
        if opened is not None:
            out.append(opened)
    return tuple(out)


__all__ = ["DoorCall", "OpenPackage", "PackageAnswer", "ToolPackage", "open_packages"]
