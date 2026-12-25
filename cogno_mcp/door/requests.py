"""The QUEUE of what a person's own agent asked to do and the person has not decided yet.

An outside agent on the host's door never acts. It PROPOSES: the door files a request here — one
action, or a plan of several — and the person who generated the link reads it, and approves or
refuses it by its number. This module is that request's life: numbered per company, valid for a
time, claimed once.

It is rules, a store contract and a store in memory. It offers no tool, sends nothing, reads no
phrase and holds no sentence a person reads: the words that approve and the texts that answer are
the host's, which passes a number in and gets a closed code back. It emits **no log line**: the
content of a request — the text of a message, a name, a phone — is somebody else's text, and
whoever logs a request logs its number, its ``link_id`` and its closed codes. Those fields are out
of the records' ``repr`` for the same reason.

The life::

    pending ──approve──▶ approved ──begin──▶ executing ──finish──▶ done | failed
       ├──refuse──▶ refused
       ├──cancel_open──▶ cancelled      (the person cancelled the link)
       └──(validity)──▶ expired

**Two atomic steps, and each has one winner.** :meth:`AgentRequestStore.approve` moves ``pending``
→ ``approved`` once, so two simultaneous approvals give one; ``begin`` moves ``approved`` →
``executing`` once, so an approval is executed by one caller. They are two steps because they
answer two questions after a crash (:func:`request_state`): an approval nobody began reads
``not_executed`` — nothing went out — while an execution nobody finished reads ``unknown``:
something may have gone out, so it is never run again.

**Who decides.** Only the identity the request belongs to: any other caller reads ``unknown``,
the same answer as a number that does not exist. The person's ROLE is stored as it was when the
agent asked, for the record; the caller re-reads the live one before acting.

**What was done at once is recorded here too** (:meth:`AgentRequestStore.record_done`): where the
host lets an agent's change be written as it is asked for, the row holds what was done. Such a row
is born ``done``: it never waited, nobody decided it, and it counts against no ceiling.

**A change that is no message to a person** still may be ABOUT people: whoever it is about goes in
``people`` of :meth:`AgentRequestStore.propose`, so that forgetting one of them finds the row.

**What is stored is what runs.** The arguments are copied through JSON when the request is filed,
so nothing the proposer still holds can change what the person approved.

**The numbers are the host's** (:class:`AgentRequestRules`): how long a request waits, how much a
plan may hold, how much a company may ask for in an hour and how long a process may be silent before
it counts as dead have no default here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Collection, Mapping, Optional, Protocol, Sequence, runtime_checkable

# ───────────────────────────── the rules' numbers ─────────────────────────────

#: The agent's own sentence is cut here.
MAX_REASON_CHARS = 200

_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class AgentRequestLimits:
    """The two hourly ceilings. They are counted over the COMPANY's rows, so a new link does not
    start the hour again."""

    requests_per_hour: int      #: requests one company's agents may file, whatever their state now
    sends_per_hour: int         #: messages to people one company's approvals may release

    @classmethod
    def from_mapping(cls, cfg: "Optional[Mapping[str, Any]]", *,
                     default: "AgentRequestLimits") -> "AgentRequestLimits":
        """The ceilings a stored configuration holds, field by field; a missing, malformed or
        negative value is ``default``'s."""
        def _int(key: str, fallback: int) -> int:
            value = (cfg or {}).get(key, fallback)
            try:
                number = fallback if isinstance(value, bool) else int(value)
            except (TypeError, ValueError, OverflowError):
                return fallback
            return number if number >= 0 else fallback

        return cls(requests_per_hour=_int("requests_per_hour", default.requests_per_hour),
                   sends_per_hour=_int("sends_per_hour", default.sends_per_hour))


@dataclass(frozen=True)
class AgentRequestRules:
    """What one queue enforces. The numbers with no default are decisions of the product that runs
    the queue: it has to write each one down, and leaving one out is an error at construction and
    never a queue without that limit.

    ``visible`` returns a text without the characters no screen shows (zero widths, marks that turn
    the reading order). A person approves what they SEE, so it has no default either: a host that
    has nothing to remove passes ``str`` and says so.
    """

    validity_hours: int             #: a request nobody decided dies after this many hours
    max_items: int                  #: the most actions one plan may hold
    max_people: int                 #: the most messages to people one plan may hold
    limits: AgentRequestLimits      #: the hourly ceilings of a call that brings none of its own
    visible: "Callable[[str], str]"
    #: An approval not begun, or an execution not finished, after this many minutes is a process that
    #: died: the first reads ``not_executed`` and is never begun, the second reads ``unknown``.
    stalled_minutes: int
    #: The host's own item codes, besides :data:`ITEM_RESULTS`.
    extra_codes: "frozenset[str]" = frozenset()
    max_reason_chars: int = MAX_REASON_CHARS

    def __post_init__(self) -> None:
        # The hourly ceiling leaves out a row whose deadline is the instant it was filed (a
        # `record_done` row), so a request with no validity would be counted by nothing.
        if self.validity_hours <= 0:
            raise ValueError("validity_hours must be positive")
        if min(self.max_items, self.max_people, self.stalled_minutes, self.max_reason_chars) < 0:
            raise ValueError("a rule of the queue cannot be negative")


# ───────────────────────────── the states and the closed codes ─────────────────────────────

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_EXECUTING = "executing"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_REFUSED = "refused"
STATUS_EXPIRED = "expired"
STATUS_CANCELLED = "cancelled"

#: What a row may hold.
STATUSES = frozenset({STATUS_PENDING, STATUS_APPROVED, STATUS_EXECUTING, STATUS_DONE,
                      STATUS_FAILED, STATUS_REFUSED, STATUS_EXPIRED, STATUS_CANCELLED})

#: The only moves there are; a state that is not a key is final.
TRANSITIONS: "Mapping[str, frozenset[str]]" = {
    STATUS_PENDING: frozenset({STATUS_APPROVED, STATUS_REFUSED, STATUS_EXPIRED,
                               STATUS_CANCELLED}),
    STATUS_APPROVED: frozenset({STATUS_EXECUTING}),
    STATUS_EXECUTING: frozenset({STATUS_DONE, STATUS_FAILED}),
}

#: Two more words a READER may be told (:func:`request_state`), never stored.
READ_NOT_EXECUTED = "not_executed"
READ_UNKNOWN = "unknown"

#: Why a request was not filed.
PROPOSE_REFUSALS = frozenset({"empty_plan", "too_many_items", "too_many_people", "bad_item",
                              "hourly_limit"})

#: Why an approval or a refusal did nothing. ``unknown`` covers a number that does not exist AND
#: one that belongs to somebody else. ``hourly_limit`` and ``bad_items`` leave the request
#: pending: the person may answer again.
DECISION_REFUSALS = frozenset({"unknown", "expired", "refused", "cancelled", "already",
                               "hourly_limit", "bad_items"})

#: What became of one item. A host adds its own reasons (:attr:`AgentRequestRules.extra_codes`).
RESULT_DONE = "done"
RESULT_NOT_RUN = "not_run"
RESULT_ERROR = "error"
ITEM_RESULTS = frozenset({RESULT_DONE, RESULT_NOT_RUN, RESULT_ERROR})


# ───────────────────────────── the records ─────────────────────────────

@dataclass(frozen=True)
class AgentRequestItem:
    """One action of a request: the tool and the exact arguments the person approves.

    ``summary`` is the effect in the words the person read. ``person_id`` is the directory id of
    the person a message goes to, and ``""`` for any other action: it is what the ceilings on
    messages count, and how forgetting that person finds the row.
    """

    tool: str
    args: "Mapping[str, Any]" = field(default_factory=dict, repr=False)
    summary: str = field(default="", repr=False)
    person_id: str = field(default="", repr=False)

    def to_json(self) -> "dict[str, Any]":
        return {"tool": self.tool, "args": dict(self.args), "summary": self.summary,
                "person_id": self.person_id}

    @classmethod
    def from_json(cls, raw: "Mapping[str, Any]") -> "AgentRequestItem":
        return cls(tool=str(raw["tool"]), args=dict(raw.get("args") or {}),
                   summary=str(raw.get("summary") or ""),
                   person_id=str(raw.get("person_id") or ""))


@dataclass(frozen=True)
class AgentRequest:
    """One request's row. Frozen: a store moves it by building another."""

    tenant_id: str
    number: int
    identity_id: str                #: who generated the link; the only one who may decide
    link_id: str                    #: the link's public name, never its secret
    persona_id: str
    role: str                       #: the role of ``identity_id`` when the agent asked
    created_at: datetime
    expires_at: datetime
    status: str = STATUS_PENDING
    reason: str = field(default="", repr=False)     #: the agent's own sentence
    items: "tuple[AgentRequestItem, ...]" = ()
    selected: "tuple[int, ...]" = ()    #: the approved items (1-based); empty before approval
    results: "tuple[str, ...]" = ()     #: one closed code per selected item (:func:`settle`)
    decided_at: "Optional[datetime]" = None
    started_at: "Optional[datetime]" = None
    finished_at: "Optional[datetime]" = None
    #: Who the row is about besides the people its items write to. A store that keeps them in a
    #: column need not read them back.
    people: "tuple[str, ...]" = field(default=(), repr=False)

    @property
    def approved_items(self) -> "tuple[tuple[int, AgentRequestItem], ...]":
        """``(position, item)`` of what the person approved, in the plan's order."""
        return tuple((n, self.items[n - 1]) for n in self.selected if n <= len(self.items))

    @property
    def left_out(self) -> "tuple[int, ...]":
        """The positions an approval in part did not take; empty while nothing was approved."""
        return tuple(n for n in range(1, len(self.items) + 1)
                     if self.selected and n not in self.selected)


@dataclass(frozen=True)
class ProposeOutcome:
    """The filed request, or one of :data:`PROPOSE_REFUSALS`."""

    request: "Optional[AgentRequest]" = None
    refusal: str = ""

    @property
    def ok(self) -> bool:
        return self.request is not None


@dataclass(frozen=True)
class DecisionOutcome:
    """The request as the decision left it, or one of :data:`DECISION_REFUSALS`."""

    request: "Optional[AgentRequest]" = None
    refusal: str = ""

    @property
    def ok(self) -> bool:
        return self.request is not None


# ───────────────────────────── the rules, pure ─────────────────────────────

def people_in(items: "Sequence[AgentRequestItem]") -> int:
    """How many of ``items`` are messages to a person."""
    return sum(1 for item in items if item.person_id)


def check_plan(items: "Sequence[AgentRequestItem]", *, max_items: int, max_people: int
               ) -> "tuple[tuple[AgentRequestItem, ...], str]":
    """``(the items as they will be stored, "")`` or ``((), refusal)``.

    The copy through JSON is what makes every store hold the same thing, and it refuses here what
    a database would refuse later: a value JSON has no form for, a NUL, a lone surrogate.
    """
    if not items:
        return (), "empty_plan"
    if len(items) > max_items:
        return (), "too_many_items"
    if people_in(items) > max_people:
        return (), "too_many_people"
    stored = []
    for item in items:
        if not item.tool:
            return (), "bad_item"
        try:
            text = json.dumps(item.to_json(), ensure_ascii=False, allow_nan=False)
            text.encode("utf-8")
        except (TypeError, ValueError):
            return (), "bad_item"
        if "\\u0000" in text:
            return (), "bad_item"
        stored.append(AgentRequestItem.from_json(json.loads(text)))
    return tuple(stored), ""


def check_done(items: "Sequence[AgentRequestItem]", *, max_items: int
               ) -> "tuple[AgentRequestItem, ...]":
    """The items of a :meth:`AgentRequestStore.record_done` as stored, or ``()``: the rules of
    :func:`check_plan`, and none of them a message to a person."""
    if people_in(items):
        return ()
    return check_plan(items, max_items=max_items, max_people=0)[0]


def clean_reason(reason: "Optional[str]", *, visible: "Callable[[str], str]",
                 max_chars: int = MAX_REASON_CHARS) -> str:
    """The agent's sentence on one line, with nothing invisible in it (``visible``, see
    :class:`AgentRequestRules`), cut to ``max_chars``."""
    text = str(reason or "").replace("\x00", " ").encode("utf-8", "replace").decode("utf-8")
    text = visible(text)
    return " ".join(text.split())[:max_chars]


def decision_refusal(request: "Optional[AgentRequest]", identity_id: str, now: datetime) -> str:
    """Why ``identity_id`` may not decide ``request`` now — ``""`` when they may."""
    if request is None or request.identity_id != identity_id:
        return "unknown"
    if request.status == STATUS_PENDING:
        return "expired" if now >= request.expires_at else ""
    if request.status in (STATUS_EXPIRED, STATUS_REFUSED, STATUS_CANCELLED):
        return request.status
    return "already"


def pick_items(request: AgentRequest,
               only: "Optional[Sequence[int]]") -> "Optional[tuple[int, ...]]":
    """The approved positions, in the plan's order: all of them when ``only`` is ``None``.
    ``None`` when a position is not in the plan, or when none was named."""
    every = range(1, len(request.items) + 1)
    if only is None:
        return tuple(every)
    wanted = set(only)
    if not wanted or not wanted <= set(every):
        return None
    return tuple(sorted(wanted))


def over_send_ceiling(approved: AgentRequest, released: int, limits: AgentRequestLimits) -> bool:
    """Would ``approved`` take the company past its hourly messages to people, with ``released``
    already out? A request that writes to nobody never is."""
    sends = people_in([item for _, item in approved.approved_items])
    return sends > 0 and released + sends > limits.sends_per_hour


def settle(selected: "Sequence[int]", results: "Sequence[str]", *,
           extra_codes: "Collection[str]" = ()) -> "tuple[str, tuple[str, ...]]":
    """``(final status, one code per selected item)``. A missing code is ``not_run`` and one
    outside :data:`ITEM_RESULTS` and ``extra_codes`` is ``error`` — the action already happened or
    did not, so an unreadable report must not keep the request from closing, and a sentence is
    never stored as a code. ``done`` only when every item is."""
    known = ITEM_RESULTS | frozenset(extra_codes)
    codes = tuple(r if r in known else RESULT_ERROR for r in results)[:len(selected)]
    codes += (RESULT_NOT_RUN,) * (len(selected) - len(codes))
    ok = bool(codes) and all(c == RESULT_DONE for c in codes)
    return (STATUS_DONE if ok else STATUS_FAILED), codes


def request_state(request: AgentRequest, now: datetime, *, stalled_minutes: int) -> str:
    """What a reader is told: the stored status, except where the clock has overtaken it.

    ``stalled_minutes`` is the queue's own (:attr:`AgentRequestRules.stalled_minutes`), and there is no
    default to forget it by: with another window a reader is told ``not_executed`` of a request
    :meth:`AgentRequestStore.begin` still runs."""
    stalled = now - timedelta(minutes=stalled_minutes)
    if request.status == STATUS_PENDING and now >= request.expires_at:
        return STATUS_EXPIRED
    if request.status == STATUS_APPROVED and (request.decided_at or now) <= stalled:
        return READ_NOT_EXECUTED
    if request.status == STATUS_EXECUTING and (request.started_at or now) <= stalled:
        return READ_UNKNOWN
    return request.status


# ───────────────────────────── the store ─────────────────────────────

@runtime_checkable
class AgentRequestStore(Protocol):
    """What the door (which proposes) and the host's own chat (which decides) program against.

    The clock is always the caller's. Nothing here checks a skill, a role or a tool's name: the
    caller does, at the point of use.
    """

    async def propose(self, *, tenant_id: str, identity_id: str, link_id: str, persona_id: str,
                      role: str, reason: str, items: "Sequence[AgentRequestItem]",
                      now: datetime, limits: "Optional[AgentRequestLimits]" = None,
                      people: "Sequence[str]" = ()) -> ProposeOutcome:
        """File a request and give it the company's next number. All or nothing. ``people`` are ids
        it is about besides the ones its items write to: forgetting a person finds it by them."""
        ...

    async def get(self, tenant_id: str, identity_id: str, number: int) -> "Optional[AgentRequest]":
        """This identity's request, or ``None``. Read its state with :func:`request_state`, given the
        ``stalled_minutes`` of the rules this store was built with."""
        ...

    async def pending_numbers(self, tenant_id: str, identity_id: str, *, now: datetime
                              ) -> "list[int]":
        """The numbers of this identity's requests still waiting at ``now``, smallest first. A
        read: it moves nothing, an expired row included."""
        ...

    async def approve(self, tenant_id: str, identity_id: str, number: int, *, now: datetime,
                      only: "Optional[Sequence[int]]" = None,
                      limits: "Optional[AgentRequestLimits]" = None) -> DecisionOutcome:
        """``pending`` → ``approved``, once. ``only`` names items of a plan (1-based)."""
        ...

    async def refuse(self, tenant_id: str, identity_id: str, number: int, *,
                     now: datetime, withdrawn: bool = False) -> DecisionOutcome:
        """``pending`` → ``refused``; ``withdrawn`` → ``cancelled``, when it is the door taking the
        request back and not the person saying no."""
        ...

    async def begin(self, tenant_id: str, number: int, *, now: datetime
                    ) -> "Optional[AgentRequest]":
        """``approved`` → ``executing``, once, and only while :func:`request_state` still says
        ``approved``. ``None``: not yours to execute — run NOTHING."""
        ...

    async def finish(self, tenant_id: str, number: int, results: "Sequence[str]", *,
                     now: datetime) -> "Optional[AgentRequest]":
        """``executing`` → ``done``/``failed``, with one closed code per approved item
        (:func:`settle`). ``None`` when the request was not executing."""
        ...

    async def cancel_open(self, tenant_id: str, identity_id: str, *, now: datetime
                          ) -> "list[AgentRequest]":
        """Cancel this identity's pending requests; return the ones it cancelled."""
        ...

    async def expire_due(self, *, now: datetime, tenant_id: "Optional[str]" = None
                         ) -> "list[AgentRequest]":
        """Close what nobody decided in time. Each request is returned by ONE call only, so its
        notice and its audit row happen once."""
        ...

    async def record_done(self, *, tenant_id: str, identity_id: str, link_id: str,
                          persona_id: str, role: str, reason: str,
                          items: "Sequence[AgentRequestItem]", people: "Sequence[str]" = (),
                          now: datetime) -> "Optional[AgentRequest]":
        """File what was ALREADY done, with the company's next number: ``done`` from birth, every
        item ``done``. ``people`` are the ids forgetting a person finds the row by; they are no
        message, so the items carry no ``person_id``. ``None`` when the items cannot be stored."""
        ...

    async def list_by_tenant(self, tenant_id: str, *, tool: str = "",
                             limit: int = 500) -> "list[AgentRequest]":
        """The company's rows, newest first; ``tool`` keeps the ones that hold that tool."""
        ...

    async def forget_identity(self, tenant_id: str, identity_id: str) -> int:
        """Forget a person; answer how many rows it touched. The requests of their OWN agent are
        deleted. A request of somebody ELSE's agent that writes to them, or is about them, keeps
        its row and its number and loses its content (``reason``, ``items``, ``people``); one not
        yet begun is cancelled, for there is nothing left to run."""
        ...

    async def prune_older_than(self, days: int, *, dry_run: bool = True,
                               now: "Optional[datetime]" = None) -> int:
        """The retention sweep, by the day the request was filed: how many rows are older than
        ``days``, and — with ``dry_run`` off — they are deleted. ``now`` omitted → the present."""
        ...


class InMemoryAgentRequestStore:
    """The reference store. No method awaits between reading and writing, so on one event loop
    every step is atomic, as a row lock has to make it in a database."""

    def __init__(self, rules: AgentRequestRules) -> None:
        self._rules = rules
        self._rows: "dict[tuple[str, int], AgentRequest]" = {}

    def _of(self, tenant_id: str) -> "list[AgentRequest]":
        return [r for r in self._rows.values() if r.tenant_id == tenant_id]

    def _save(self, request: AgentRequest) -> AgentRequest:
        self._rows[(request.tenant_id, request.number)] = request
        return request

    def _reason(self, reason: str) -> str:
        return clean_reason(reason, visible=self._rules.visible,
                            max_chars=self._rules.max_reason_chars)

    async def propose(self, *, tenant_id: str, identity_id: str, link_id: str, persona_id: str,
                      role: str, reason: str, items: "Sequence[AgentRequestItem]",
                      now: datetime, limits: "Optional[AgentRequestLimits]" = None,
                      people: "Sequence[str]" = ()) -> ProposeOutcome:
        stored, refusal = check_plan(items, max_items=self._rules.max_items,
                                     max_people=self._rules.max_people)
        if refusal:
            return ProposeOutcome(refusal=refusal)
        mine = self._of(tenant_id)
        ceiling = (limits or self._rules.limits).requests_per_hour
        if sum(1 for r in mine if r.created_at > now - _HOUR and r.expires_at > r.created_at
               ) >= ceiling:                      # a `record_done` row never waited
            return ProposeOutcome(refusal="hourly_limit")
        return ProposeOutcome(request=self._save(AgentRequest(
            tenant_id=tenant_id, number=max((r.number for r in mine), default=0) + 1,
            identity_id=identity_id, link_id=link_id, persona_id=persona_id, role=role,
            created_at=now, expires_at=now + timedelta(hours=self._rules.validity_hours),
            reason=self._reason(reason), items=stored, people=tuple(people))))

    async def get(self, tenant_id: str, identity_id: str, number: int) -> "Optional[AgentRequest]":
        row = self._rows.get((tenant_id, number))
        return row if row is not None and row.identity_id == identity_id else None

    async def pending_numbers(self, tenant_id: str, identity_id: str, *, now: datetime
                              ) -> "list[int]":
        return sorted(r.number for r in self._of(tenant_id)
                      if not decision_refusal(r, identity_id, now))

    async def approve(self, tenant_id: str, identity_id: str, number: int, *, now: datetime,
                      only: "Optional[Sequence[int]]" = None,
                      limits: "Optional[AgentRequestLimits]" = None) -> DecisionOutcome:
        row = self._rows.get((tenant_id, number))
        refusal = decision_refusal(row, identity_id, now)
        if row is None or refusal:
            return DecisionOutcome(refusal=refusal)
        selected = pick_items(row, only)
        if selected is None:
            return DecisionOutcome(refusal="bad_items")
        approved = replace(row, status=STATUS_APPROVED, selected=selected, decided_at=now)
        released = sum(people_in([i for _, i in r.approved_items]) for r in self._of(tenant_id)
                       if r.decided_at is not None and r.decided_at > now - _HOUR)
        if over_send_ceiling(approved, released, limits or self._rules.limits):
            return DecisionOutcome(refusal="hourly_limit")
        return DecisionOutcome(request=self._save(approved))

    async def refuse(self, tenant_id: str, identity_id: str, number: int, *,
                     now: datetime, withdrawn: bool = False) -> DecisionOutcome:
        row = self._rows.get((tenant_id, number))
        refusal = decision_refusal(row, identity_id, now)
        if row is None or refusal:
            return DecisionOutcome(refusal=refusal)
        return DecisionOutcome(request=self._save(
            replace(row, status=STATUS_CANCELLED if withdrawn else STATUS_REFUSED,
                    decided_at=now)))

    async def begin(self, tenant_id: str, number: int, *, now: datetime
                    ) -> "Optional[AgentRequest]":
        row = self._rows.get((tenant_id, number))
        if row is None or request_state(
                row, now, stalled_minutes=self._rules.stalled_minutes) != STATUS_APPROVED:
            return None
        return self._save(replace(row, status=STATUS_EXECUTING, started_at=now))

    async def finish(self, tenant_id: str, number: int, results: "Sequence[str]", *,
                     now: datetime) -> "Optional[AgentRequest]":
        row = self._rows.get((tenant_id, number))
        if row is None or row.status != STATUS_EXECUTING:
            return None
        status, codes = settle(row.selected, results, extra_codes=self._rules.extra_codes)
        return self._save(replace(row, status=status, results=codes, finished_at=now))

    async def cancel_open(self, tenant_id: str, identity_id: str, *, now: datetime
                          ) -> "list[AgentRequest]":
        return [self._save(replace(r, status=STATUS_CANCELLED, decided_at=now))
                for r in self._of(tenant_id) if not decision_refusal(r, identity_id, now)]

    async def expire_due(self, *, now: datetime, tenant_id: "Optional[str]" = None
                         ) -> "list[AgentRequest]":
        return [self._save(replace(r, status=STATUS_EXPIRED)) for r in list(self._rows.values())
                if r.status == STATUS_PENDING and now >= r.expires_at
                and tenant_id in (None, r.tenant_id)]

    async def record_done(self, *, tenant_id: str, identity_id: str, link_id: str,
                          persona_id: str, role: str, reason: str,
                          items: "Sequence[AgentRequestItem]", people: "Sequence[str]" = (),
                          now: datetime) -> "Optional[AgentRequest]":
        stored = check_done(items, max_items=self._rules.max_items)
        if not stored:
            return None
        return self._save(AgentRequest(
            tenant_id=tenant_id,
            number=max((r.number for r in self._of(tenant_id)), default=0) + 1,
            identity_id=identity_id, link_id=link_id, persona_id=persona_id, role=role,
            created_at=now, expires_at=now, status=STATUS_DONE, reason=self._reason(reason),
            items=stored, selected=tuple(range(1, len(stored) + 1)),
            results=(RESULT_DONE,) * len(stored), finished_at=now, people=tuple(people)))

    async def list_by_tenant(self, tenant_id: str, *, tool: str = "",
                             limit: int = 500) -> "list[AgentRequest]":
        rows = [r for r in self._of(tenant_id) if not tool or any(i.tool == tool for i in r.items)]
        return sorted(rows, key=lambda r: -r.number)[:limit]

    async def forget_identity(self, tenant_id: str, identity_id: str) -> int:
        touched = 0
        for row in self._of(tenant_id):
            if row.identity_id == identity_id:
                del self._rows[(tenant_id, row.number)]
            elif identity_id in row.people or any(i.person_id == identity_id for i in row.items):
                open_ = row.status in (STATUS_PENDING, STATUS_APPROVED)
                self._save(replace(row, reason="", items=(), people=(),
                                   status=STATUS_CANCELLED if open_ else row.status))
            else:
                continue
            touched += 1
        return touched

    async def prune_older_than(self, days: int, *, dry_run: bool = True,
                               now: "Optional[datetime]" = None) -> int:
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
        old = [key for key, r in self._rows.items() if r.created_at < cutoff]
        if not dry_run:
            for key in old:
                del self._rows[key]
        return len(old)


__all__ = [
    "DECISION_REFUSALS", "ITEM_RESULTS", "MAX_REASON_CHARS", "PROPOSE_REFUSALS",
    "READ_NOT_EXECUTED", "READ_UNKNOWN", "RESULT_DONE", "RESULT_ERROR", "RESULT_NOT_RUN",
    "STATUSES", "STATUS_APPROVED", "STATUS_CANCELLED", "STATUS_DONE",
    "STATUS_EXECUTING", "STATUS_EXPIRED", "STATUS_FAILED", "STATUS_PENDING", "STATUS_REFUSED",
    "TRANSITIONS", "AgentRequest", "AgentRequestItem", "AgentRequestLimits", "AgentRequestRules",
    "AgentRequestStore", "DecisionOutcome", "InMemoryAgentRequestStore", "ProposeOutcome",
    "check_done", "check_plan", "clean_reason", "decision_refusal", "over_send_ceiling",
    "people_in", "pick_items", "request_state", "settle",
]
