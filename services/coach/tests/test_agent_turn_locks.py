"""Per-user turn locks (`agent.service._UserTurnLocks`): one turn of a user at a
time, in arrival order; a turn that waits, times out, is cancelled or fails
holds nothing afterwards; a user's entry is dropped once no turn holds or waits
for it. The uvicorn-level behaviour is in test_agent_turn_serialization.py."""
from __future__ import annotations

import asyncio
import threading
import time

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


def test_memory_writes_of_a_user_run_in_order(monkeypatch):
    """The lock no longer covers the memory write, so a user's writes are
    chained: a second write starts only once the first has ended. Writes of
    different users do not wait on each other; the map is empty afterwards."""
    log = []
    lock = threading.Lock()

    def write(user_id, text):
        with lock:
            log.append(("start", text))
        time.sleep({"A1": 0.1}.get(text, 0.0))
        with lock:
            log.append(("end", text))

    monkeypatch.setattr(svc, "write_user_memory", write)

    async def run():
        first = svc._start_memory_write("u", "A1")
        second = svc._start_memory_write("u", "A2")
        other = svc._start_memory_write("v", "B1")
        assert svc._memory_writes["u"] is second
        await asyncio.gather(first, second, other)
        await asyncio.sleep(0)
        return len(svc._memory_writes)

    assert asyncio.run(run()) == 0
    assert log.index(("end", "A1")) < log.index(("start", "A2"))
    assert log.index(("end", "B1")) < log.index(("end", "A1"))  # v did not wait for u


def test_memory_write_waits_for_a_hung_previous_one_at_most_the_cap(monkeypatch):
    monkeypatch.setattr(svc, "MEMORY_CHAIN_WAIT_S", 0.05)
    written = []
    monkeypatch.setattr(svc, "write_user_memory", lambda u, t: written.append(t))

    async def run():
        hung = asyncio.create_task(asyncio.Event().wait())
        svc._memory_writes["u"] = hung
        try:
            await asyncio.wait_for(svc._start_memory_write("u", "next"), 1.0)
        finally:
            hung.cancel()
            svc._memory_writes.clear()

    asyncio.run(run())
    assert written == ["next"]


def test_waiter_whose_reader_leaves_holds_nothing():
    """A stream turn waiting for the lock whose reader leaves gets ``_GONE``
    and leaves the queue; the next turn gets the lock right after the first."""
    async def run():
        first = await svc._user_turns.acquire("u")
        ch = svc._LineChannel()
        loop = asyncio.get_running_loop()
        waiter = asyncio.create_task(svc._acquire_unless_gone("u", ch, loop.time() + 5))
        await asyncio.sleep(0.01)
        queued = svc._user_turns.waiting_or_running("u")
        ch.drop_reader()
        got = await waiter
        after_leave = svc._user_turns.waiting_or_running("u")
        first.release()
        nxt = await asyncio.wait_for(svc._user_turns.acquire("u"), 0.1)
        nxt.release()
        return queued, got is svc._GONE, after_leave, len(svc._user_turns)

    assert asyncio.run(run()) == (2, True, 1, 0)


def test_hold_won_as_the_reader_leaves_is_given_back():
    """Lock free, but the reader has already left: the turn never starts and
    the lock is free again."""
    async def run():
        ch = svc._LineChannel()
        ch.drop_reader()
        loop = asyncio.get_running_loop()
        got = await svc._acquire_unless_gone("u", ch, loop.time() + 5)
        await asyncio.sleep(0)
        return got is svc._GONE, len(svc._user_turns)

    assert asyncio.run(run()) == (True, 0)


def test_waiter_past_its_deadline_gets_none():
    async def run():
        first = await svc._user_turns.acquire("u")
        ch = svc._LineChannel()
        loop = asyncio.get_running_loop()
        got = await svc._acquire_unless_gone("u", ch, loop.time() + 0.02)
        await asyncio.sleep(0)
        left = svc._user_turns.waiting_or_running("u")
        first.release()
        return got, left, len(svc._user_turns)

    assert asyncio.run(run()) == (None, 1, 0)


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
