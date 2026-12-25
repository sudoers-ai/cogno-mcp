"""The queue of what an outside agent asked to do (``cogno_mcp.door.requests``): the shared contract
over the in-memory store, the rules a host has to write down, and what never leaves a row."""

from __future__ import annotations

import logging
from dataclasses import FrozenInstanceError, fields, replace
from datetime import datetime, timezone

import pytest

from cogno_mcp.door import requests as queue
from cogno_mcp.door.requests import (
    DECISION_REFUSALS, ITEM_RESULTS, MAX_REASON_CHARS, PROPOSE_REFUSALS, STATUSES, TRANSITIONS,
    AgentRequest, AgentRequestItem, AgentRequestLimits, AgentRequestRules,
    DecisionOutcome, InMemoryAgentRequestStore, clean_reason, request_state, settle)
from tests.unit.door_requests_contract_test import (
    DAY, FRIEND, HOLDER, HOUR, MIN, RULES, T0, UNSEEN, AgentRequestsContract, ask, change, file, note,
    timer, visible)


class TestInMemory(AgentRequestsContract):
    @pytest.fixture
    def store(self):
        return InMemoryAgentRequestStore(RULES)


# ── the life ────────────────────────────────────────────────────────────────────────────────

MOVES = {
    "approved": lambda s: s.approve("acme", HOLDER, 1, now=T0),
    "refused": lambda s: s.refuse("acme", HOLDER, 1, now=T0),
    "cancelled": lambda s: s.cancel_open("acme", HOLDER, now=T0),
    "expired": lambda s: s.expire_due(now=T0 + DAY),
    "executing": lambda s: s.begin("acme", 1, now=T0),
    "done": lambda s: s.finish("acme", 1, ["done"], now=T0),
    "failed": lambda s: s.finish("acme", 1, ["error"], now=T0),
}
PATHS = {"pending": (), "approved": ("approved",), "refused": ("refused",),
         "cancelled": ("cancelled",), "expired": ("expired",),
         "executing": ("approved", "executing"), "done": ("approved", "executing", "done"),
         "failed": ("approved", "executing", "failed")}


@pytest.mark.parametrize("start", sorted(STATUSES))
async def test_every_move_the_store_makes_is_in_the_table_of_transitions(start):
    reached = set()
    for move in MOVES.values():
        store = InMemoryAgentRequestStore(RULES)
        await file(store)
        for step in PATHS[start]:
            await MOVES[step](store)
        assert (await store.get("acme", HOLDER, 1)).status == start
        await move(store)
        reached.add((await store.get("acme", HOLDER, 1)).status)
    assert reached - {start} == set(TRANSITIONS.get(start, frozenset()))


async def test_the_words_a_reader_is_told_are_the_stored_ones_until_the_clock_overtakes_them():
    store = InMemoryAgentRequestStore(RULES)
    row = await file(store)
    assert request_state(row, T0 + 6 * HOUR - MIN, stalled_minutes=10) == "pending"
    for status, stamp, overdue in (("approved", "decided_at", "not_executed"),
                                   ("executing", "started_at", "unknown")):
        at = replace(row, status=status, **{stamp: T0})
        late = T0 + 10 * MIN
        assert request_state(at, late - MIN, stalled_minutes=10) == status
        assert request_state(at, late, stalled_minutes=10) == overdue
        assert request_state(at, late, stalled_minutes=11) == status
        assert request_state(replace(at, **{stamp: None}), late, stalled_minutes=10
                             ) == status, "no stamp, no verdict"
        assert overdue not in STATUSES
    for final in ("done", "failed", "refused", "cancelled", "expired"):
        assert request_state(replace(row, status=final), T0 + 9 * DAY, stalled_minutes=10) == final


@pytest.mark.parametrize("window", [0, 1, 10, 30])
async def test_what_a_reader_is_told_and_what_begin_does_are_one_rule(window):
    """At every minute, whatever window the host chose: `approved` is told if and only if it would run."""
    for minutes in range(0, 33):
        store, now = InMemoryAgentRequestStore(replace(RULES, stalled_minutes=window)), T0 + minutes * MIN
        await file(store)
        waiting = (await store.approve("acme", HOLDER, 1, now=T0)).request
        told = request_state(waiting, now, stalled_minutes=window)
        assert told == ("approved" if minutes < window else "not_executed")
        assert (await store.begin("acme", 1, now=now) is not None) == (told == "approved")


async def test_a_reader_cannot_leave_the_window_out():
    row = await file(InMemoryAgentRequestStore(RULES))
    with pytest.raises(TypeError, match="stalled_minutes"):
        request_state(row, T0)                                           # type: ignore[call-arg]


async def test_the_retention_reads_the_present_when_no_clock_is_given():
    store = InMemoryAgentRequestStore(RULES)
    await file(store, now=datetime.now(timezone.utc) - 3 * DAY)
    await file(store, now=datetime.now(timezone.utc))
    assert (await store.prune_older_than(2), await store.prune_older_than(4)) == (1, 0)


# ── the numbers and the words are the host's ────────────────────────────────────────────────

def test_a_queue_is_not_built_without_the_limits_the_product_decides():
    """An absent ceiling must be an error, never a queue without that ceiling."""
    whole = {f.name: getattr(RULES, f.name) for f in fields(AgentRequestRules)}
    assert AgentRequestRules(**whole) == RULES
    for name in ("validity_hours", "max_items", "max_people", "limits", "visible", "stalled_minutes"):
        with pytest.raises(TypeError, match=name):
            AgentRequestRules(**{k: v for k, v in whole.items() if k != name})
    for name in ("requests_per_hour", "sends_per_hour"):
        both = {"requests_per_hour": 1, "sends_per_hour": 1}
        del both[name]
        with pytest.raises(TypeError, match=name):
            AgentRequestLimits(**both)
    # the one that has a default is the one `docs/DOOR.md` lists with one
    assert MAX_REASON_CHARS == 200 != RULES.max_reason_chars


@pytest.mark.parametrize("wrong", [{"validity_hours": 0}, {"validity_hours": -1}, {"max_items": -1},
                                   {"max_people": -1}, {"stalled_minutes": -1},
                                   {"max_reason_chars": -1}])
def test_a_rule_that_would_switch_a_limit_off_is_refused(wrong):
    with pytest.raises(ValueError):
        replace(RULES, **wrong)


async def test_a_queue_that_writes_to_nobody_is_a_rule_and_not_a_mistake():
    store = InMemoryAgentRequestStore(replace(RULES, max_people=0))
    assert (await store.propose(**ask(note()))).refusal == "too_many_people"
    assert (await store.propose(**ask(timer()))).ok


async def test_no_record_can_be_rewritten_in_place():
    """What the person approved is what runs: a row moves by being replaced in its store."""
    asked = await InMemoryAgentRequestStore(RULES).propose(**ask())
    for record, name in ((asked, "request"), (asked.request, "status"),
                         (asked.request.items[0], "tool"), (DecisionOutcome(), "refusal"),
                         (RULES, "max_items"), (RULES.limits, "sends_per_hour")):
        with pytest.raises(FrozenInstanceError):
            setattr(record, name, "x")


async def test_a_request_is_never_taken_for_something_already_done():
    """The hourly ceiling leaves out a row whose deadline is the instant it was filed; with any
    validity a queue accepts, a request's never is."""
    store = InMemoryAgentRequestStore(replace(RULES, validity_hours=1))
    limits = AgentRequestLimits(requests_per_hour=2, sends_per_hour=2)
    made = [await store.propose(**ask(timer(), limits=limits)) for _ in range(3)]
    assert [m.refusal for m in made] == ["", "", "hourly_limit"]
    assert all(m.request.expires_at > m.request.created_at for m in made[:2])


def test_a_ceiling_nobody_can_read_is_the_default():
    default = AgentRequestLimits(requests_per_hour=8, sends_per_hour=3)
    assert AgentRequestLimits.from_mapping(None, default=default) == default
    assert AgentRequestLimits.from_mapping({"other": 1}, default=default) == default
    for bad in ("many", None, -1, True, float("inf"), [3]):
        assert AgentRequestLimits.from_mapping(
            {"requests_per_hour": bad, "sends_per_hour": bad}, default=default) == default
    assert AgentRequestLimits.from_mapping(
        {"requests_per_hour": "4", "sends_per_hour": 0}, default=default
    ) == AgentRequestLimits(requests_per_hour=4, sends_per_hour=0)


async def test_a_zero_ceiling_is_a_ceiling_and_not_an_absent_one():
    store = InMemoryAgentRequestStore(RULES)
    none = AgentRequestLimits(requests_per_hour=0, sends_per_hour=0)
    assert (await store.propose(**ask(limits=none))).refusal == "hourly_limit"
    await file(store)
    assert (await store.approve("acme", HOLDER, 1, now=T0, limits=none)).refusal == "hourly_limit"


def test_an_unreadable_report_closes_as_an_error_and_never_as_done():
    assert settle((1, 2), ["done", "done"]) == ("done", ("done", "done"))
    assert settle((1, 2), ["done"]) == ("failed", ("done", "not_run"))
    assert settle((1,), ["done", "error"]) == ("done", ("done",)), "one code per approved item"
    assert settle((1,), ["they said the address was wrong"]) == ("failed", ("error",))
    assert settle((), []) == ("failed", ())
    assert settle((1, 2), ["off", "done"]) == ("failed", ("error", "done"))
    assert settle((1, 2), ["off", "done"], extra_codes={"off"}) == ("failed", ("off", "done"))
    assert ITEM_RESULTS == {"done", "not_run", "error"}


def test_the_agents_sentence_is_one_line_with_a_ceiling():
    assert clean_reason("  tell\nthem\x00 now \ud800", visible=str) == "tell them now ?"
    assert clean_reason("x" * 900, visible=str) == "x" * MAX_REASON_CHARS
    assert clean_reason("x" * 900, visible=str, max_chars=3) == "xxx"
    assert clean_reason(None, visible=str) == ""


def test_the_sentence_is_cleaned_before_it_is_cut():
    """Cut first, a sentence padded with what nobody sees would lose the words that count."""
    assert clean_reason(UNSEEN * 50 + "buy bread", visible=visible, max_chars=9) == "buy bread"
    assert clean_reason(f"a{UNSEEN}b", visible=str) == f"a{UNSEEN}b", "the cleaner is the host's"


async def test_the_refusals_are_the_closed_codes_and_nothing_a_person_reads():
    """The library says a code; the host has the sentence. No refusal carries what was asked."""
    store = InMemoryAgentRequestStore(replace(RULES, limits=AgentRequestLimits(4, 0)))
    said = {(await store.propose(**{**ask(), "items": items})).refusal
            for items in ((), (timer(),) * 5, (note(),) * 3, (AgentRequestItem(tool=""),))}
    for _ in range(5):
        said.add((await store.propose(**ask())).refusal)
    assert said - {""} == PROPOSE_REFUSALS
    await store.refuse("acme", HOLDER, 2, now=T0)
    await store.refuse("acme", HOLDER, 3, now=T0, withdrawn=True)
    done = await store.record_done(**ask(change()))
    heard = {(await store.approve("acme", HOLDER, n, now=T0, only=only)).refusal
             for n, only in ((1, None), (1, [9]), (2, None), (3, None), (done.number, None), (99, None))}
    heard.add((await store.approve("acme", HOLDER, 1, now=T0 + DAY)).refusal)
    assert heard == DECISION_REFUSALS


# ── the text of a request is somebody else's ────────────────────────────────────────────────

SECRET = "ZIRCON"


async def test_no_text_of_a_request_reaches_a_log_a_repr_or_an_error(caplog):
    """Everything the outside agent wrote is marked; the whole life runs at DEBUG."""
    store, shown = InMemoryAgentRequestStore(RULES), []
    item = AgentRequestItem(tool="send_note", args={"text": f"{SECRET}-args", f"{SECRET}-key": 1},
                            summary=f"{SECRET}-summary", person_id=f"{SECRET}-person")
    marked = dict(reason=f"{SECRET}-reason", people=[f"{SECRET}-about"])
    with caplog.at_level(logging.DEBUG):
        for bad in (replace(item, args={"x": f"{SECRET}\x00"}), replace(item, args={SECRET: T0}),
                    replace(item, args={SECRET: "\ud800"}), replace(item, tool="")):
            shown.append(await store.propose(**ask(bad, **marked)))
        shown.append(await store.propose(**ask(item, item, item, **marked)))      # too many people
        for _ in range(4):
            shown.append(await store.propose(**ask(item, **marked)))
        shown.append(await store.approve("acme", HOLDER, 1, now=T0))
        shown.append(await store.begin("acme", 1, now=T0))
        shown.append(await store.finish("acme", 1, [f"{SECRET}-result"], now=T0))
        shown.append(await store.refuse("acme", HOLDER, 2, now=T0))
        shown.append(await store.cancel_open("acme", HOLDER, now=T0))
        shown.append(await store.record_done(**ask(replace(item, person_id=""), **marked)))
        shown.append(await store.list_by_tenant("acme"))
        shown.append(await store.expire_due(now=T0 + DAY))
        shown.append(await store.forget_identity("acme", f"{SECRET}-person"))
        shown.append(await store.prune_older_than(0, dry_run=False, now=T0 + DAY))
    assert caplog.records == []
    assert SECRET not in repr(shown) and SECRET not in "".join(map(str, shown))
    kept = [o.request for o in shown if getattr(o, "request", None)]
    assert kept and all(isinstance(r, AgentRequest) and SECRET in r.reason for r in kept), \
        "the control: the marks were stored, so there was something to leak"


def test_the_queue_has_no_way_to_log():
    """Not «it logs safely»: the module holds no logger, so a line added later has to come here."""
    assert not [n for n, v in vars(queue).items()
                if v is logging or isinstance(v, (logging.Logger, logging.LoggerAdapter))]


def test_an_items_people_and_words_are_not_in_its_repr():
    assert repr(note(to=FRIEND)) == "AgentRequestItem(tool='send_note')"
