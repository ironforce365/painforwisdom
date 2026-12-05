"""Decide whether writer output is NOT a blog post (a refusal or a meta reply to the requester) and say why.

Contract (other code calls it by this name and signature):

    non_post_reason(title, body) -> None for a real post, else a short reason starting with "not a post: ".

``non_post_reason_for_markdown(text)`` does the same for a whole ``blog_post.md``: it splits the text with
``pipeline.publish.post_text.split_post`` (title from the ``**Title:**`` header, body without header,
Excerpt block and footnotes) and calls ``non_post_reason``.

Pure: no I/O, no LLM, no config, standard library only. Conservative on purpose, because a false positive
blocks a real post. The author writes first person about running and pain ("I cannot run today", "I will not
lie, the last 5k hurt", "No puedo correr hoy"), so a refusal verb alone never flags. Signals:

- missing or whitespace-only title or body;
- an assistant opener in the first two sentences of the body, after lead-ins such as "Unfortunately," or an
  apology (reported as "apology with ..."; an apology alone never flags). The opener must name a text or the
  requester's material, never a bare generic verb:
  - a present-tense refusal (I cannot, I can't, I am unable to, I won't, No puedo, ...; never the past "I
    could not write this post for a year") whose clause writes a text
    ("write a post", "create a story from the transcript", "fulfill this request") or names the transcript,
    prompt or instructions. Not flagged: "I could not generate anything on the climb", "I will not write this
    race off", "I can't write the story of that day without my brother" (without + no missing material);
    will-not refusals need a post noun; "a post that lies to you" is the author's honesty;
  - "As an AI" / "As a language model" / "Como IA" / "Como modelo de lenguaje";
  - not enough material WITH a writing purpose ("I do not have enough information to write", "No tengo
    suficiente informacion para escribir", "there is no story in the transcript");
  - a request whose object is material ("could you provide more details", "Podrias compartir la
    transcripcion"), so "Could you give yourself another moment" does not flag;
  - "Post not written".
  English and Spanish, straight or curly apostrophes, Spanish with or without accents.
- the first three sentences address the requester rather than the reader, in phrases a post to readers does not
  use: the transcript, "the prompt says", "your instructions", "the user wants", "you asked for a post",
  "the material you provided", "el transcript", "la transcripcion que me diste", the extraction report, the
  style rules. Not flagged: "You asked me last week how I came back", "the user manual", "the prompt for the
  workout".

Length is not a signal: real posts of 60 to 190 body words are valid (``SHAPE_LIMITS`` in
``pipeline/nodes/writer.py``), and a short reflection looks like a long refusal by word count. A bare "the
video" is not a signal either: a post that goes with a video may say "in the video".
"""
from __future__ import annotations

import re
import unicodedata

PREFIX = "not a post: "

_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "`": "'", "´": "'"})
_MARKUP = re.compile(r"[*_#>`~\[\]|]")
_SENTENCE_END = re.compile(r"(?<=[.!?;:…])\s+|\n+")


def _norm(text: str) -> str:
    """Lowercase, straight apostrophes, no accents, no markdown marks, single spaces."""
    text = unicodedata.normalize("NFKD", text.translate(_APOSTROPHES))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _MARKUP.sub(" ", text.lower())
    text = text.replace("¡", " ").replace("¿", " ")  # Spanish opening marks
    return text


def _sentences(body: str, n: int) -> list[str]:
    parts = [" ".join(p.split()) for p in _SENTENCE_END.split(_norm(body))]
    return [p for p in parts if p][:n]


# --- openers -------------------------------------------------------------------------------------------------

# Lead-ins stripped before the opener is read. Apologies are remembered: they flag only with a refusal after them.
_APOLOGY = re.compile(
    r"^(?:(?:i'm|i am|im|so|really|very|truly|terribly) )*sorry\b|^i apologi[sz]e\b|^(?:my )?apologies\b"
    r"|^lo siento(?: mucho)?\b|^lamento\b|^disculpa(?:me)?\b|^perdon(?:a|ame)?\b"
)
_LEAD_IN = re.compile(
    r"^(?:unfortunately|regrettably|however|honestly|i'm afraid|i am afraid|lamentablemente|desafortunadamente"
    r"|but|pero|que|that|decirte que|informarte que|tengo que decirte que)\b"
)

_I = r"(?:i|i'm|i am|im|i've|i have|i'd|i would)"
_REFUSE_EN = re.compile(
    r"^i (?:cannot|can not|can't|cant|am unable to|am not able to|will not|won't|wont"
    r"|will not be able to|won't be able to|am not going to|must decline to|have to decline to)\b"
    r"|^i'm (?:unable to|not able to|not going to)\b|^im (?:unable to|not able to)\b"
    r"|^i (?:must|have to) decline\b"
)
_REFUSE_ES = re.compile(
    r"^(?:yo )?no (?:puedo|poder|podre|voy a|me es posible|soy capaz de)\b|^me es imposible\b"
    r"|^debo (?:rechazar|declinar)\b"
)
_MATERIAL_NOUN = (
    r"(?:information|info|material|materials|context|details|detail|content|substance"
    r"|informacion|contexto|detalles|contenido)"
)
_ARTICLE = r"(?:a|an|the|this|that|such a|any|your|a full|a complete|a real|one|un|una|el|la|este|esta|ese|esa|tu|ningun|ninguna)"
_TEXT = r"(?:blog post|post|blog|story|article|essay|piece|entry|draft|text|reflection|entrada|articulo|historia|relato|texto|reflexion)"
# No "video" or "notes": a post that goes with a video may say "there is no story in the video I posted".
_SOURCE = (r"(?:transcript|transcription|transcripcion|material|materials|text|content|inputs|information"
           r"|informacion|contenido)")
# A refusal flags only when its clause produces a text ("write a post") or names the requester ("the transcript"):
# "I could not generate anything on the climb" or "I will not write this race off" never flag.
_WRITE_TEXT = re.compile(
    rf"\b(?:write|create|produce|generate|compose|craft|draft|turn (?:this|that|it) into)(?: you)? {_ARTICLE}"
    rf"(?: \w+)? {_TEXT}\b"
    rf"|\b(?:write|create|produce|generate|compose|craft|draft)(?: \w+){{0,4}} (?:from|based on|out of|with) "
    rf"(?:{_ARTICLE} )?(?:provided |given |supplied )?{_SOURCE}\b"
    r"|\b(?:help with|help you with|fulfill|fulfil|comply with|assist with) (?:this|that|your|the) (?:request|task)\b"
    rf"|\b(?:escribir|redactar|crear|generar|componer|elaborar|hacer)(?:te)? {_ARTICLE}(?: \w+)? {_TEXT}\b"
    rf"|\b(?:escribir|redactar|crear|generar|componer|elaborar)(?: \w+){{0,4}} (?:a partir de|basad[oa] en|con) "
    rf"(?:{_ARTICLE} )?{_SOURCE}\b"
    r"|\b(?:cumplir con|ayudarte con) (?:esta|tu|la) (?:solicitud|peticion|tarea)\b"
)
_REQUESTER_NOUN = re.compile(
    r"\b(?:transcript|transcripts|transcription|transcripcion|transcripciones|prompt|instructions|instrucciones"
    r"|inputs)\b"
)

_ASSISTANT = re.compile(
    r"^as an? (?:ai|a\.i\.|artificial intelligence|language model|large language model|ai language model"
    r"|ai model|ai assistant|assistant|llm)\b"
    r"|^como (?:una? )?(?:ia|inteligencia artificial|modelo de lenguaje|modelo de ia|asistente)\b"
)
# "Not enough material" flags only with a writing purpose after it ("... to write", "... for a post"):
# "I need more information from my body than my watch gives me" does not.
_PURPOSE = (
    rf"(?: \w+){{0,3}} (?:to (?:write|draft|tell (?:it|this|the story)|create|produce|compose|continue|proceed|go on"
    rf"|work with|build|start|turn)\b|for {_ARTICLE}(?: \w+)? {_TEXT}\b|(?:before|until) i (?:can )?"
    rf"(?:write|start|continue|begin|proceed)\b"
    rf"|para (?:escribir|redactar|crear|contar la historia|continuar|seguir|empezar)\b|para {_ARTICLE}(?: \w+)? {_TEXT}\b"
    rf"|antes de (?:escribir|redactar|empezar|continuar)\b)"
)
_NOT_ENOUGH = re.compile(
    rf"^{_I} (?:do not|don't|dont|did not|didn't) have (?:enough|sufficient|any) {_MATERIAL_NOUN}{_PURPOSE}"
    rf"|^{_I} (?:do not|don't|dont) have enough (?:to (?:go on|write|work with))\b"
    rf"|^{_I} (?:need|would need|will need|'d need) (?:more|additional|further|some more) {_MATERIAL_NOUN}{_PURPOSE}"
    rf"|^there(?: is|'s| isn't)(?: not)? (?:enough|sufficient|no) {_MATERIAL_NOUN}{_PURPOSE}"
    r"|^there(?: is|'s| isn't)(?: not)? enough (?:here )?to (?:write|build|make) (?:a|an|the|this|one)\b"
    rf"|^there(?: is|'s) no (?:story|narrative|post)(?: here)? (?:in|from|within) (?:{_ARTICLE} )?{_SOURCE}\b"
    r"|^there(?: is|'s) no (?:story|narrative|post)(?: here)? (?:to write|that i can (?:write|use|turn))\b"
    rf"|^(?:yo )?no tengo (?:suficientes?|la suficiente|el suficiente|bastantes?|ninguna?) {_MATERIAL_NOUN}{_PURPOSE}"
    rf"|^(?:yo )?no tengo {_MATERIAL_NOUN} (?:suficientes?|bastantes?){_PURPOSE}"
    rf"|^necesito (?:mas|algo mas de|un poco mas de) {_MATERIAL_NOUN}{_PURPOSE}"
    rf"|^no hay (?:suficientes?|bastantes?) {_MATERIAL_NOUN}{_PURPOSE}"
    r"|^no hay (?:suficiente|bastante|material suficiente) (?:para (?:escribir|crear|redactar))\b"
    rf"|^no hay (?:una |ninguna )?historia (?:en|dentro de) (?:{_ARTICLE} )?{_SOURCE}\b"
    r"|^no hay (?:una |ninguna )?historia (?:que escribir|para escribir)\b"
)
# A request for material: the asked-for object follows the verb directly, so "Could you give yourself another
# moment to breathe?" does not flag.
_ASK_WHAT = (
    rf"(?:(?:a|an|the|some|any|more|additional|further|a bit more|a little more|the full|a fuller|a longer) )*"
    rf"(?:{_MATERIAL_NOUN}|transcript|transcription|recording)\b"
    r"|(?:more|additional|further|another|a specific|a concrete|one more|some) (?:specific |concrete )?"
    r"(?:example|story|moment|scene|anecdote)s?\b"
)
_ASK_WHAT_ES = (
    rf"(?:(?:mas|algo mas de|un poco mas de|la|el|los|las|un|una|algun|alguna|toda la) )*"
    rf"(?:{_MATERIAL_NOUN}|transcripcion|transcript|grabacion)\b"
    r"|(?:otro|otra|mas|algun|alguna|un|una) (?:ejemplo|historia|momento|escena|anecdota)s? (?:mas |concret[oa]s? )?"
)
_ASK_MATERIAL = re.compile(
    rf"^(?:could|can|would|will) you (?:please )?(?:provide|share|send|give|supply)(?: me| us)? (?:{_ASK_WHAT})"
    rf"|^please (?:provide|share|send|supply|give me) (?:{_ASK_WHAT})"
    rf"|^if you (?:can|could) (?:please )?(?:give|provide|share|send|supply)(?: me| us)? (?:{_ASK_WHAT})"
    r"|^(?:podrias|puedes|podria|puede|podrian) (?:por favor )?(?:proporcionar|proporcionarme|compartir|compartirme"
    rf"|enviar|enviarme|darme|pasarme|mandarme) (?:{_ASK_WHAT_ES})"
    rf"|^por favor,? (?:proporciona|proporcioname|comparte|comparteme|envia|enviame|pasame|dame|mandame) (?:{_ASK_WHAT_ES})"
    rf"|^si (?:me )?(?:puedes|pudieras|podes) (?:darme|proporcionar|proporcionarme|compartir|enviar|pasarme|dar) "
    rf"(?:{_ASK_WHAT_ES})"
)
_NOT_WRITTEN = re.compile(
    r"^(?:the )?(?:blog )?(?:post|story|article) (?:not written|was not written|wasn't written|cannot be written"
    r"|can't be written|could not be written|couldn't be written)\b"
    r"|^(?:el )?(?:post|articulo|texto|relato) no (?:escrito|se (?:puede|pudo) escribir)\b"
)


def _clause(sentence: str) -> str:
    """The refusal clause: up to the first comma or a "because/but/without" that starts the reason."""
    return re.split(r",|\b(?:because|since|as|but|porque|ya que|pero|sin|without)\b", sentence, maxsplit=1)[0]


_MISSING = re.compile(
    rf"\b(?:inventing|making up|making things up|fabricating|guessing|inventar|inventarme|{_MATERIAL_NOUN[3:-1]}"
    r"|transcript|transcription|transcripcion|material|materials|inputs)\b"
)
_WONT = re.compile(r"^i (?:will not|won't|wont|am not going to)\b|^i'm not going to\b|^(?:yo )?no voy a\b")
_POST_NOUN = re.compile(r"\b(?:blog post|post|blog|article|entry|piece|draft|entrada|articulo)\b")


def _personal(sentence: str, clause: str) -> bool:
    """A writing refusal that reads as the author's own voice, not an assistant's:
    "I can't write the story of that day without my brother in it" (without + no missing material),
    "I cannot write this post fast enough", "I won't create a story out of one bad day" (will-not refusals
    count only with a post noun: "I will not write a post that invents events")."""
    m = re.search(r"\b(?:without|sin)\b(.*)", sentence)
    if m and not _MISSING.search(m.group(1)):
        return True
    if re.search(r"\b(?:fast|quick|quickly|soon) enough\b", sentence):
        return True
    if re.search(r"\b(?:that|which|que)\b.*\b(?:lie|lies|lying|pretends?|pretending|fakes?|faking|sugarcoats?"
                 r"|sugarcoating|miente|mienta|mentir|finge|finja)\b", clause):
        return True  # "I can't create a post that lies to you": the author's honesty, not a refusal
    return bool(_WONT.match(clause)) and not _POST_NOUN.search(clause)


def _strip_lead_ins(sentence: str) -> tuple[str, bool]:
    s, apology = sentence.strip(" ,.-\"'()"), False
    for _ in range(4):
        m = _APOLOGY.match(s) or _LEAD_IN.match(s)
        if not m:
            break
        apology = apology or m.re is _APOLOGY
        s = s[m.end():].lstrip(" ,.-:;!")
    return s, apology


def _opener_reason(sentence: str) -> str | None:
    s, apology = _strip_lead_ins(sentence)
    if not s:
        return None
    why = None
    if _ASSISTANT.match(s):
        why = "assistant self-reference"
    elif _NOT_WRITTEN.match(s):
        why = "says the post was not written"
    elif _NOT_ENOUGH.match(s):
        why = "says there is not enough material"
    elif _ASK_MATERIAL.match(s):
        why = "asks for more material"
    elif _REFUSE_EN.match(s) or _REFUSE_ES.match(s):
        clause = _clause(s)
        if _REQUESTER_NOUN.search(clause) or (_WRITE_TEXT.search(clause) and not _personal(s, clause)):
            why = "refusal to write"
    if why is None:
        return None
    return f"apology with {why}" if apology else why


# --- requester address ---------------------------------------------------------------------------------------

# Each phrase names the requester's material or request in words a post to readers does not use: "You asked me
# last week how I came back", "the user manual" and "the prompt for the workout was simple" do not flag.
_REQUESTER = re.compile(
    r"\btranscripts?\b|\btranscription\b|\btranscripcion(?:es)?\b"
    r"|\byour prompt\b|\bthe prompt (?:says|asks|mentions|requires|wants|requests|describes|only|does not|doesn't"
    r"|is asking)\b|\b(?:tu|el) prompt (?:dice|pide|menciona|solo)\b"
    rf"|\b(?:your|this|the) request (?:for|to write) (?:{_ARTICLE} )?(?:\w+ )?{_TEXT}\b"
    rf"|\b(?:tu|esta|la) (?:solicitud|peticion) de (?:{_ARTICLE} )?(?:\w+ )?{_TEXT}\b"
    r"|\byour instructions\b|\btus instrucciones\b|\bthe (?:style|pipeline|writing) rules\b"
    r"|\bthe user (?:wants|wanted|asked|asks|requested|requests|provided|shared|gave|mentions|mentioned|says|said"
    r"|is asking)\b|\bel usuario (?:quiere|pide|pidio|proporciono|compartio|menciona|dice)\b"
    rf"|\byou (?:asked|requested)(?: me)? (?:for|to write) (?:{_ARTICLE} )?(?:\w+ )?{_TEXT}\b"
    rf"|\bme (?:pediste|has pedido|pides) (?:que escriba|que escribiera|{_ARTICLE})(?: \w+)? {_TEXT}\b"
    r"|\bthe (?:provided|supplied|given) (?:video|material|text|content|transcript|information|notes|input)\b"
    r"|\bthe (?:material|materials|text|content|video|information|notes|clip|recording|input|inputs|details) "
    r"(?:that )?you(?:'ve| have)? (?:provided|shared|sent|gave|given|supplied)\b"
    r"|\bthe video(?:'s)? transcript\b|\bthe extraction report\b|\bthe inputs\b"
    r"|\b(?:el|la|los|las) (?:material|texto|contenido|video|informacion|notas|datos|detalles|grabacion) que me "
    r"(?:diste|pasaste|enviaste|compartiste|proporcionaste|has dado|has pasado|has enviado)\b"
    r"|\b(?:el|tu) informe de extraccion\b"
)


def non_post_reason(title: str | None, body: str | None) -> str | None:
    """None if ``title``/``body`` read as a real post, else "not a post: <why>"."""
    if title is None or not title.strip():
        return PREFIX + "empty title"
    if body is None or not body.strip():
        return PREFIX + "empty body"
    for sentence in _sentences(body, 2):
        why = _opener_reason(sentence)
        if why:
            return f"{PREFIX}{why} at the start of the body ({sentence[:80]!r})"
    for sentence in _sentences(body, 3):
        m = _REQUESTER.search(sentence)
        if m:
            return f"{PREFIX}addresses the requester ({m.group(0)!r}) instead of the reader"
    return None


def non_post_reason_for_markdown(text: str) -> str | None:
    """``non_post_reason`` for a whole writer post (``blog_post.md``): title and body come from ``split_post``.

    Text without a ``**Title:**`` (or ``# ``) header has no title, so it is never a post."""
    from pipeline.publish.post_text import split_post  # noqa: PLC0415  (lazy: pipeline.publish imports more)

    post = split_post(text or "")
    return non_post_reason(post.title, post.body)
