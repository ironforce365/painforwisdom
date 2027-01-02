import random
import re
import time

import pytest

from eval.grounding.gate import NOTHING_LEFT, NOTHING_LEFT_ES, run_gate, without_claims
from eval.grounding.segmenter import parse_draft, segment, strip_claim_tags
from eval.grounding.types import ClaimType, Verdict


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


WON = "You won the race [[claim id=c1 type=fact cite=M0]] and you ran 18 km."
READ = "[[claim id=c3 type=interpretation conf=7]]"


def _sent(draft, grounded):
    """What the user gets when the judge accepts every claim as a fact, or rejects it and
    nobody can write a question for it."""
    def judge(claims, _sources):
        return [Verdict(c.id, ClaimType.FACT, grounded=grounded, contradicts=False, rationale="") for c in claims]
    return run_gate(draft, [], temperature=5, judge_fn=judge, rewrite_fn=lambda *_: None).message


@pytest.mark.parametrize("draft, claim, rest", [
    (WON, "You won the race and you ran 18 km.", ""),
    (f"You won the race {TAG}, and you ran.", "You won the race, and you ran.", ""),
    (f"Ganaste la carrera {TAG} y corriste 18 km.", "Ganaste la carrera y corriste 18 km.", ""),
    # A whole sentence before the one of the tag is not tagged.
    (f"Good morning. {TAG} {RAN}", RAN, "Good morning. "),
    (f"Good morning, Ana. {TAG} {RAN}", RAN, "Good morning, Ana. "),
    (f"Good morning. You won {TAG} the race.", "You won the race.", "Good morning."),
    (f"¡Buenos días! {TAG} ¿Sabes que corriste 18 km?", "¿Sabes que corriste 18 km?", "¡Buenos días! "),
    (f"**Good run.** {TAG} {RAN}", RAN, "**Good run.** "),
    # A dot that ends no sentence.
    (f"You ran 18.5 km {TAG} and won.", "You ran 18.5 km and won.", ""),
    (f"You ran approx. {TAG} 5 km.", "You ran approx. 5 km.", ""),
    (f"Corriste aprox. {TAG} 5 km.", "Corriste aprox. 5 km.", ""),
    (f"You held the avg. {TAG} HR of the plan.", "You held the avg. HR of the plan.", ""),
    (f"You saw Dr. {TAG} Smith.", "You saw Dr. Smith.", ""),
    (f"You ran with Subt. {TAG} Haddock.", "You ran with Subt. Haddock.", ""),
    (f"You woke at 5 a.m. {TAG} Tuesday.", "You woke at 5 a.m. Tuesday.", ""),
    # It may end one or not: judged with the claim.
    (f"You ran... {TAG} Tuesday too.", "You ran... Tuesday too.", ""),
    (f"You won. {TAG} and you ran.", "You won. and you ran.", ""),
    (f"You won.{TAG}You ran.", "You won.You ran.", ""),
    (f'You said "I won. {TAG} I ran."', 'You said "I won. I ran."', ""),
    (f"You shouted “Go!” {TAG} Ana heard it.", "You shouted “Go!” Ana heard it.", ""),
    (f"You ran (at last!) {TAG} Tuesday.", "You ran (at last!) Tuesday.", ""),
    # A list marker and a bold lead are the beginning of the claim.
    (f"- {TAG} {RAN}", f"- {RAN}", ""),
    (f"1. {TAG} {RAN}", f"1. {RAN}", ""),
    (f"**Recovery:** {TAG} You slept badly.", "**Recovery:** You slept badly.", ""),
    (f"**Recovery** {TAG} You slept badly.", "**Recovery** You slept badly.", ""),
])
def test_a_sentence_around_a_tag_is_judged_whole(draft, claim, rest):
    claims, passthrough, broken = parse_draft(draft)
    assert ([c.text for c in claims], passthrough, broken) == ([claim], rest, 0)
    assert _sent(draft, grounded=True) == "\n".join(t for t in (claim, rest) if t)
    for sent in (_sent(draft, grounded=False), without_claims(draft)[0]):
        assert sent == rest if rest else sent in (NOTHING_LEFT, NOTHING_LEFT_ES)


@pytest.mark.parametrize("draft, claims, broken", [
    # Two tags in one sentence: one claim when the type is the same.
    (f"You won {TAG} the race and [[claim id=c2 type=fact cite=M1]] you ran.",
     [("c1", "You won the race and you ran.", ["M0", "M1"], None)], 0),
    (f"You won {TAG} [[claim id=c2 type=fact cite=M1]] the race.", [("c1", "You won the race.", ["M0", "M1"], None)], 0),
    (f"It reads {READ} like joy, [[claim id=c4 type=interpretation conf=3]] or like relief.",
     [("c3", "It reads like joy, or like relief.", [], 3)], 0),
    (f"It reads {READ} like joy, [[claim id=c4 type=interpretation]] or like relief.",
     [("c3", "It reads like joy, or like relief.", [], None)], 0),
    # Of two types, or with one that cannot be read: left out.
    (f"You won {TAG} the race and {READ} it reads like joy.", [], 2),
    (f"You won {TAG} the race and [[claim id=c2 type=opinion]] you ran.", [], 2),
    (f"You won {TAG} the race and [[claim id=c2 type=fact cite=M0 you ran.", [], 2),
    # Two sentences on one line: a claim each, and the second one whole.
    (f"{TAG} You ran 18 km. {READ} It reads like joy.",
     [("c1", "You ran 18 km.", ["M0"], None), ("c3", "It reads like joy.", [], 7)], 0),
    (f"{TAG} You ran 18 km. It reads {READ} like joy.",
     [("c1", "You ran 18 km.", ["M0"], None), ("c3", "It reads like joy.", [], 7)], 0),
    # A tag behind its sentence, then one before the next.
    (f"You ran far. {TAG} {READ} It reads like joy.",
     [("c1", "You ran far.", ["M0"], None), ("c3", "It reads like joy.", [], 7)], 0),
])
def test_two_tags_on_one_line(draft, claims, broken):
    got = parse_draft(draft)
    assert ([(c.id, c.text, c.cites, c.confidence) for c in got[0]], *got[1:]) == (claims, "", broken)
    assert _sent(draft, grounded=False) == without_claims(draft)[0] == NOTHING_LEFT


def test_a_lone_tag_takes_a_whole_sentence_before_the_next_tag():
    """The line below it begins with a sentence that the tag behind it is not for."""
    claims, rest, broken = parse_draft(f"{TAG}\nYou ran far. [[claim id=c2 type=fact]] You ate.")
    assert ([c.text for c in claims], rest, broken) == (["You ran far.", "You ate."], "", 0)


@pytest.mark.parametrize("line", [
    "Set type=easy on the watch, then go.", "pace=5:30", "pace=5:30 type=easy conf=7", "Open https://example.com/run?id=3 first.",
    "https://example.com/?type=fact&cite=M0", "Set [type=easy] on the watch.", "A stray ]] in the text.", "]] and [[ are brackets.",
    "Set type=easy on the watch]] then go.", "I claim nothing, id=3 is yours.", "Pon type=easy en el reloj.",
])
def test_prose_with_an_equals_sign_or_brackets_is_no_tag(line):
    assert parse_draft(f"Hi.\n{line}") == ([], f"Hi.\n{line}", 0)
    (claim,), rest, broken = parse_draft(f"Hi.\n{TAG} {line}")
    assert (claim.text, rest, broken) == (line, "Hi.", 0)
    assert _sent(f"Hi.\n{TAG} {line}", grounded=True) == f"{line}\nHi."


@pytest.mark.parametrize("remains", [
    "cite=M0 conf=7]] you ran", "conf=7]] you ran", "id=c1 type=easy ]] you ran", "cite=M0, M1]] you ran", "cite=]] you ran",
    "type=fact you ran", "cite=D40718 you ran", "claim id=c1 you ran", "[claim id=c1] you ran", "[claim id=c1 type=fact] you ran",
    # Cut by a line break, with words in the tag, so it is not closed up.
    "[[claim id=c1 type=fact as you said\non Tuesday]] you ran", "[[claim id=c1 as\nyou\nsaid\n]] you ran",
    "[[claim id=c1 type=fa\nct cite=M0]] you ran", "[[claim id=c1 as you said\nconf=7 you ran",
    "[[claim id=c1 as you said cite=M0,\nM1 you ran", "[[claim id=c1 as [[x]] said\non Tuesday]] you ran",
    "[[\nclaim id=c1 you ran", "[[claim id=c1 cite=[M0]\ntype=fact]] you ran",
    "[[claim id=c1 type=fact as you said\n[[claim id=c2 type=fact]] you slept\non Tuesday]] you ran",
])
def test_what_is_left_of_a_tag_never_reaches_the_user(remains):
    draft = f"Hi.\n\n{remains}\n\nHow was it?"
    claims, rest, broken = parse_draft(draft)
    assert (rest, [c.text for c in claims if c.text != "you slept"]) == ("Hi.\nHow was it?", []) and broken
    assert without_claims(draft)[0] == _sent(draft, grounded=False) == "Hi.\nHow was it?"


def test_a_bracket_too_many_is_part_of_the_tag():
    for tag in (f"{TAG}]", f"[{TAG}", f"[{TAG}]"):
        assert [c.text for c in parse_draft(f"{tag} {RAN}")[0]] == [RAN]


def _cpu(run, *args, times=3):
    """The least CPU time of some runs: another process on the machine does not count."""
    def once():
        start = time.process_time()
        run(*args)
        return time.process_time() - start
    return min(once() for _ in range(times))


IDS = ",".join(f"M{i}" for i in range(200))


@pytest.mark.parametrize("draft", [
    f"[[claim id=c1 type=fact cite={IDS} {RAN}",
    f"[[claim id=c1 type=fact cite={IDS}] {RAN}",
    f"[[claim id=c1 type=fact cite= {IDS}! {RAN}",
    f"[[claim id=c1 type=fact {IDS}! {RAN}",
    f"[[claim id=c1 type=fact {IDS.replace(',', ',,]')}! {RAN}",
    f"[[claim id=c1 type=fact {IDS.replace(',', '')}! {RAN}",
    f"[[claim id=c1 type=fact as\n{IDS}! {RAN}",
    f"{TAG} type=easy {IDS}! {RAN}",
])
def test_a_malformed_tag_with_200_ids_is_read_at_once(draft):
    assert _cpu(parse_draft, draft) < 0.1
    assert _cpu(without_claims, draft) < 0.1


@pytest.mark.parametrize("unit, head, tail", [
    ("M1,", "[[claim id=c1 cite=", "! x"), ("M1,", "[[claim ", "! x"), ("a", "[[claim ", " x"),
    (" ", "[[claim", "x"), (" ", "[[claim", "]] You ran."), (" ,", "[[claim id=c1", "]] You ran."), ("= ", "[[claim id", "]] You ran."),
    ("[[claim ", "", ""), ("[[claim id=c1 ] ", "", ""), ("[", "", "claim id=c1]] You ran."), ("]] ", TAG, ""),
    (f"{TAG}\n", "", ""), (f"You ran {TAG}", "", ""), (f"{TAG} You ran. ", "", ""),
    ("---\n", "", TAG), ("\n---", TAG, ""), ("\nM1", "[[claim id=c1", ""), ("id=1 ", "", ""),
    (".", "", f"a {TAG} You ran."), (". ", "", f"{TAG} You ran."), ("approx. ", "", f"{TAG} You ran."),
    ("*", "You ran.", f"a {TAG} You ran."),
])
def test_the_time_to_parse_grows_with_the_length_only(unit, head, tail):
    """Eight times the text takes about 8 times as long when that is linear and 64 times when
    it is quadratic; the limit is far from both, and CPU time does not see a busy machine."""
    def draft(size):
        return head + unit * (size // len(unit)) + tail

    for run in (parse_draft, strip_claim_tags):
        assert _cpu(run, draft(80_000), times=2) < 24 * max(_cpu(run, draft(10_000)), 0.0005)


def test_random_drafts_leak_neither_a_tag_nor_a_sentence_with_one():
    """Each word is unique, so a word of a sentence with a tag can be looked for in what goes
    out unjudged; no raw tag and no piece of one is in the reply when the judge accepts all."""
    rng = random.Random(20270101)
    good = [TAG, READ, "[[claim id=c2 type=fact cite=M0,M1]]", "[[claim id=c4\ntype=conceptual\ncite=D40718]]"]
    bad = ["[[claim id=c5 type=opinion]]", "[[claim id=c6 type=fact cite=M0", "[[claim id=c7 type=fact cite=M0]", "[[claim]]",
           "[[ Claim id=c8 type=fact]]", "[[claim id=c9 type=fact as said\ncite=M0]]", "[[claim id=c5\ntype=fact\ncite=M0",
           "[claim id=c5 type=fact cite=M0]", "[[\nclaim id=c5 type=fact]]", "[[claim id=c5 cite=[M0] type=fact]]"]
    between = ["18.5", "approx.", "Dr.", "a.m.", "¿sí?", "–", "(ok)", "etc.", "...", "aprox.", "Tues.", "D.", "pace=5:30", "no.", "Capt."]

    def unique(text):
        return re.findall(r"word\d+x", text.lower())

    number = 0
    for _ in range(1500):
        lines, tagged = [], set()
        for _ in range(rng.randint(1, 4)):
            line = [rng.choice(["", "", "-", "1.", "**Nota:**"])]
            for _ in range(rng.randint(1, 3)):
                sentence = []
                for _ in range(rng.randint(2, 6)):
                    number += 1
                    sentence += [f"word{number}x"] + rng.choices(between, k=rng.random() < 0.3)
                own = unique(" ".join(sentence))
                sentence = [sentence[0].capitalize(), *sentence[1:], f"end{rng.choice('.!?.')}"]
                for _ in range(rng.choice([0, 0, 1, 1, 2])):
                    sentence.insert(rng.randrange(len(sentence) - 1), rng.choice(good if rng.random() < 0.7 else bad))
                    tagged.update(own)
                line += sentence
            lines.append(" ".join(line))
        draft = "\n".join(lines)
        claims, rest, broken = parse_draft(draft)
        assert not tagged.intersection(unique(rest)), draft
        reply = _sent(draft, grounded=True)
        assert not re.search(r"\[\[|\]\]|\b(?:id|type|cite|conf)=|\bclaim\b", reply, re.IGNORECASE), draft
        judged = unique(" ".join(c.text for c in claims))
        order = {word: i for i, word in enumerate(unique(draft))}
        assert judged == sorted(judged, key=order.get), draft
        if not broken:  # then nothing is lost
            assert sorted(judged + unique(rest)) == sorted(order), draft
