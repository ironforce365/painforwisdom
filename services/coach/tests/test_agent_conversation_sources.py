"""What the user said earlier in the conversation is a grounding source for facts about
them (owner decision 2027-01-01), and a doctrine id names the same principle on every
turn of a session.

The turns run the real endpoints, `_chat_with_agent`, `_stream_agent`, prompt, gate and
judge prompt. Fakes: the SDK client (it answers with a given draft and, like the CLI,
keeps the session id it resumes or makes a new one for a fork), the retriever, and the
judge's model call, which answers from its prompt alone. All text is synthetic.
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip("claude_agent_sdk")
pytest.importorskip("fastapi")

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock  # noqa: E402

import agent.retrieval as retrieval  # noqa: E402
import agent.service as svc  # noqa: E402
import eval.grounding.integration as integ  # noqa: E402
import eval.grounding.judge as judge  # noqa: E402
import eval.grounding.rewriter as rewriter  # noqa: E402
from eval import llm  # noqa: E402
from eval.grounding.gate import NOTHING_LEFT  # noqa: E402

QUESTION = "Could you tell me more about that?"
ENDPOINTS = ["/turn", "/turn/stream"]
BRIEF = "Here is today's run.\nDistance: 31 km\nAverage heart rate: 151\nHeat always costs 10 percent of pace."
FACT = "You averaged 151 over those 31 km."
UNSTATED = "You slept 5 hours before it."
GENERAL = "Heat costs 10 percent of pace."
X = "A steady start protects the last hour."
Y = "An easy day stays easy."


def fact(text, cid="c1", cite="M0"):
    return f"[[claim id={cid} type=fact cite={cite}]] {text}"


def general(text, cite, cid="c1"):
    return f"[[claim id={cid} type=conceptual cite={cite}]] {text}"


class _Judge:
    """A claim is grounded by every listed source that holds all its figures, or its
    words when it has none. Careless on purpose: it names a user message for a general
    claim, and its cite when that is not listed. The gate has to reject both."""

    def __init__(self):
        self.calls: list[dict[str, tuple[str, str]]] = []  # {id: (kind, text)} each
        self.calls_all_facts = False  # whatever the label says, as for "Heat costs 10 percent"

    def __call__(self, *, user: str, **_kw) -> str:
        block, rest = user.split("SOURCES:\n", 1)[1].split("\n\nCLAIMS:\n", 1)
        listed = {sid: (kind, json.loads(text)) for sid, kind, text in
                  re.findall(r"^\[([^\]]+)\] \(tier\d,(\w+)[^)]*\) (.+)$", block, re.MULTILINE)}
        self.ages = re.findall(r"^\[M1\d\] \(tier1,earlier_user_message, ([^)]*)\) ", block, re.MULTILINE)
        self.asked = re.findall(r"^\[M0\] \(tier1,user_message(?:, ([^)]*))?\) ", block, re.MULTILINE)
        self.now = re.findall(r"^NOW: (.+) UTC", block, re.MULTILINE)
        self.calls.append(listed)
        verdicts = []
        for cid, label, cites, text in re.findall(
                r'^(\S+) \| label=(\w+) \| cites=(\S+) \| text="(.*)"$', rest, re.MULTILINE):
            figures = re.findall(r"\d+", text) or [text]
            by = [sid for sid, (kind, held) in listed.items() if all(re.search(rf"\b{re.escape(f)}", held) for f in figures)
                  and ("user_message" in kind or sid in cites.split(","))]
            if label == "conceptual":
                by += [c for c in cites.split(",") if c not in listed]
            verdicts.append({"claim_id": cid, "derived_type": "fact" if self.calls_all_facts else label, "grounded": bool(by),
                             "grounded_by": by, "contradicts": False, "rationale": ""})
        return json.dumps({"verdicts": verdicts})


class _Retriever:
    texts: list[str] = []

    def retrieve(self, _query):
        return [SimpleNamespace(metadata={"slug": f"s{n}"}, score=1.0, get_content=lambda t=t: t)
                for n, t in enumerate(self.texts)]


class _Coach:
    def __init__(self):
        self.judge = _Judge()
        self.doctrine = _Retriever()
        self.draft = ""            # str, or a function of the query
        self.fail = False          # the agent breaks after its first message
        self.out_of_turns = False  # the CLI stops the loop at its max_turns
        self.lost = False          # the CLI does not find the session to resume
        self.renamed = False       # the CLI answers in another session than the resumed one
        self.started = None        # set, and the answer held back, when not None
        self.released = None       # what ends that wait, when not None
        self.queries: list[str] = []
        self.resumed: list[tuple[str | None, bool]] = []
        self.sessions = 0

    def offered(self, turn=-1) -> dict[str, str]:
        """{text: id} of the doctrine block the coach read."""
        return {t: i for i, t in re.findall(r"^\[(D\d+)\] (.+)$", self.queries[turn], re.MULTILINE)}

    def user_sources(self, call=-1) -> list[tuple[str, str]]:
        """(kind, text) of the user's messages in a judge call, as listed."""
        return [v for v in self.judge.calls[call].values() if "user_message" in v[0]]


@pytest.fixture
def coach(monkeypatch, tmp_path):
    for name in ("COACH_INBOX_ROOT", "COACH_GROUNDING_CORPUS_DIR", "COACH_VALIDATIONS_DIR"):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_DEBUG", "0")
    monkeypatch.delenv("COACH_TOPIC_GUARD", raising=False)
    c = _Coach()

    class Client:
        def __init__(self, options):
            self._options = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def query(self, query):
            c.queries.append(query)
            c.resumed.append((self._options.resume, self._options.fork_session))

        async def receive_response(self):
            sid = self._options.resume
            if sid and c.lost:  # as the real CLI does (tried with claude-agent-sdk 0.2.202)
                raise RuntimeError(f"No conversation found with session ID: {sid}")
            if sid is None or self._options.fork_session or c.renamed:
                c.sessions += 1
                sid = f"sid-{c.sessions}"
            draft = c.draft(c.queries[-1]) if callable(c.draft) else c.draft
            yield AssistantMessage(content=[TextBlock(text=draft)], model="fake", session_id=sid)
            if c.started is not None:
                c.started.set()
                await (c.released.wait() if c.released else asyncio.sleep(30))
            if c.fail:
                raise RuntimeError("the agent broke")
            yield ResultMessage(subtype="error_max_turns" if c.out_of_turns else "success", duration_ms=0, duration_api_ms=0, is_error=False,
                                num_turns=1, session_id=sid)

    monkeypatch.setattr("claude_agent_sdk.ClaudeSDKClient", Client)
    monkeypatch.setattr(svc, "_sessions", svc.SessionMap())
    monkeypatch.setattr(svc, "_user_messages", {}, raising=False)
    monkeypatch.setattr(svc, "read_user_memory", lambda *a, **kw: ("", ""))
    monkeypatch.setattr(svc, "write_user_memory", lambda *a, **kw: None)
    monkeypatch.setattr(svc, "delete_user_memory", lambda *a, **kw: None)
    monkeypatch.setattr(judge, "call_llm", c.judge)
    monkeypatch.setattr(integ, "demote_to_question", lambda *_a: QUESTION)
    retrieval.set_doctrine_retriever_for_tests(c.doctrine)
    yield c
    retrieval.set_doctrine_retriever_for_tests(None)


async def _post(path, **body):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=svc.app, raise_app_exceptions=False),
                                 base_url="http://coach") as client:
        return await client.post(path, json=body)


def post(path, **body):
    return asyncio.run(_post(path, **body))


def ask(coach, endpoint, text, draft, user="runner", **more) -> str:
    """``sent_at`` in ``more``: the send time the bot passes, a datetime or any other value."""
    coach.draft = draft
    if isinstance(more.get("sent_at"), datetime):
        more["sent_at"] = more["sent_at"].isoformat()
    r = post(endpoint, user_id=user, text=text, channel="test", **more)
    assert r.status_code == 200
    if endpoint == "/turn":
        return r.json()["reply"]
    lines = [json.loads(ln) for ln in r.text.splitlines() if ln.strip()]
    return "".join(ln.get("delta", "") for ln in lines)


def kept(user="runner") -> list[str]:
    return [m.text for m in svc._user_messages.get(user, ())]


def fails(coach, endpoint, text, user="runner"):
    """A turn in which the agent breaks."""
    coach.fail, coach.draft = True, "Good."
    post(endpoint, user_id=user, text=text, channel="test")
    coach.fail = False


def outreach(coach, draft, last="You slept 5 hours, you said.", user="runner"):
    coach.draft = draft
    return post("/outreach", user_id=user, kind="followup", last_coach_text=last)


# ---- facts from earlier messages ---------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_fact_of_turn_1_is_asserted_in_turns_2_and_3(coach, endpoint):
    ask(coach, endpoint, BRIEF, "How did it feel?")
    draft = fact(FACT) + "\n" + fact(UNSTATED, "c2")
    assert ask(coach, endpoint, "Was my heart rate too high?", draft) == f"{FACT}\n{QUESTION}"
    assert ask(coach, endpoint, "And the pace?", draft) == f"{FACT}\n{QUESTION}"
    assert coach.resumed == [(None, False), ("sid-1", False), ("sid-1", False)]
    # Oldest first, each once, the message being answered last and as M0.
    assert coach.user_sources() == [("earlier_user_message", BRIEF),
                                    ("earlier_user_message", "Was my heart rate too high?"),
                                    ("user_message", "And the pace?")]
    assert list(coach.judge.calls[-1]) == ["M11", "M12", "M0"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_general_claim_grounded_only_by_an_earlier_message_is_demoted(coach, endpoint):
    ask(coach, endpoint, BRIEF, "How did it feel?")
    reply = ask(coach, endpoint, "What about hot days?", general(GENERAL, "M0"))
    assert any("10 percent" in text for _, text in coach.user_sources())
    assert reply == QUESTION


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_the_first_turn_has_only_its_own_message(coach, endpoint):
    assert ask(coach, endpoint, BRIEF, fact(FACT)) == FACT
    assert coach.user_sources() == [("user_message", BRIEF)]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_what_the_coach_said_is_no_source(coach, endpoint):
    ask(coach, endpoint, "How was my run?", "Ending on " + UNSTATED)
    assert ask(coach, endpoint, "So what now?", fact(UNSTATED)) == QUESTION
    assert "5 hours" not in str(coach.judge.calls[-1])


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_after_a_reset_nothing_is_kept(coach, endpoint):
    ask(coach, endpoint, BRIEF, "How did it feel?")
    assert post("/reset", user_id="runner").status_code == 200
    assert ask(coach, endpoint, "Was my heart rate too high?", fact(FACT)) == QUESTION
    assert coach.resumed[-1] == (None, False)
    assert coach.user_sources() == [("user_message", "Was my heart rate too high?")]


# ---- a turn that fails -----------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("earlier", [[], ["Ran 8 km on Monday."]], ids=["first", "later"])
def test_the_message_of_a_failed_turn_counts_later(coach, endpoint, earlier):
    for text in earlier:
        ask(coach, endpoint, text, "Good.")
    fails(coach, endpoint, "Sorry, it was 21 km.")
    draft = fact("You ran 21 km.") + "\n" + fact(UNSTATED, "c2")
    assert ask(coach, endpoint, "Was that too much?", draft) == f"You ran 21 km.\n{QUESTION}"
    assert [text for _, text in coach.user_sources()] == [*earlier, "Sorry, it was 21 km.", "Was that too much?"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_retry_takes_the_place_of_the_message_that_failed(coach, endpoint):
    ask(coach, endpoint, "Ran 8 km on Monday.", "Good.")
    for _ in range(3):
        fails(coach, endpoint, BRIEF)
    assert kept() == ["Ran 8 km on Monday.", BRIEF]
    assert ask(coach, endpoint, BRIEF, fact(FACT)) == FACT
    assert [text for _, text in coach.user_sources()] == ["Ran 8 km on Monday.", BRIEF]  # once, as M0
    assert kept() == ["Ran 8 km on Monday.", BRIEF]


def test_the_same_words_on_another_day_are_another_message(coach, monkeypatch):
    start = datetime(2027, 1, 4, 18, tzinfo=timezone.utc)
    for day in (0, 3):
        monkeypatch.setattr(svc, "_now", lambda day=day: start + timedelta(days=day))
        ask(coach, "/turn", "I ran 18 km today.", fact("You ran 18 km."), sent_at=svc._now())
    assert kept() == ["I ran 18 km today."] * 2
    assert coach.judge.ages == ['sent about 3 days ago; its "today" is "3 days ago" now']


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_reset_after_a_failed_first_turn_drops_its_message(coach, endpoint):
    fails(coach, endpoint, BRIEF)
    assert kept() == [BRIEF]
    post("/reset", user_id="runner")
    assert not svc._user_messages
    assert ask(coach, endpoint, "Was it too high?", fact(FACT)) == QUESTION


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("how", ["answers", "breaks"])
def test_a_reset_during_a_turn_drops_its_message(coach, monkeypatch, endpoint, how):
    async def run(reset_wait=None):
        if reset_wait is not None:
            monkeypatch.setattr(svc, "RESET_WAIT_S", reset_wait)
        coach.draft, coach.started = fact(FACT), asyncio.Event()
        coach.fail = how == "breaks"
        running = asyncio.create_task(_post(endpoint, user_id="runner", text=BRIEF, channel="test"))
        await coach.started.wait()
        assert kept() == [BRIEF]
        r = await _post("/reset", user_id="runner")
        assert r.json()["pending"] is True
        if reset_wait is not None:  # it gives up its wait and resets in mid-turn
            await asyncio.sleep(reset_wait + 0.2)
            assert not svc._user_messages
        coach.released.set()
        await running
        await asyncio.sleep(0.1)
        assert not svc._user_messages

    coach.released = asyncio.Event()
    asyncio.run(run())
    coach.released = asyncio.Event()
    asyncio.run(run(reset_wait=0.2))


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_turn_that_gives_up_its_wait_keeps_its_message(coach, monkeypatch, endpoint):
    monkeypatch.setattr(svc, "_lock_wait_s", lambda: 0.2)

    async def run():
        hold = await svc._user_turns.acquire("runner")
        try:
            await _post(endpoint, user_id="runner", text="Sorry, it was 21 km.", channel="test")
        finally:
            hold.release()

    asyncio.run(run())
    assert not coach.queries
    assert ask(coach, endpoint, "Too much?", fact("You ran 21 km.")) == "You ran 21 km."


@pytest.mark.parametrize("gives_up", ["wait_over", "client_gone"])
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_correction_that_gives_up_its_wait_is_newer_than_the_message_still_waiting(
        coach, monkeypatch, endpoint, gives_up):
    """It is kept first, and was sent last."""
    wait = [30.0]
    monkeypatch.setattr(svc, "_lock_wait_s", lambda: wait[0])
    acquire = svc._acquire_unless_gone

    async def gone(*_a, **_kw):
        return svc._GONE

    async def run():
        hold = await svc._user_turns.acquire("runner")
        try:
            coach.draft = fact("You ran 18 km.")
            older = asyncio.create_task(_post(endpoint, user_id="runner", text="I ran 18 km.", channel="test",
                                              sent_at=(svc._now() - timedelta(seconds=40)).isoformat()))
            await asyncio.sleep(0.2)
            if gives_up == "wait_over":
                wait[0] = 0.1
            else:
                monkeypatch.setattr(svc, "_acquire_unless_gone", gone)
            await _post("/turn/stream" if gives_up == "client_gone" else endpoint,
                        user_id="runner", text="Sorry, it was 21 km.", channel="test",
                        sent_at=(svc._now() - timedelta(seconds=10)).isoformat())
            monkeypatch.setattr(svc, "_acquire_unless_gone", acquire)
        finally:
            hold.release()
        await older

    asyncio.run(run())
    assert len(coach.queries) == 1
    assert coach.judge.ages == ["sent AFTER the user_message; its time words may be repeated as written"]
    assert kept() == ["I ran 18 km.", "Sorry, it was 21 km."]
    ask(coach, endpoint, "Too much?", fact("You ran 21 km."))
    assert [text for _, text in coach.user_sources()] == ["I ran 18 km.", "Sorry, it was 21 km.", "Too much?"]


def test_the_order_and_a_repeat_follow_the_time_of_arrival_without_a_send_time(coach):
    at = datetime(2027, 1, 4, 18, tzinfo=timezone.utc)

    def take(text, minute):
        return [m.text for m in svc._take_message("runner", svc._UserMessage(text, at + timedelta(minutes=minute)))]

    assert take("It was 21 km.", 2) == []
    assert take("I ran 18 km.", 1) == ["It was 21 km."]
    assert take("Too much?", 3) == ["I ran 18 km.", "It was 21 km."]
    assert take("Too much?", 0) == ["I ran 18 km.", "It was 21 km."]  # its first copy, answered last
    assert kept() == ["I ran 18 km.", "It was 21 km.", "Too much?"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_failed_turn_of_one_user_never_reaches_another(coach, endpoint):
    fails(coach, endpoint, BRIEF, user="a")
    assert ask(coach, endpoint, "And now?", fact(FACT), user="b") == QUESTION
    assert [text for _, text in coach.user_sources()] == ["And now?"]


def test_a_crisis_message_is_not_kept(coach):
    for endpoint in ENDPOINTS:
        post(endpoint, user_id="runner", text="I want to kill myself", channel="test")
    assert not svc._user_messages and not coach.queries


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_an_outreach_cancelled_before_any_session_keeps_what_failed(coach, endpoint):
    fails(coach, endpoint, "Sorry, it was 21 km.")
    svc._sessions.reset("runner")  # as when the agent broke before it had a session

    async def run():
        coach.draft, coach.started = "Still there?", asyncio.Event()
        running = asyncio.create_task(_post("/outreach", user_id="runner", kind="reengage"))
        await coach.started.wait()
        coach.draft, coach.started = fact("You ran 21 km."), None
        r = await _post(endpoint, user_id="runner", text="Too much?", channel="test")
        return (await running).status_code, r.text

    status, text = asyncio.run(run())
    assert status == 409 and "You ran 21 km." in text
    assert coach.resumed[-1] == (None, False)


# ---- the age of a message ----------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_the_judge_reads_the_age_of_each_earlier_message(coach, monkeypatch, endpoint):
    start = datetime(2027, 1, 4, 18, tzinfo=timezone.utc)
    for hours, text in ((0, "I ran 18 km today."), (48, "Easy day."), (71, "Short one."), (72, "What next?")):
        monkeypatch.setattr(svc, "_now", lambda h=hours: start + timedelta(hours=h))
        ask(coach, endpoint, text, fact("You ran 18 km."), sent_at=svc._now())
    assert coach.judge.ages == [
        'sent about 3 days ago; its "today" is "3 days ago" now', 'sent 24 h ago; its "today" is "yesterday" now',
        "sent 1 h ago; its time words may be repeated as written"]
    assert coach.judge.now == ["Thursday 2027-01-07 18:00"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_message_without_a_send_time_is_as_old_as_its_arrival_not_as_its_turn(coach, monkeypatch, endpoint):
    arrived = datetime(2027, 1, 4, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(svc, "_now", lambda: arrived)

    async def run():
        hold = await svc._user_turns.acquire("runner")
        waiting = asyncio.create_task(_post(endpoint, user_id="runner", text=BRIEF, channel="test"))
        await asyncio.sleep(0.2)
        monkeypatch.setattr(svc, "_now", lambda: arrived + timedelta(hours=7))
        hold.release()
        await waiting

    asyncio.run(run())
    assert [(m.received, m.sent) for m in svc._user_messages["runner"]] == [(arrived, None)]


# A message is sent, comes in and is answered: with the bot down, hours lie between.

NIGHT = datetime(2027, 1, 6, 22, tzinfo=timezone.utc)
MORNING = NIGHT + timedelta(hours=10)  # 08:00
MINUTES, NO_DAY = timedelta(minutes=1), "its day is not certain, no time word of it holds now"
SITTING = "its time words may be repeated as written"
RAN = "I ran 18 km today."


@pytest.fixture
def clock(monkeypatch):
    def set_to(at):
        monkeypatch.setattr(svc, "_now", lambda: at)

    return set_to


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_message_delivered_after_a_downtime_has_its_true_age_now_and_later(coach, clock, endpoint):
    clock(MORNING)
    ask(coach, endpoint, RAN, fact("You ran 18 km."), sent_at=NIGHT)
    # Also on a first turn: nothing else would tell the judge that "today" is over.
    assert (coach.judge.ages, coach.judge.asked) == ([], [f"sent 10 h ago; {NO_DAY}"])
    assert coach.judge.now == ["Thursday 2027-01-07 08:00"]
    clock(MORNING + 5 * MINUTES)
    ask(coach, endpoint, "Too much?", fact("You ran 18 km."), sent_at=MORNING + 5 * MINUTES)
    assert (coach.judge.ages, coach.judge.asked) == ([f"sent 10 h ago; {NO_DAY}"], [""])


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_two_old_messages_delivered_together_are_both_old(coach, clock, endpoint):
    clock(MORNING)
    ask(coach, endpoint, RAN, fact("You ran 18 km."), sent_at=NIGHT - 120 * MINUTES)
    ask(coach, endpoint, "Too much?", fact("You ran 18 km."), sent_at=NIGHT - 30 * MINUTES)
    assert coach.judge.ages == [f"sent 12 h ago; {NO_DAY}"]  # not the 1.5 hours between them
    assert coach.judge.asked == [f"sent 10 h ago; {NO_DAY}"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_messages_delivered_out_of_order_keep_the_order_they_were_sent_in(coach, clock, endpoint):
    clock(MORNING)
    ask(coach, endpoint, "Sorry, it was 21 km.", "Good.", sent_at=NIGHT + 30 * MINUTES)
    clock(MORNING + MINUTES)
    ask(coach, endpoint, RAN, fact("You ran 18 km."), sent_at=NIGHT)
    assert coach.judge.ages == [f"sent AFTER the user_message; {NO_DAY}"]
    clock(MORNING + 2 * MINUTES)
    ask(coach, endpoint, "Too much?", fact("You ran 21 km."), sent_at=MORNING + 2 * MINUTES)
    assert [text for _, text in coach.user_sources()] == [RAN, "Sorry, it was 21 km.", "Too much?"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_the_age_counts_to_the_answer_not_to_the_arrival(coach, clock, endpoint):
    clock(NIGHT)

    def slow(_query):
        clock(NIGHT + 180 * MINUTES)
        return fact("You ran 18 km.")

    ask(coach, endpoint, RAN, slow, sent_at=NIGHT)
    assert coach.judge.asked == [f"sent 3 h ago; {NO_DAY}"]


@pytest.mark.parametrize("sent, later, age", [
    (True, 30, f"sent minutes ago; {SITTING}"),
    (False, 30, f"received minutes ago, sent at an unknown time; {NO_DAY}"),
    (True, 24 * 60, 'sent 24 h ago; its "today" is "yesterday" now'),
    (False, 24 * 60, f"received 24 h ago, sent at an unknown time; {NO_DAY}"),
], ids=["sent_30_min", "arrived_30_min", "sent_24_h", "arrived_24_h"])
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_only_a_send_time_says_anything_of_a_day(coach, clock, endpoint, sent, later, age):
    clock(NIGHT)
    ask(coach, endpoint, RAN, "Good.", **({"sent_at": NIGHT} if sent else {}))
    clock(NIGHT + later * MINUTES)
    reply = ask(coach, endpoint, "Too much?", fact("You ran 18 km."), sent_at=NIGHT + later * MINUTES)
    assert coach.judge.ages == [age]
    assert reply == "You ran 18 km."  # the fact without its day word stays usable


@pytest.mark.parametrize("value, sent", [
    # Telegram's clock may run ahead of ours: this is now.
    ((NIGHT + timedelta(seconds=20)).isoformat(), NIGHT),
    ((NIGHT + 2 * MINUTES).isoformat(), NIGHT),
    ((NIGHT + timedelta(seconds=121)).isoformat(), None),
    ((NIGHT + 60 * MINUTES).isoformat(), None),
    ((NIGHT - timedelta(hours=48)).isoformat(), NIGHT - timedelta(hours=48)),
    ((NIGHT - timedelta(hours=48, seconds=1)).isoformat(), None),
    ("2019-01-06T22:00:00+00:00", None),
    ("2027-01-06T23:00:00+02:00", NIGHT - 60 * MINUTES), ("2027-01-06T21:00:00Z", NIGHT - 60 * MINUTES),
    ("2027-01-06T22:00:00", None), ("2027-01-06", None),  # no zone
    ("0001-01-01T00:00:00+14:00", None), ("9999-12-31T23:59:59-14:00", None),  # no such time in UTC
    ("yesterday", None), ("", None), (1799272800, None), (True, None), (["2027-01-06T22:00:00Z"], None), ({}, None),
    (None, None),
])
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_send_time_that_cannot_be_is_no_send_time_and_fails_no_turn(coach, clock, endpoint, value, sent):
    clock(NIGHT)
    assert ask(coach, endpoint, RAN, fact("You ran 18 km."), sent_at=value) == "You ran 18 km."
    (message,) = svc._user_messages["runner"]
    assert (message.sent, message.received) == (sent, NIGHT)
    if sent is None:  # its words stand while it is answered, and never after that
        assert coach.judge.asked == [""]
        ask(coach, endpoint, "Too much?", fact("You ran 18 km."), sent_at=NIGHT)
        assert coach.judge.ages == [f"received minutes ago, sent at an unknown time; {NO_DAY}"]


@pytest.mark.parametrize("late", [timedelta(0), timedelta(hours=9)], ids=["bot_busy", "bot_down"])
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_an_edit_does_not_overrule_the_correction_sent_after_it(coach, clock, endpoint, late):
    """The bot hands over one message at a time and gives an edit no send time: it comes in
    after the next message was sent, and is still the older one."""
    def turn(text, arrives, draft="Good.", **more):
        clock(NIGHT + late + timedelta(seconds=arrives))
        return ask(coach, endpoint, text, draft, **more)

    turn("I ran 18 km.", 1, sent_at=NIGHT)
    turn("I ran 19 km.", 60)
    turn("Sorry, it was 21 km.", 120, fact("You ran 21 km."), sent_at=NIGHT + timedelta(seconds=15))
    assert len(coach.judge.ages) == 2 and not any("AFTER" in age for age in coach.judge.ages)
    turn("Too much?", 180, fact("You ran 21 km."), sent_at=NIGHT + late + timedelta(seconds=175))
    assert [text for _, text in coach.user_sources()] == [
        "I ran 18 km.", "I ran 19 km.", "Sorry, it was 21 km.", "Too much?"]


def test_the_order_of_messages_with_and_without_a_send_time(coach):
    def at(s):
        return None if s is None else NIGHT + timedelta(seconds=s)

    def take(text, received, sent=None):
        others = svc._take_message("runner", svc._UserMessage(text, at(received), at(sent)))
        return [m.text for m in others], kept()

    take("a", 1, 0)
    take("edit", 60)
    take("edit 2", 70)
    assert take("b", 120, 15) == (["a", "edit", "edit 2"], ["a", "edit", "edit 2", "b"])
    # Its turn gave up, so it is kept before the message that came in before it.
    take("gave up", 200)
    assert take("waited", 190, 30) == (["a", "edit", "edit 2", "b", "gave up"],
                                       ["a", "edit", "edit 2", "b", "waited", "gave up"])
    # No order fits all three here: "b" came in before "gave up", that before "late", and "late"
    # was sent before "b". A message without a send time stays before all that came in after it.
    assert take("late", 210, 10)[1] == ["a", "edit", "edit 2", "gave up", "late", "b", "waited"]
    # The same text, once with a send time and once without: 20 seconds apart by arrival.
    assert take("gave up", 220, 205)[1] == ["a", "edit", "edit 2", "late", "b", "waited", "gave up"]


def test_a_repeat_is_told_by_the_send_times(coach):
    def take(text, sent):
        svc._take_message("runner", svc._UserMessage(text, MORNING, sent))
        return [(m.text, m.sent) for m in svc._user_messages["runner"]]

    take("Ran 8 km.", NIGHT - 720 * MINUTES)
    # Ten hours apart, delivered together: two runs, not one message sent again.
    assert take("Ran 8 km.", NIGHT - 120 * MINUTES) == [("Ran 8 km.", NIGHT - 720 * MINUTES), ("Ran 8 km.", NIGHT - 120 * MINUTES)]
    assert take("Ran 8 km.", NIGHT) == [("Ran 8 km.", NIGHT - 720 * MINUTES), ("Ran 8 km.", NIGHT)]
    # Again, without a send time: the newer copy counts, so no day is known of it.
    assert take("Too much?", MORNING - 5 * MINUTES)[-1] == ("Too much?", MORNING - 5 * MINUTES)
    assert take("Too much?", None)[2:] == [("Too much?", None)]


def test_a_repeat_without_a_send_time_is_told_by_the_arrivals(coach):
    for received, sent in ((MORNING, NIGHT), (MORNING + MINUTES, None)):
        svc._take_message("runner", svc._UserMessage("Ran 8 km.", received, sent))
    assert [m.sent for m in svc._user_messages["runner"]] == [None]  # one minute, not ten hours


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_an_old_message_that_gives_up_its_wait_keeps_its_send_time(coach, clock, monkeypatch, endpoint):
    monkeypatch.setattr(svc, "_lock_wait_s", lambda: 0.2)
    clock(MORNING)

    async def run():
        hold = await svc._user_turns.acquire("runner")
        try:
            await _post(endpoint, user_id="runner", text=RAN, channel="test", sent_at=NIGHT.isoformat())
        finally:
            hold.release()

    asyncio.run(run())
    ask(coach, endpoint, "Too much?", fact("You ran 18 km."), sent_at=MORNING)
    assert coach.judge.ages == [f"sent 10 h ago; {NO_DAY}"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_new_session_keeps_the_message_it_was_made_with_also_when_that_is_the_oldest(coach, clock, endpoint):
    clock(MORNING)
    ask(coach, endpoint, "Sorry, it was 21 km.", "Good.", sent_at=NIGHT + 30 * MINUTES)
    coach.renamed = True
    clock(MORNING + MINUTES)
    ask(coach, endpoint, RAN, "Good.", sent_at=NIGHT)
    assert kept() == [RAN]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("earlier", [[], ["Ran 8 km on Monday."]], ids=["first", "later"])
@pytest.mark.parametrize("draft, out_of_turns", [("API Error: Unable to connect to API", False), ("", True)],
                         ids=["api_error", "max_turns_no_text"])
def test_a_turn_that_fails_after_the_agent_ended_normally_keeps_its_message(
        coach, endpoint, earlier, draft, out_of_turns):
    for text in earlier:
        ask(coach, endpoint, text, "Good.")
    coach.out_of_turns = out_of_turns
    assert ask(coach, endpoint, BRIEF, draft) in (svc.conn_trouble_reply(None), "")
    assert kept() == [*earlier, BRIEF]
    coach.out_of_turns = False
    # Sent again, as the canned reply asks: listed once, as the current message.
    assert ask(coach, endpoint, BRIEF, fact(FACT)) == FACT
    assert [text for _, text in coach.user_sources()] == [*earlier, BRIEF]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_max_turns_stop_with_text_is_a_turn_and_is_kept(coach, endpoint):
    coach.out_of_turns = True
    assert ask(coach, endpoint, BRIEF, fact(FACT)) == FACT
    assert kept() == [BRIEF]


def test_a_turn_over_its_budget_keeps_its_message(coach, monkeypatch):
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "0.2")

    async def run():
        coach.started = asyncio.Event()
        for endpoint in ENDPOINTS:
            await _post(endpoint, user_id="runner", text=BRIEF, channel="test")

    asyncio.run(run())
    assert len(coach.queries) == 2
    assert kept() == [BRIEF]  # sent twice, once to each endpoint


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_session_the_cli_lost_keeps_failing_until_a_reset(coach, endpoint):
    """Nothing drops a lost session: its id and the user's messages stay, and no answer
    is given on them. The reset drops both."""
    ask(coach, endpoint, BRIEF, "How did it feel?")
    coach.lost, coach.draft = True, fact(FACT)
    judged = len(coach.judge.calls)
    for text in ("Was it too hot?", "Was it too hot?"):
        post(endpoint, user_id="runner", text=text, channel="test")
    assert svc._sessions.get("runner") == "sid-1" and kept() == [BRIEF, "Was it too hot?"]
    assert len(coach.judge.calls) == judged
    post("/reset", user_id="runner")
    assert ask(coach, endpoint, "Was it too hot?", fact(FACT)) == QUESTION


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_messages_do_not_carry_over_to_another_session(coach, endpoint):
    ask(coach, endpoint, BRIEF, "How did it feel?")
    coach.renamed = True
    ask(coach, endpoint, "New start.", "Hi.")
    coach.renamed = False
    assert ask(coach, endpoint, "Next.", fact(FACT)) == QUESTION
    assert [text for _, text in coach.user_sources()] == ["New start.", "Next."]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_two_users_never_see_each_other(coach, endpoint):
    ask(coach, endpoint, BRIEF, "How did it feel?", user="a")
    ask(coach, endpoint, "Hello.", "Hi.", user="b")
    assert ask(coach, endpoint, "And now?", fact(FACT), user="b") == QUESTION
    assert [text for _, text in coach.user_sources()] == ["Hello.", "And now?"]
    assert ask(coach, endpoint, "And now?", fact(FACT), user="a") == FACT


def test_nothing_is_kept_with_the_gate_off(coach, monkeypatch):
    monkeypatch.delenv("COACH_GROUNDING_GATE")
    monkeypatch.setattr(svc, "retrieve_for_turn_rich", lambda text: ("", [], {}))
    ask(coach, "/turn", BRIEF, "How did it feel?")
    ask(coach, "/turn/stream", BRIEF, "How did it feel?")
    assert svc._sessions.get("runner") and not svc._user_messages
    assert svc._slugs_to_sources([], "now", [svc._UserMessage("before", svc._now())]) == []


# ---- a rewrite that fails ------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("how", ["raises", "times_out", "returns_nothing"])
def test_a_failed_rewrite_releases_no_demoted_claim(coach, monkeypatch, endpoint, how):
    """The user said the general thing, the judge calls it their fact, the double rule
    demotes it, and its rewrite fails. Everything else stays gated."""
    def model_call(cmd, **kw):
        if how == "times_out":
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return SimpleNamespace(returncode=int(how == "raises"), stderr="", stdout='{"result": ""}')

    monkeypatch.setattr(llm.subprocess, "run", model_call)
    monkeypatch.setattr(integ, "demote_to_question", rewriter.demote_to_question)
    ask(coach, endpoint, BRIEF, "How did it feel?")
    coach.judge.calls_all_facts = True
    draft = "\n".join([fact(FACT), general(GENERAL, "M0", "c2"), fact(UNSTATED, "c3"), "Keep it easy."])
    assert ask(coach, endpoint, "What about hot days?", draft) == f"{FACT}\nKeep it easy."
    assert ask(coach, endpoint, "And then?", general(GENERAL, "M0")) == NOTHING_LEFT


@pytest.mark.parametrize("endpoint", [*ENDPOINTS, "/outreach"])
@pytest.mark.parametrize("how", ["times_out", "raises", "returns_nothing"])
def test_a_judge_that_fails_releases_no_claim(coach, monkeypatch, endpoint, how):
    """True or not, no tagged claim goes out without a verdict. The user gets the rest."""
    def model_call(cmd, **kw):
        if how == "times_out":
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return SimpleNamespace(returncode=int(how == "raises"), stderr="", stdout='{"result": ""}')

    def send(draft):
        if endpoint == "/outreach":
            return outreach(coach, draft).json()["reply"]
        return ask(coach, endpoint, "What about hot days?", draft)

    ask(coach, "/turn", BRIEF, "How did it feel?")
    monkeypatch.setattr(llm.subprocess, "run", model_call)
    monkeypatch.setattr(judge, "call_llm", llm.call_llm)
    assert send("\n".join(["Good question.", fact(FACT), fact(UNSTATED, "c2"), "Keep it easy."])) == (
        "Good question.\nKeep it easy.")
    assert send(fact(FACT)) == NOTHING_LEFT


# ---- outreach ------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("first", ["turn", "outreach"])
def test_an_outreach_neither_adds_nor_loses_a_message(coach, endpoint, first):
    if first == "outreach":  # it makes the user's session
        assert outreach(coach, fact(UNSTATED)).json()["reply"] == QUESTION
    ask(coach, endpoint, BRIEF, "How did it feel?")
    # It has no source of the user's words, as before: neither their fact nor the
    # coach's line its directive quotes is asserted.
    r = outreach(coach, fact(FACT) + "\n" + fact(UNSTATED, "c2"))
    assert r.json()["reply"] == f"{QUESTION}\n{QUESTION}"
    assert coach.judge.calls[-1] == {}
    assert coach.resumed[-1][1] is True  # it forked the session
    fork = svc._sessions.get("runner")
    draft = fact(FACT) + "\n" + fact(UNSTATED, "c2")
    assert ask(coach, endpoint, "Was it too high?", draft) == f"{FACT}\n{QUESTION}"
    assert coach.resumed[-1] == (fork, False)
    assert [text for _, text in coach.user_sources()] == [BRIEF, "Was it too high?"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_cancelled_outreach_changes_nothing(coach, endpoint):
    ask(coach, endpoint, BRIEF, "How did it feel?")
    session = svc._sessions.get("runner")

    async def run():
        coach.draft, coach.started = "Still there?", asyncio.Event()
        running = asyncio.create_task(_post("/outreach", user_id="runner", kind="reengage"))
        await coach.started.wait()
        coach.draft, coach.started = fact(FACT), None
        r = await _post(endpoint, user_id="runner", text="Was it too high?", channel="test")
        return (await running).status_code, r.text

    status, text = asyncio.run(run())
    assert status == 409
    assert FACT in text and QUESTION not in text
    assert coach.resumed[-1] == (session, False)
    assert [text for _, text in coach.user_sources()] == [BRIEF, "Was it too high?"]


@pytest.mark.parametrize("judge_ok", [True, False], ids=["judged", "judge_fails"])
@pytest.mark.parametrize("endpoint", ENDPOINTS + ["/outreach"])
@pytest.mark.parametrize("draft", [
    "Good work.\n\n[[claim id=c1 type=fact\ncite=M0]] You ran 99 km.",
    "Good work.\n\n[[claim id=c1 type=fact cite=M0]]\nYou ran 99 km.",
    "Good work.\n\nYou ran 99 km.\n[[claim id=c1 type=fact cite=M0]]",
])
def test_a_claim_whose_tag_is_not_on_its_line_is_still_checked(coach, monkeypatch, endpoint, judge_ok, draft):
    if not judge_ok:
        monkeypatch.setattr(judge, "call_llm", lambda **_kw: "no verdicts")
    out = outreach(coach, draft).json()["reply"] if endpoint == "/outreach" else ask(coach, endpoint, "And?", draft)
    assert sorted(out.split("\n")) == (sorted(["Good work.", QUESTION]) if judge_ok else ["Good work."])


# ---- what is held in memory -----------------------------------------------------


def test_what_is_kept_per_user_is_bounded(coach):
    for n in range(30):
        ask(coach, "/turn", f"{n} " + "\x01" * 20_000, "Good.")
    texts = kept()
    assert len(texts) == judge.EARLIER_MESSAGES_MAX + 1 == 21
    assert texts[0].startswith("9 ") and texts[-1].startswith("29 ")
    assert all("characters omitted" in text for text in texts)
    assert sum(len(json.dumps(text)) for text in texts) <= 21 * 6000


def test_a_brief_of_an_earlier_turn_arrives_whole_after_many_short_messages(coach):
    brief = BRIEF + "\n" + "Lap 1: pace 5:52 /km, heart rate 138\n" * 108
    assert 4000 < len(brief) < 4200
    ask(coach, "/turn", brief, "Good.")
    for n in range(10):
        ask(coach, "/turn", f"Question {n}: " + "what about the climb? " * 8, fact(FACT))
    assert coach.user_sources()[0] == ("earlier_user_message", brief)


# ---- doctrine ids ----------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_principle_keeps_its_id_at_another_rank(coach, endpoint):
    coach.doctrine.texts = [X, Y]
    ask(coach, endpoint, "How do I pace it?", "Slowly.")
    first = coach.offered()
    coach.doctrine.texts = [Y, X]
    reply = ask(coach, endpoint, "Why?", general(X, first[X]))
    assert list(coach.offered()) == [Y, X]  # the order is the retriever's
    assert reply == X


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_an_id_of_an_earlier_turn_that_is_not_offered_now_is_rejected(coach, endpoint):
    coach.doctrine.texts = [X, Y]
    ask(coach, endpoint, "How do I pace it?", "Slowly.")
    first = coach.offered()
    coach.doctrine.texts = [Y]
    reply = ask(coach, endpoint, "Why?", general(X, first[X]))
    assert first[X] not in coach.judge.calls[-1]
    assert reply == QUESTION
