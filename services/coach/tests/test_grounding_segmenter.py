import pytest

from eval.grounding.gate import without_claims
from eval.grounding.segmenter import parse_draft, segment, strip_claim_tags
from eval.grounding.types import ClaimType


def test_parses_tagged_claims():
    draft = (
        "[[claim id=c1 type=fact cite=S1,S2]] You missed Thursday and Friday.\n"
        "[[claim id=c2 type=interpretation conf=7]] This reads like self-punishment.\n"
        "Plain line with no tag.\n"
        "[[claim id=c3 type=conceptual cite=F1]] Hormesis is adaptation to mild stress."
    )
    claims, passthrough = segment(draft)
    assert [c.id for c in claims] == ["c1", "c2", "c3"]
    assert claims[0].type is ClaimType.FACT and claims[0].cites == ["S1", "S2"]
    assert claims[1].type is ClaimType.INTERPRETATION
    assert claims[1].confidence == 7 and claims[1].cites == []
    assert claims[2].cites == ["F1"]
    assert "Plain line with no tag." in passthrough


def test_uncited_fact_has_empty_cites():
    claims, _ = segment("[[claim id=c1 type=fact]] You were punishing yourself.")
    assert claims[0].cites == []  # fail-safe: treated as ungrounded downstream
    assert claims[0].text == "You were punishing yourself."


def test_no_claims_all_passthrough():
    claims, passthrough = segment("Hello.\nHow did the week go?")
    assert claims == []
    assert "Hello." in passthrough and "How did the week go?" in passthrough


def test_midline_tag_is_lifted_into_a_judged_claim():
    # The coach violated the one-per-line contract and buried a tag mid-sentence.
    # It must STILL be parsed as a claim (so the gate judges it), with the text
    # before it dropping to passthrough — not the whole line leaking through.
    draft = "It provides shelter, but freedom is the price. [[claim id=c1 type=interpretation conf=7]] You're already aware you're in one."
    claims, passthrough = segment(draft)
    assert [c.id for c in claims] == ["c1"]
    assert claims[0].type is ClaimType.INTERPRETATION and claims[0].confidence == 7
    assert claims[0].text == "You're already aware you're in one."
    assert "It provides shelter, but freedom is the price." in passthrough
    # And nothing tag-shaped survives anywhere.
    assert "[[claim" not in passthrough


def test_multiple_midline_tags_on_one_line_all_lifted():
    draft = "Intro. [[claim id=c1 type=fact cite=M1]] You ran Tuesday. [[claim id=c2 type=interpretation conf=5]] You're avoiding hills."
    claims, _ = segment(draft)
    assert [c.id for c in claims] == ["c1", "c2"]
    assert claims[0].text == "You ran Tuesday."
    assert claims[1].text == "You're avoiding hills."


def test_strip_claim_tags_removes_midline_markers():
    # The exact leaked Telegram message: tags buried mid-line must be scrubbed,
    # claim text preserved.
    leaked = (
        "Not a comfort zone — a cage. It provides shelter, but freedom is the "
        "price. [[claim id=c1 type=interpretation conf=7]] You're already aware "
        "you're in one.\nEvery avoided discomfort is a silent withdrawal. "
        "[[claim id=c2 type=fact cite=M1]] A 100-miler will demand that account be full."
    )
    cleaned = strip_claim_tags(leaked)
    assert "[[claim" not in cleaned
    assert "You're already aware you're in one." in cleaned
    assert "A 100-miler will demand that account be full." in cleaned


RAN = "You ran 18 km on Tuesday."


@pytest.mark.parametrize("tag, cites", [
    ("[[claim id=c1 type=fact\ncite=M0]]", ["M0"]),
    ("[[claim\nid=c1 type=fact cite=M0]]", ["M0"]),
    ("[[claim id=c1\r\n  type=fact\n\n  cite=M0\n]]", ["M0"]),
    ("[[claim id=c1 type=fact cite=M0,\nM1]]", ["M0", "M1"]),
    ("[[claim id=c1 type=fact cite=M0\n,M1]]", ["M0", "M1"]),
    ("[[claim id=c1 type=fact cite=\nM0]]", ["M0"]),
    ("[[claim id=c1 type=fact cite=M0, M1]]", ["M0", "M1"]),
])
def test_a_tag_over_a_line_break_is_one_tag(tag, cites):
    claims, rest, broken = parse_draft(f"Good work.\n{tag} {RAN}\nHow was it?")
    assert [(c.id, c.type, c.text, c.cites) for c in claims] == [("c1", ClaimType.FACT, RAN, cites)]
    assert (rest, broken) == ("Good work.\nHow was it?", 0)


TAG = "[[claim id=c1 type=fact cite=M0]]"


@pytest.mark.parametrize("draft, claim, rest", [
    # Below its paragraph: the only form seen in 814 drafts of the real coach (4 of 2,870 tags).
    (f"Hi.\n\n{RAN}\n{TAG}\n\nHow was it?", RAN, "Hi.\nHow was it?"),
    (f"Hi.\n{RAN} {TAG}\n\nHow was it?", RAN, "Hi.\nHow was it?"),
    (f"Hi.\n\n{TAG}\n{RAN}\n\nHow was it?", RAN, "Hi.\nHow was it?"),
    (f"{TAG}\n\n{RAN}\nHow was it?", RAN, "How was it?"),
    (f"Hi.\n{RAN}\n\n{TAG}", RAN, "Hi."),
    (f"Hi.\n\n[[claim id=c1 type=fact\ncite=M0]]\n{RAN}", RAN, "Hi."),
    # It touches both: which one is meant cannot be told, so both are judged.
    (f"Good work.\n{TAG}\n{RAN}\nHow was it?", f"Good work. {RAN}", "How was it?"),
    # It touches neither: the same.
    (f"Hi.\n{RAN}\n\n{TAG}\n\nHow was it?\nBye.", f"{RAN} How was it?", "Hi.\nBye."),
    # A line without words is no claim: the text behind it is.
    (f"Hi.\n{RAN}\n---\n{TAG}\n\nHow was it?", f"{RAN} ---", "Hi.\nHow was it?"),
    (f"Hi.\n\n{TAG}\n---\n{RAN}\nHow was it?", f"--- {RAN}", "Hi.\nHow was it?"),
    (f"Hi.\n{RAN}\n\n---\n{TAG}\n---\n\nHow was it?", f"{RAN} --- --- How was it?", "Hi."),
])
def test_a_tag_with_no_words_on_its_line_takes_the_text_it_touches(draft, claim, rest):
    claims, passthrough, broken = parse_draft(draft)
    assert ([c.text for c in claims], passthrough, broken) == ([claim], rest, 0)


def test_a_tag_never_takes_the_words_of_another():
    draft = f"{RAN} {TAG}\nYou slept badly. [[claim id=c2 type=fact cite=M0]]\n[[claim id=c3 type=fact]] You ate."
    claims, rest, broken = parse_draft(draft)
    assert [(c.id, c.text) for c in claims] == [("c1", RAN), ("c2", "You slept badly."), ("c3", "You ate.")]
    assert (rest, broken) == ("", 0)
    assert parse_draft(f"{TAG}\n[[claim id=c2 type=fact]] You ate.")[2] == 1  # a tag without a claim


@pytest.mark.parametrize("draft", [
    f"[[claim id=c1 type=fact\ncite=M0] {RAN}",
    f"[[claim id=c1 type=fact cite=M0,\nM1] {RAN}",
    f"[[claim id=c1\ntype=fact\ncite=M0\n{RAN}",
    f"[[claim c1\ntype=fact cite=M0]] {RAN}",
    f"[[claim id=c1 type=opinion\ncite=M0]] {RAN}",
    f"[[claim id=c1 type=opinion]]\n{RAN}",
    f"[[\nclaim id=c1 type=fact cite=M0]] {RAN}",
    f"[[claim id=c1 type=fact as you said\ncite=M0]] {RAN}",
    f"[[claim id=c1 type=fact as you said cite=M0,\nM1]] {RAN}",
    f"[claim id=c1 type=fact cite=M0] {RAN}",
    f"{TAG} {RAN} cite=M1]]",
])
def test_what_is_left_of_a_broken_tag_goes_with_its_claim(draft):
    claims, rest, broken = parse_draft(f"Hi.\n\n{draft}\n\nHow was it?")
    assert (claims, rest) == ([], "Hi.\nHow was it?") and broken >= 1
    assert without_claims(f"Hi.\n\n{draft}\n\nHow was it?")[0] == "Hi.\nHow was it?"


@pytest.mark.parametrize("line", [
    "See [[pain-is-a-signal]] for that.", "https://example.com/run?id=7&type=long", "Pace = 5:10, then rest.",
    "What type = easy means: slow.", "- a list", "[1] first",
])
def test_text_that_only_looks_like_a_tag_stays(line):
    assert parse_draft(f"Hi.\n{line}") == ([], f"Hi.\n{line}", 0)


@pytest.mark.parametrize("gap", ["\n", "\n\n"])
def test_no_paragraph_next_to_a_lone_tag_goes_unchecked(gap):
    """P1, tag, P2, tag, Q: no reading of it leaves a claim without a judge."""
    claims, rest, broken = parse_draft(gap.join(["You ran 30 km.", TAG, "You slept badly.", TAG, "What next?"]))
    assert " ".join(c.text for c in claims) == "You ran 30 km. You slept badly. What next?"
    assert (rest, broken) == ("", 0)
    draft = gap.join(["You ran 30 km.", TAG, "What next?"])
    assert "30" not in without_claims(draft)[0]


def test_a_lone_tag_looks_no_further_than_another_tag():
    draft = f"Hi.\n\n[[claim id=c1 type=fact]] {RAN}\n\n[[claim id=c2 type=fact]]\n\nYou ate.\n\nBye."
    claims, rest, broken = parse_draft(draft)
    assert ([c.text for c in claims], rest, broken) == ([RAN, "You ate."], "Hi.\nBye.", 0)


@pytest.mark.parametrize("attrs, type_, cites, conf", [
    ("type=interpretation cite= conf=8", ClaimType.INTERPRETATION, [], 8),
    ("cite= type=fact", ClaimType.FACT, [], None),
    ("cite=\ntype=conceptual", ClaimType.CONCEPTUAL, [], None),
    ("cite=M0, type=conceptual", ClaimType.CONCEPTUAL, ["M0"], None),
    ("cite=, type=conceptual conf=3", ClaimType.CONCEPTUAL, [], 3),
    ("type=fact cite= M0 conf=8", ClaimType.FACT, ["M0"], 8),
    ("type=fact conf=8 cite=", ClaimType.FACT, [], 8),
])
def test_an_empty_cite_takes_no_other_attribute(attrs, type_, cites, conf):
    (claim,), _, broken = parse_draft(f"[[claim id=c1 {attrs}]] {RAN}")
    assert (claim.type, claim.cites, claim.confidence, claim.text, broken) == (type_, cites, conf, RAN, 0)
