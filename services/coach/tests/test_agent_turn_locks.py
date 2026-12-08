"""Per-user turn locks (`agent.service._UserTurnLocks`): one turn of a user at a
time, in arrival order; a turn that waits, times out, is cancelled or fails
holds nothing afterwards; a user's entry is dropped once no turn holds or waits
for it. The uvicorn-level behaviour is in test_agent_turn_serialization.py."""
from __future__ import annotations

import asyncio

import pytest

import agent.service as svc


def test_entry_dropped_when_idle():
    async def run():
        locks = svc._UserTurnLocks()
        for user in ("a", "b", "c"):
            hold = await locks.acquire(user)
            assert locks.waiting_or_running(user) == 1
            hold.release()
            hold.release()  # a second release is a no-op
        return len(locks)

    assert asyncio.run(run()) == 0


def test_same_user_waits_in_arrival_order_other_users_do_not():
    async def run():
        locks = svc._UserTurnLocks()
        order = []

        async def turn(user, name, hold_s):
            hold = await locks.acquire(user)
            order.append(f"start {name}")
            await asyncio.sleep(hold_s)
            order.append(f"end {name}")
            hold.release()

        tasks = [asyncio.create_task(turn("u", "A", 0.05))]
        await asyncio.sleep(0)
        tasks.append(asyncio.create_task(turn("u", "B", 0.01)))
        await asyncio.sleep(0)
        tasks.append(asyncio.create_task(turn("u", "C", 0.01)))
        tasks.append(asyncio.create_task(turn("other", "X", 0.01)))
        await asyncio.sleep(0.02)
        assert locks.waiting_or_running("u") == 3
        await asyncio.gather(*tasks)
        return order, len(locks)

    order, left = asyncio.run(run())
    assert left == 0
    # X ran while A held "u"; B and C waited for A, in arrival order.
    assert order.index("end X") < order.index("end A")
    u = [e for e in order if not e.endswith("X")]
    assert u == ["start A", "end A", "start B", "end B", "start C", "end C"]


@pytest.mark.parametrize("how", ["cancelled", "timed_out"])
def test_a_waiter_that_gives_up_holds_nothing(how):
    async def run():
        locks = svc._UserTurnLocks()
        first = await locks.acquire("u")

        async def wait():
            if how == "timed_out":
                async with asyncio.timeout(0.02):
                    await locks.acquire("u")
            else:
                await locks.acquire("u")

        waiter = asyncio.create_task(wait())
        await asyncio.sleep(0.01)
        assert locks.waiting_or_running("u") == 2
        if how == "cancelled":
            waiter.cancel()
        with pytest.raises((asyncio.CancelledError, TimeoutError)):
            await waiter
        assert locks.waiting_or_running("u") == 1
        first.release()
        assert len(locks) == 0
        # The lock is free: the next turn gets it at once.
        again = await asyncio.wait_for(locks.acquire("u"), 0.1)
        again.release()
        return len(locks)

    assert asyncio.run(run()) == 0


def test_hold_kept_until_the_memory_write_ends():
    async def run():
        locks = svc._UserTurnLocks()
        hold = await locks.acquire("u")
        gate = asyncio.Event()
        memory = asyncio.create_task(gate.wait())
        hold.end(memory)
        await asyncio.sleep(0.01)
        still = locks.waiting_or_running("u")
        gate.set()
        await memory
        await asyncio.sleep(0)
        return still, len(locks)

    assert asyncio.run(run()) == (1, 0)


def test_hold_released_after_cap_when_memory_write_hangs(monkeypatch):
    monkeypatch.setattr(svc, "MEMORY_HOLD_S", 0.02)

    async def run():
        locks = svc._UserTurnLocks()
        hold = await locks.acquire("u")
        never = asyncio.create_task(asyncio.Event().wait())
        hold.end(never)
        await asyncio.sleep(0.05)
        left = len(locks)
        never.cancel()  # its done callback releases again: a no-op
        await asyncio.sleep(0)
        return left, len(locks)

    assert asyncio.run(run()) == (0, 0)


def _turn(user="u", text="hi"):
    return svc.Turn(user_id=user, text=text, channel="test")


@pytest.mark.parametrize("where", ["waiting", "running"])
def test_stream_body_cancelled_releases(monkeypatch, where):
    """A body cancelled at shutdown, while it waits for the lock or while it
    holds it, leaves nothing locked."""
    async def agent(user_id, text):
        yield ("stage", "generating")
        await asyncio.Event().wait()  # generation that never ends
        yield "never"

    monkeypatch.setattr(svc, "_stream_agent", agent)
    monkeypatch.setattr(svc, "detect_validation_signals", lambda *a, **k: [])
    monkeypatch.setenv("COACH_GROUNDING_GATE", "0")
    monkeypatch.setenv("COACH_TOPIC_GUARD", "0")
    monkeypatch.delenv("COACH_STREAM_BUDGET_S", raising=False)

    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.01)

    async def run():
        held = None
        if where == "waiting":
            held = await svc._user_turns.acquire("u")
        try:
            resp = await svc.turn_stream(_turn())
            it = resp.body_iterator
            # Reading the second line lets the body past "retrieving was sent":
            # a keep-alive while it waits, the generating line once it runs.
            lines = [await it.__anext__(), await it.__anext__()]
            await asyncio.sleep(0.02)
            assert svc._user_turns.waiting_or_running("u") == (2 if held else 1)
            await it.aclose()  # the client leaves: the body keeps running
            for task in list(svc._turn_tasks):
                task.cancel()  # what loop shutdown does
            while svc._turn_tasks:
                await asyncio.sleep(0.01)
            after_cancel = svc._user_turns.waiting_or_running("u")
        finally:
            if held:
                held.release()
        return lines, after_cancel, len(svc._user_turns)

    lines, after_cancel, left = asyncio.run(run())
    second = "retrieving" if where == "waiting" else "generating"
    assert lines == [svc._stage_line("retrieving"), svc._stage_line(second)]
    assert after_cancel == (1 if where == "waiting" else 0)
    assert left == 0
