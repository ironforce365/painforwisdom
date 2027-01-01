"""One set of doctrine source ids: what the coach is offered in its turn prompt is
what the gate lists and what the judge reads.

The turns run the real `_compose_turn_prompt`, retrieval formatting, `_slugs_to_sources`,
gate and judge prompt. Fakes: the retriever, the agent's draft, and the judge's model
call, which answers from the prompt it is given. All text is synthetic.
"""
from __future__ import annotations

import asyncio
import json
import re

import pytest

pytest.importorskip("claude_agent_sdk")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

import agent.retrieval as retrieval  # noqa: E402
import agent.service as svc  # noqa: E402
import eval.grounding.integration as integ  # noqa: E402
import eval.grounding.judge as judge  # noqa: E402
from eval.grounding.gate import _SOURCE_ID_RE  # noqa: E402
from eval.grounding.types import KIND_DOCTRINE  # noqa: E402

QUESTION = "Could you tell me more about that?"


def _principle(n: int) -> str:
    return f"Principle number {n}: a steady start protects the last {n}0 minutes."


class _Node:
    def __init__(self, n: int, text: str):
        self.metadata = {"slug": f"synthetic-{n}"}
        self.score = 1.0
        self._text = text

    def get_content(self) -> str:
        return self._text


class _Retriever:
    def __init__(self, texts: list[str]):
        self._texts = texts

    def retrieve(self, _query: str) -> list[_Node]:
        return [_Node(n, t) for n, t in enumerate(self._texts, 1)]


@pytest.fixture
def doctrine(monkeypatch):
    """``doctrine(texts)``: gate on, this doctrine retrieved, nothing remembered."""
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setattr(svc, "read_user_memory", lambda user_id, text, **kw: ("", ""))
    yield lambda texts: retrieval.set_doctrine_retriever_for_tests(_Retriever(texts))
    retrieval.set_doctrine_retriever_for_tests(None)


def _offered(query: str) -> dict[str, str]:
    """``{id: text}`` as the coach reads them in the `<doctrine>` block."""
    block = re.search(r"<doctrine>\n(.*)\n</doctrine>", query, re.DOTALL).group(1)
    return dict(re.findall(r"^\[([^\]]+)\] (.+)$", block, re.MULTILINE))


def _compose(user_text: str = "How do I pace it?") -> tuple[dict, dict]:
    """(offered, listed) of one turn, each ``{id: text}``, doctrine only."""
    async def run():
        query, slugs = await svc._compose_turn_prompt("new-user", user_text)
        return query, svc._slugs_to_sources(slugs, user_text)

    query, sources = asyncio.run(run())
    return _offered(query), {s.id: s.text for s in sources if s.kind == KIND_DOCTRINE}


@pytest.mark.parametrize("count", [1, 2, 5])
def test_the_ids_the_coach_is_offered_are_the_ids_the_gate_lists(doctrine, count):
    doctrine([_principle(n) for n in range(1, count + 1)])
    offered, listed = _compose()
    print(f"principles={count} offered={list(offered)} listed={list(listed)}")
    assert len(offered) == count
    assert list(offered) == list(listed)
    assert offered == listed


def test_a_blank_result_gets_no_id(doctrine):
    doctrine([_principle(1), " \n", "", _principle(4)])
    offered, listed = _compose()
    assert offered == listed
    assert list(offered.values()) == [_principle(1), _principle(4)]


def _ids(*texts: str) -> dict[str, str]:
    """``{text: id}``"""
    return {text: sid for sid, text in retrieval.doctrine_sources([{"text": t} for t in texts])}


def test_an_id_depends_on_the_text_alone():
    a, b, c = (_principle(n) for n in (1, 2, 3))
    assert _ids(a, b, c) == _ids(c, a, b)  # any rank
    assert _ids(b)[b] == _ids(a, b, c)[b]  # any company
    assert _ids(f" {a}\n")[a] == _ids(a)[a]  # as it is shown
    for sid in _ids(a, b, c).values():
        assert re.fullmatch(r"D[1-9]\d{4}", sid)
        # The gate must know it as a source id, or it could reach the user in a question.
        assert _SOURCE_ID_RE.fullmatch(sid)


def test_two_principles_of_one_turn_never_share_an_id(monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(retrieval, "_doctrine_number", lambda _text: 99_999)
        assert _ids("b", "a", "c") == _ids("c", "b", "a") == {"a": "D99999", "b": "D10000", "c": "D10001"}
    twice = retrieval.doctrine_sources([{"text": "a"}, {"text": "a"}])
    assert [t for _, t in twice] == ["a", "a"] and len(dict(twice)) == 2


@pytest.mark.parametrize("text", ["\ud800", "é\u2028🙂", "x" * 50_000], ids=["surrogate", "script", "long"])
def test_odd_text_gets_an_id(text):
    assert len(_ids(text)) == 1


# ---- whole turns, on every path that hands sources to the gate --------------


class _Judge:
    """The judge's model call. It answers from the prompt alone: a claim is grounded by
    the ids it cites when the text of one of them holds its words. An id that is not
    listed is named too, as a careless judge would: the gate has to reject it."""

    def __init__(self):
        self.prompts: list[str] = []

    def sources(self) -> dict[str, str]:
        block = self.prompts[-1].split("SOURCES:\n", 1)[1].split("\n\nCLAIMS:\n", 1)[0]
        return {sid: json.loads(text)
                for sid, text in re.findall(r"^\[([^\]]+)\] \([^)]*\) (.+)$", block, re.MULTILINE)}

    def __call__(self, *, user: str, **_kw) -> str:
        self.prompts.append(user)
        listed = self.sources()
        claims = re.findall(r'^(\S+) \| label=(\w+) \| cites=(\S+) \| text="(.*)"$', user, re.MULTILINE)
        verdicts = []
        for cid, label, cites, text in claims:
            by = [c for c in cites.split(",") if text in listed.get(c, text)]
            verdicts.append({"claim_id": cid, "derived_type": label, "grounded": bool(by),
                             "grounded_by": by, "contradicts": False, "rationale": ""})
        return json.dumps({"verdicts": verdicts})


@pytest.fixture
def turn(monkeypatch, tmp_path, doctrine):
    """``turn(path, texts, draft)`` -> (reply, what the coach was offered, the judge).
    ``draft`` is a function of the ids the coach was offered."""
    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path / "inbox"))
    monkeypatch.setenv("COACH_GROUNDING_CORPUS_DIR", str(tmp_path / "corpus"))
    monkeypatch.setenv("COACH_VALIDATIONS_DIR", str(tmp_path / "validations"))
    monkeypatch.setenv("COACH_DEBUG", "0")
    monkeypatch.delenv("COACH_TOPIC_GUARD", raising=False)
    monkeypatch.setattr(svc, "write_user_memory", lambda *a, **kw: None)
    monkeypatch.setattr(integ, "demote_to_question", lambda *_a: QUESTION)
    model = _Judge()
    monkeypatch.setattr(judge, "call_llm", model)

    def run(path: str, texts: list[str], draft: str):
        doctrine(texts)
        queries: list[str] = []

        async def chat(user_id, text):
            query, slugs = await svc._compose_turn_prompt(user_id, text)
            queries.append(query)
            return draft(list(_offered(query))), slugs

        async def stream(user_id, text):
            reply, slugs = await chat(user_id, text)
            svc._stream_sources.get().extend(slugs)
            yield reply

        monkeypatch.setattr(svc, "_chat_with_agent", chat)
        monkeypatch.setattr(svc, "_stream_agent", stream)
        body = ({"user_id": "new-user", "kind": "followup", "last_coach_text": "Rest well."}
                if path == "/outreach" else
                {"user_id": "new-user", "text": "How do I pace it?", "channel": "test"})
        r = TestClient(svc.app).post(path, json=body)
        assert r.status_code == 200
        if path == "/turn/stream":
            lines = [json.loads(line) for line in r.text.splitlines() if line.strip()]
            reply = "".join(ln.get("delta", "") for ln in lines)
        else:
            reply = r.json()["reply"]
        assert len(model.prompts) == 1, "the judge ran once: the reply was checked"
        return reply, _offered(queries[0]), model

    return run


PATHS = ["/turn", "/turn/stream", "/outreach"]


@pytest.mark.parametrize("path", PATHS)
def test_a_claim_on_a_late_principle_is_asserted(turn, path):
    """It cites the id the coach read, and its words stand past character 400 of all
    doctrine and of their own principle: the judge used to get neither."""
    claim = "A steady start protects the last hour."
    texts = ["Sleep comes before volume. " * 20, "Easy days stay easy. " * 30 + claim, _principle(3)]
    reply, offered, model = turn(
        path, texts, lambda ids: f"[[claim id=c1 type=conceptual cite={ids[1]}]] {claim}")
    second = list(offered)[1]
    assert claim in offered[second] and offered[second].index(claim) > 400
    assert claim in model.sources()[second]
    assert {k: v for k, v in model.sources().items() if k.startswith("D")} == offered
    assert reply == claim


@pytest.mark.parametrize("path", PATHS)
def test_an_id_that_was_never_offered_is_rejected(turn, path):
    reply, offered, model = turn(path, [_principle(1), _principle(2)],
                                 lambda _ids: f"[[claim id=c1 type=conceptual cite=D2]] {_principle(2)}")
    assert len(offered) == 2 and "D2" not in offered
    assert "cites=D2" in model.prompts[0]
    assert reply == QUESTION
