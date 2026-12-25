"""How a set of tools enters the door (``cogno_mcp.door.packages``)."""

from __future__ import annotations

import asyncio
import dataclasses
import logging

import pytest

from cogno_mcp.door import DoorCall, OpenPackage, PackageAnswer, ToolPackage, open_packages


async def _no_route(*_a, **_k):
    raise AssertionError("opening a package calls no route")


CALL = DoorCall(link="link-1", identity="person-1", tenant_id="acme", role="MANAGER", local=False,
                request=_no_route)


class Opened:
    def __init__(self, *tools, instructions=""):
        self._tools, self._instructions = tools, instructions

    @property
    def specs(self):
        return [{"name": t} for t in self._tools]

    @property
    def instructions(self):
        return self._instructions

    async def call(self, tool, args):
        return PackageAnswer(text=f"{tool}:{sorted(args)}")


class Package:
    def __init__(self, name, answer):
        self._name, self._answer, self.asked = name, answer, []

    @property
    def name(self):
        return self._name

    async def open(self, call):
        self.asked.append(call)
        if isinstance(self._answer, BaseException):
            raise self._answer
        return self._answer


async def test_the_packages_that_open_come_in_the_order_they_were_wired():
    first, second, third = Opened("a"), Opened("b"), Opened("c")
    wired = [Package("one", first), Package("two", second), Package("three", third)]
    assert await open_packages(wired, CALL) == (first, second, third)
    assert all(p.asked == [CALL] for p in wired), "each is asked once, with the link of THIS message"


async def test_a_package_that_answers_none_is_closed_and_that_is_no_failure(caplog):
    opened = Opened("a")
    with caplog.at_level(logging.DEBUG):
        got = await open_packages([Package("off", None), Package("on", opened)], CALL)
    assert got == (opened,)
    assert caplog.records == []


async def test_no_package_opens_nothing():
    assert await open_packages([], CALL) == ()


async def test_a_package_that_fails_is_closed_alone_and_its_words_are_not_logged(caplog):
    """The message of an exception may quote what a person or an agent wrote; its TYPE does not."""
    before, after = Opened("a"), Opened("b")
    broken = Package("broken", RuntimeError("could not read QUARTZ-NOTE of person-1"))
    with caplog.at_level(logging.DEBUG):
        got = await open_packages([Package("x", before), broken, Package("y", after)], CALL)
    assert got == (before, after)
    record, = caplog.records
    assert (record.name, record.levelno) == ("cogno_mcp.door.packages", logging.WARNING)
    assert record.getMessage() == (
        "event=agent_package_failed package=broken step=open error=RuntimeError")
    assert record.exc_info is None, "a traceback would carry the message"


async def test_a_cancelled_message_is_not_taken_for_a_package_that_failed():
    with pytest.raises(asyncio.CancelledError):
        await open_packages([Package("x", asyncio.CancelledError())], CALL)


def test_an_answer_is_a_plain_read_unless_the_package_says_otherwise():
    answer = PackageAnswer(text="three rows")
    assert dataclasses.astuple(answer) == ("three rows", False, 200, "", None)


def test_the_text_of_an_answer_is_not_in_its_repr():
    answer = PackageAnswer(text="QUARTZ-NOTE of person-1", status=404, is_error=True, action="read")
    assert "QUARTZ" not in repr(answer) and "QUARTZ" not in f"{answer}" and answer.text.startswith("QUARTZ")
    assert repr(answer) == "PackageAnswer(is_error=True, status=404, action='read', detail=None)"


def test_what_the_door_read_cannot_be_rewritten_by_a_package():
    with pytest.raises(dataclasses.FrozenInstanceError):
        CALL.tenant_id = "beta"
    with pytest.raises(dataclasses.FrozenInstanceError):
        PackageAnswer(text="x").action = "y"


def test_a_package_is_recognised_by_its_shape():
    assert isinstance(Package("x", None), ToolPackage) and isinstance(Opened(), OpenPackage)
    assert not isinstance(object(), ToolPackage) and not isinstance(object(), OpenPackage)
