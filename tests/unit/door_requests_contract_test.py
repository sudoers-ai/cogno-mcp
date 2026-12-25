"""ONE contract for the queue of agent requests, for every store that implements it.

``test_door_requests.py`` runs it over ``InMemoryAgentRequestStore``; a host runs the same over its
database store. A subclass supplies the ``store`` fixture, built over :data:`RULES`, and nothing
else. Every clock is injected; the people are ids that exist nowhere.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from cogno_mcp.door.requests import (
    AgentRequestItem, AgentRequestLimits, AgentRequestRules, AgentRequestStore, request_state)

T0 = datetime(2030, 5, 14, 12, 0, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)

HOLDER, OTHER, FRIEND = "u-holder", "u-other", "u-friend"

#: A character no screen shows, and the cleaner a host would pass (here: that one, dropped).
UNSEEN = "\u200b"


def visible(text: str) -> str:
    return text.replace(UNSEEN, "")


RULES = AgentRequestRules(
    validity_hours=6, max_items=4, max_people=2, stalled_minutes=7, max_reason_chars=40,
    limits=AgentRequestLimits(requests_per_hour=9, sends_per_hour=5), visible=visible,
    extra_codes=frozenset({"nobody_there"}))


def note(to: str = FRIEND, text: str = "The parcel is at the desk.") -> AgentRequestItem:
    return AgentRequestItem(tool="send_note", args={"to": to, "text": text},
                            summary=f"Note to {to}", person_id=to)


def timer(text: str = "turn the oven off") -> AgentRequestItem:
    return AgentRequestItem(tool="set_timer", args={"text": text, "minutes": 30}, summary=text)


def change(**args) -> AgentRequestItem:
    return AgentRequestItem(tool="change_shelf", args=args, summary="Move a shelf")


def ask(*items, now=T0, tenant="acme", identity=HOLDER, **over) -> dict:
    return {**dict(tenant_id=tenant, identity_id=identity, link_id="link-7", persona_id="P",
                   role="MANAGER", reason="so that it is not forgotten", items=items or (note(),),
                   now=now), **over}


async def file(store, *items, **over):
    outcome = await store.propose(**ask(*items, **over))
    assert outcome.ok, outcome.refusal
    return outcome.request


class AgentRequestsContract:
    # ── filing ────────────────────────────────────────────────────────────────────────────

    async def test_a_request_is_filed_pending_and_reads_back_whole(self, store):
        assert isinstance(store, AgentRequestStore)
        filed = await file(store, note(text="café, «keys» 🔑"), timer())
        assert (filed.number, filed.status, filed.expires_at) == (1, "pending", T0 + 6 * HOUR)
        assert (filed.link_id, filed.role, filed.persona_id) == ("link-7", "MANAGER", "P")
        assert (filed.created_at, filed.selected, filed.results) == (T0, (), ())
        assert await store.get("acme", HOLDER, 1) == filed
        assert [i.tool for i in filed.items] == ["send_note", "set_timer"]
        assert filed.items[0].args["text"] == "café, «keys» 🔑"

    async def test_numbers_count_per_company_and_two_at_once_never_share_one(self, store):
        filed = await asyncio.gather(*(file(store) for _ in range(6)))
        assert sorted(r.number for r in filed) == [1, 2, 3, 4, 5, 6]
        assert (await file(store, tenant="beta")).number == 1

    async def test_what_the_proposer_still_holds_cannot_change_the_request(self, store):
        args = {"to": FRIEND, "text": "the approved words", "list": [1]}
        await file(store, AgentRequestItem(tool="send_note", args=args, person_id=FRIEND))
        args["text"] = "other words"
        args["list"].append(2)
        kept = (await store.get("acme", HOLDER, 1)).items[0].args
        assert (kept["text"], kept["list"]) == ("the approved words", [1])

    async def test_a_plan_outside_the_limits_files_nothing(self, store):
        cases = [((), "empty_plan"),
                 ((timer(),) * 5, "too_many_items"),
                 ((note(),) * 3, "too_many_people"),
                 ((AgentRequestItem(tool=""),), "bad_item"),
                 ((AgentRequestItem(tool="set_timer", args={"at": T0}),), "bad_item"),
                 ((AgentRequestItem(tool="set_timer", args={"n": float("nan")}),), "bad_item"),
                 ((timer("nul \x00 inside"),), "bad_item"),
                 ((timer("lone \ud800 surrogate"),), "bad_item"),
                 ((timer(), timer("nul \x00 in the second")), "bad_item")]
        for items, refusal in cases:
            got = await store.propose(**{**ask(), "items": items})
            assert (got.ok, got.request, got.refusal) == (False, None, refusal)
        # the control: the largest plan allowed is filed, as the FIRST number
        assert (await file(store, note(), note(), timer(), timer())).number == 1

    async def test_the_agents_sentence_is_stored_clean_and_cut(self, store):
        said = f"  two\nlines{UNSEEN} of\x00 it " + "x" * 90
        assert (await file(store, reason=said)).reason == "two lines of it " + "x" * 24

    async def test_the_hourly_ceiling_is_the_companys_and_the_hour_rolls(self, store):
        limits = AgentRequestLimits(requests_per_hour=2, sends_per_hour=9)
        await file(store, limits=limits)
        await file(store, limits=limits, identity=OTHER, link_id="another-link")
        third = ask(timer(), limits=limits)
        assert (await store.propose(**{**third, "now": T0 + 59 * MIN})).refusal == "hourly_limit"
        assert (await store.propose(**{**third, "tenant_id": "beta"})).ok
        assert (await store.propose(**{**third, "now": T0 + HOUR})).ok

    async def test_a_call_with_no_ceiling_of_its_own_meets_the_queues(self, store):
        got = await asyncio.gather(*(store.propose(**ask(timer())) for _ in range(12)))
        assert [o.refusal for o in got if not o.ok] == ["hourly_limit"] * 3

    # ── deciding ──────────────────────────────────────────────────────────────────────────

    async def test_two_approvals_at_once_give_one_and_it_executes_once(self, store):
        await file(store)
        got = await asyncio.gather(*(store.approve("acme", HOLDER, 1, now=T0 + MIN)
                                     for _ in range(5)))
        assert sorted(o.refusal for o in got) == ["", "already", "already", "already", "already"]
        won, = [o.request for o in got if o.ok]
        assert (won.status, won.selected, won.decided_at) == ("approved", (1,), T0 + MIN)
        ran = await asyncio.gather(*(store.begin("acme", 1, now=T0 + 2 * MIN) for _ in range(5)))
        begun, = [r for r in ran if r is not None]
        assert (begun.status, begun.started_at) == ("executing", T0 + 2 * MIN)

    async def test_an_approval_and_a_refusal_at_once_have_one_winner(self, store):
        for n in range(1, 6):
            await file(store, timer())
            yes, no = await asyncio.gather(store.approve("acme", HOLDER, n, now=T0),
                                           store.refuse("acme", HOLDER, n, now=T0))
            assert yes.ok != no.ok
            assert (yes.refusal, no.refusal) in {("", "already"), ("refused", "")}

    async def test_only_the_holder_in_their_own_company_decides_or_reads(self, store):
        await file(store)
        for tenant, identity, number in (("acme", OTHER, 1), ("beta", HOLDER, 1),
                                         ("acme", HOLDER, 2)):
            assert (await store.approve(tenant, identity, number, now=T0)).refusal == "unknown"
            assert (await store.refuse(tenant, identity, number, now=T0)).refusal == "unknown"
            assert await store.get(tenant, identity, number) is None
        assert (await store.approve("acme", HOLDER, 1, now=T0)).ok

    async def test_the_numbers_waiting_are_the_holders_own_undecided_ones_in_order(self, store):
        for identity in (OTHER, HOLDER, HOLDER, HOLDER, HOLDER):
            await file(store, identity=identity)
        await file(store, tenant="beta")
        await store.approve("acme", HOLDER, 3, now=T0)
        await store.refuse("acme", HOLDER, 4, now=T0)
        assert await store.pending_numbers("acme", HOLDER, now=T0) == [2, 5]
        assert await store.pending_numbers("acme", OTHER, now=T0) == [1]
        assert await store.pending_numbers("beta", HOLDER, now=T0) == [1]
        assert await store.pending_numbers("acme", FRIEND, now=T0) == []
        assert await store.pending_numbers("acme", HOLDER, now=T0 + 6 * HOUR) == [], "expired"
        assert (await store.get("acme", HOLDER, 2)).status == "pending", "a read moves nothing"

    async def test_a_refused_request_is_never_approved_nor_begun(self, store):
        await file(store)
        said_no = (await store.refuse("acme", HOLDER, 1, now=T0 + MIN)).request
        assert (said_no.status, said_no.decided_at) == ("refused", T0 + MIN)
        assert (await store.approve("acme", HOLDER, 1, now=T0)).refusal == "refused"
        assert await store.begin("acme", 1, now=T0) is None

    async def test_a_request_the_door_takes_back_is_cancelled_and_not_refused(self, store):
        """The person said nothing: the trail must not read that they said no."""
        await file(store)
        assert (await store.refuse("acme", HOLDER, 1, now=T0, withdrawn=True)
                ).request.status == "cancelled"
        assert (await store.approve("acme", HOLDER, 1, now=T0)).refusal == "cancelled"

    async def test_a_request_dies_at_its_deadline_swept_or_not(self, store):
        await file(store)
        await file(store)
        assert (await store.approve("acme", HOLDER, 1, now=T0 + 6 * HOUR - MIN)).ok
        late = T0 + 6 * HOUR
        assert request_state(await store.get("acme", HOLDER, 2), late,
                             stalled_minutes=RULES.stalled_minutes) == "expired"
        assert (await store.approve("acme", HOLDER, 2, now=late)).refusal == "expired"
        assert (await store.refuse("acme", HOLDER, 2, now=late)).refusal == "expired"
        assert await store.cancel_open("acme", HOLDER, now=late) == []
        assert [(r.number, r.status) for r in await store.expire_due(now=late)] == [(2, "expired")]
        assert (await store.approve("acme", HOLDER, 2, now=late)).refusal == "expired"

    async def test_an_expired_request_is_handed_out_once(self, store):
        await file(store)
        await file(store, tenant="beta")
        late = T0 + 7 * HOUR
        assert await store.expire_due(now=T0 + HOUR) == []
        assert [r.tenant_id for r in await store.expire_due(now=late, tenant_id="beta")] == ["beta"]
        assert [r.tenant_id for r in await store.expire_due(now=late)] == ["acme"]
        assert await store.expire_due(now=late) == []

    async def test_cancelling_the_link_cancels_what_that_person_has_open(self, store):
        await file(store)
        await file(store)
        await file(store, identity=OTHER)
        assert (await store.approve("acme", HOLDER, 1, now=T0)).ok
        gone, = await store.cancel_open("acme", HOLDER, now=T0 + MIN)
        assert (gone.number, gone.status, gone.decided_at) == (2, "cancelled", T0 + MIN)
        assert (await store.approve("acme", HOLDER, 2, now=T0)).refusal == "cancelled"
        assert (await store.approve("acme", OTHER, 3, now=T0)).ok

    # ── a plan ────────────────────────────────────────────────────────────────────────────

    async def test_part_of_a_plan_is_approved_in_the_plans_order(self, store):
        await file(store, timer("one"), timer("two"), timer("three"))
        for only in ([], [0], [4], [1, 9]):
            assert (await store.approve("acme", HOLDER, 1, now=T0, only=only)
                    ).refusal == "bad_items"
        got = (await store.approve("acme", HOLDER, 1, now=T0, only=[3, 1, 3])).request
        assert (got.selected, got.left_out) == ((1, 3), (2,))
        await file(store, timer("one"), timer("two"))
        rest = (await store.approve("acme", HOLDER, 2, now=T0, only=[2])).request
        assert (rest.selected, rest.left_out) == ((2,), (1,))
        await file(store, timer("one"), timer("two"))
        every = (await store.approve("acme", HOLDER, 3, now=T0, only=[2, 1])).request
        assert (every.selected, every.left_out) == ((1, 2), ()), "naming them all is allowed"
        begun = await store.begin("acme", 1, now=T0)
        assert [(n, i.summary) for n, i in begun.approved_items] == [(1, "one"), (3, "three")]

    async def test_the_hourly_messages_ceiling_holds_the_approval_and_not_the_request(self, store):
        limits = AgentRequestLimits(requests_per_hour=9, sends_per_hour=2)
        for items in ((note(),), (note(), note()), (timer(),)):
            await file(store, *items)
        assert (await store.approve("acme", HOLDER, 1, now=T0, limits=limits)).ok
        held = await store.approve("acme", HOLDER, 2, now=T0 + MIN, limits=limits)
        assert held.refusal == "hourly_limit"
        assert (await store.approve("acme", HOLDER, 3, now=T0 + MIN, limits=limits)).ok, \
            "an action that writes to nobody is not a send"
        lowered = AgentRequestLimits(requests_per_hour=9, sends_per_hour=0)
        await file(store, timer())
        assert (await store.approve("acme", HOLDER, 4, now=T0 + MIN, limits=lowered)).ok, \
            "not even when more went out than the ceiling now allows"
        assert (await store.approve("acme", HOLDER, 2, now=T0 + HOUR, limits=limits)).ok

    async def test_an_approval_in_part_spends_only_what_it_releases(self, store):
        limits = AgentRequestLimits(requests_per_hour=9, sends_per_hour=1)
        await file(store, note(), note())
        assert (await store.approve("acme", HOLDER, 1, now=T0, limits=limits)
                ).refusal == "hourly_limit"
        assert (await store.approve("acme", HOLDER, 1, now=T0, limits=limits, only=[2])).ok

    async def test_two_approvals_at_once_never_pass_the_messages_ceiling(self, store):
        for _ in range(4):
            await file(store)
        limits = AgentRequestLimits(requests_per_hour=9, sends_per_hour=2)
        got = await asyncio.gather(*(store.approve("acme", HOLDER, n, now=T0, limits=limits)
                                     for n in (1, 2, 3, 4)))
        assert sorted(o.refusal for o in got) == ["", "", "hourly_limit", "hourly_limit"]

    async def test_the_messages_ceiling_counts_this_companys_alone(self, store):
        """Each company has the whole ceiling: what another one released in the hour is not in it."""
        limits = AgentRequestLimits(requests_per_hour=9, sends_per_hour=2)
        for tenant in ("beta", "acme", "gamma"):
            await file(store, note(), note(), tenant=tenant)
            await file(store, note(), tenant=tenant)
            await file(store, note(), tenant=tenant, now=T0 + MIN)
        for tenant in ("beta", "acme", "gamma"):
            assert (await store.approve(tenant, HOLDER, 1, now=T0, limits=limits)).ok, tenant
        for tenant in ("beta", "acme", "gamma"):
            assert (await store.approve(tenant, HOLDER, 2, now=T0 + MIN, limits=limits)
                    ).refusal == "hourly_limit", "the control: its own two do count"
        assert (await store.approve("acme", HOLDER, 3, now=T0 + HOUR, limits=limits)).ok

    async def test_an_approval_with_no_ceiling_of_its_own_meets_the_queues(self, store):
        for _ in range(3):
            await file(store, note(), note())
        got = [(await store.approve("acme", HOLDER, n, now=T0)).refusal for n in (1, 2, 3)]
        assert got == ["", "", "hourly_limit"]                 # 2 + 2 + 2 would pass the 5

    # ── running ───────────────────────────────────────────────────────────────────────────

    async def test_finishing_records_each_item_and_closes_the_request(self, store):
        await file(store, timer(), note(), timer())
        await store.approve("acme", HOLDER, 1, now=T0)
        assert await store.finish("acme", 1, ["done"] * 3, now=T0) is None, "nobody began it"
        await store.begin("acme", 1, now=T0)
        closed = await store.finish("acme", 1, ["done", "nobody_there"], now=T0 + MIN)
        assert (closed.status, closed.results) == ("failed", ("done", "nobody_there", "not_run"))
        assert closed.finished_at == T0 + MIN
        assert await store.finish("acme", 1, ["done"] * 3, now=T0 + MIN) is None
        assert await store.get("acme", HOLDER, 1) == closed

    async def test_everything_done_is_done(self, store):
        await file(store)
        await store.approve("acme", HOLDER, 1, now=T0)
        await store.begin("acme", 1, now=T0)
        assert (await store.finish("acme", 1, ["done"], now=T0)).status == "done"

    async def test_a_sentence_in_place_of_a_code_is_not_kept(self, store):
        await file(store)
        await store.approve("acme", HOLDER, 1, now=T0)
        await store.begin("acme", 1, now=T0)
        assert (await store.finish("acme", 1, ["they said the address was wrong"], now=T0)
                ).results == ("error",)

    async def test_a_process_that_died_never_makes_a_request_run_again(self, store):
        await file(store)
        await file(store)
        for n in (1, 2):
            await store.approve("acme", HOLDER, n, now=T0)
        await store.begin("acme", 1, now=T0)
        window = RULES.stalled_minutes
        later = T0 + window * MIN
        started, waiting = [await store.get("acme", HOLDER, n) for n in (1, 2)]
        assert request_state(started, later, stalled_minutes=window) == "unknown"
        assert request_state(waiting, later, stalled_minutes=window) == "not_executed"
        assert request_state(waiting, later - MIN, stalled_minutes=window) == "approved"
        assert await store.begin("acme", 1, now=later) is None
        assert await store.begin("acme", 2, now=later) is None
        assert await store.begin("acme", 2, now=later - MIN) is not None, "one minute earlier"

    # ── leaving ───────────────────────────────────────────────────────────────────────────

    async def test_forgetting_the_holder_takes_their_requests_and_nobody_elses(self, store):
        await file(store)
        await file(store, identity=OTHER)
        await file(store, tenant="beta")
        assert await store.forget_identity("acme", HOLDER) == 1
        assert await store.get("acme", HOLDER, 1) is None
        assert await store.get("acme", OTHER, 2) is not None
        assert await store.get("beta", HOLDER, 1) is not None

    async def test_forgetting_a_recipient_blanks_the_content_and_keeps_the_number(self, store):
        await file(store)
        await file(store, note(to=FRIEND + "-2"))
        await file(store)
        await store.approve("acme", HOLDER, 3, now=T0)
        assert await store.forget_identity("acme", FRIEND) == 2
        for n in (1, 3):
            blank = await store.get("acme", HOLDER, n)
            assert (blank.status, blank.reason, blank.items) == ("cancelled", "", ())
        assert await store.begin("acme", 3, now=T0) is None
        assert (await store.get("acme", HOLDER, 2)).items, "another person's id is not a prefix"
        assert (await file(store)).number == 4

    async def test_forgetting_a_recipient_leaves_a_closed_request_as_it_ended(self, store):
        await file(store)
        await store.approve("acme", HOLDER, 1, now=T0)
        await store.begin("acme", 1, now=T0)
        await store.finish("acme", 1, ["done"], now=T0)
        assert await store.forget_identity("acme", FRIEND) == 1
        blank = await store.get("acme", HOLDER, 1)
        assert (blank.status, blank.results, blank.items) == ("done", ("done",), ())

    async def test_a_request_about_somebody_it_writes_to_nobody_of_is_blanked_with_them(self, store):
        """A change is no message: whoever it is about goes in ``people`` alone."""
        await file(store, change(shelf=3), people=[OTHER, FRIEND, FRIEND])
        await file(store, change(shelf=3))
        await file(store, note(), people=[OTHER])
        assert await store.forget_identity("beta", OTHER) == 0
        assert await store.forget_identity("acme", OTHER) == 2
        for n in (1, 3):
            blank = await store.get("acme", HOLDER, n)
            assert (blank.status, blank.reason, blank.items) == ("cancelled", "", ())
        assert (await store.get("acme", HOLDER, 2)).items
        await file(store, note(), people=[OTHER])               # its item's person counts too
        assert await store.forget_identity("acme", FRIEND) == 1
        assert (await store.get("acme", HOLDER, 4)).items == ()

    async def test_the_retention_counts_dry_and_deletes_armed(self, store):
        await file(store, now=T0 - 31 * DAY)
        await file(store, now=T0 - 30 * DAY)
        assert await store.prune_older_than(30, now=T0) == 1, "dry unless it is told"
        assert await store.get("acme", HOLDER, 1) is not None
        assert await store.prune_older_than(30, dry_run=False, now=T0) == 1
        assert await store.get("acme", HOLDER, 1) is None
        assert await store.get("acme", HOLDER, 2) is not None

    async def test_what_was_done_at_once_is_born_done_and_spends_no_ceiling(self, store):
        made = change(created=["a|b|c"])
        row = await store.record_done(**ask(made, people=[FRIEND]))
        assert (row.number, row.status, row.selected, row.results) == (1, "done", (1,), ("done",))
        assert (row.expires_at, row.finished_at) == (T0, T0)
        assert await store.pending_numbers("acme", HOLDER, now=T0) == []
        one = AgentRequestLimits(requests_per_hour=1, sends_per_hour=1)
        asked = await store.propose(**ask(timer(), limits=one))
        assert asked.ok and asked.request.number == 2
        assert [r.number for r in await store.list_by_tenant("acme")] == [2, 1]
        assert [r.number for r in await store.list_by_tenant("acme", limit=1)] == [2]
        kept = await store.list_by_tenant("acme", tool="change_shelf")
        assert [r.number for r in kept] == [1] and kept[0].items[0].args == made.args
        assert await store.list_by_tenant("beta") == []
        # a message to a person is a request, never something already done
        assert await store.record_done(**ask(note())) is None
        assert await store.record_done(**ask(*(timer(),) * 5)) is None, "the plan's ceiling holds"
        assert await store.forget_identity("acme", FRIEND) == 1
        assert (await store.list_by_tenant("acme"))[-1].items == ()
