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
- an assistant opener in the first two sentences of the body: a refusal verb whose clause is about writing
  (write, create, generate, ... a post, story, article), an apology that leads into one, "As an AI" /
  "As a language model", "I do not have enough information/material/context", "there is no story in the
  transcript", a request for more material ("could you provide more details"); English and Spanish, straight
  or curly apostrophes, Spanish with or without accents;
- the first three sentences address the requester rather than the reader: the transcript, the prompt, your
  request, your instructions, the user, "you asked", "the material you provided", "el transcript",
  "la transcripcion que me diste", the extraction report, the style rules.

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
    r"^i (?:cannot|can not|can't|cant|could not|couldn't|am unable to|am not able to|will not|won't|wont"
    r"|will not be able to|won't be able to|am not going to|must decline to|have to decline to)\b"
    r"|^i'm (?:unable to|not able to|not going to)\b|^im (?:unable to|not able to)\b"
    r"|^i (?:must|have to) decline\b"
)
_REFUSE_ES = re.compile(
    r"^(?:yo )?no (?:puedo|poder|podre|podria|voy a|me es posible|soy capaz de)\b|^me es imposible\b"
    r"|^debo (?:rechazar|declinar)\b"
)
# The refusal clause must be about producing text, not about running.
_WRITE_VERB = re.compile(
    r"\b(?:write|writing|create|creating|produce|producing|generate|generating|compose|composing|craft|crafting"
    r"|draft|drafting|fulfill|fulfil|comply|assist|help with|help you with"
    r"|escribir|escribirlo|escribirla|redactar|redactarlo|crear|generar|componer|elaborar|ayudarte con|cumplir)\b"
)
_TEXT_NOUN = re.compile(
    r"\b(?:post|blog|story|article|essay|piece|entry|text|content|anything|something|this|that"
    r"|request|task|based on|from|for you"
    r"|entrada|articulo|historia|relato|texto|contenido|nada|algo|esto|eso|solicitud|peticion|tarea|basado"
    r"|basada|a partir|para ti)\b"
)
_MATERIAL_NOUN = (
    r"(?:information|info|material|materials|context|details|detail|content|substance"
    r"|informacion|contexto|detalles|contenido)"
)
_REQUESTER_NOUN = re.compile(
    r"\b(?:transcript|transcripts|transcription|transcripcion|transcripciones|prompt|instructions|instrucciones"
    r"|request|solicitud|peticion|inputs|" + _MATERIAL_NOUN[3:-1] + r")\b"
)

_ASSISTANT = re.compile(
    r"^as an? (?:ai|a\.i\.|artificial intelligence|language model|large language model|ai language model"
    r"|ai model|ai assistant|assistant|llm)\b"
    r"|^como (?:una? )?(?:ia|inteligencia artificial|modelo de lenguaje|modelo de ia|asistente)\b"
)
_NOT_ENOUGH = re.compile(
    rf"^{_I} (?:do not|don't|dont|did not|didn't) have (?:enough|sufficient|any) {_MATERIAL_NOUN}\b"
    rf"|^{_I} (?:do not|don't|dont) have enough (?:to (?:go on|write|work with))\b"
    rf"|^{_I} (?:need|would need|will need|'d need) (?:more|additional|further|some more) {_MATERIAL_NOUN}\b"
    rf"|^there(?: is|'s| isn't)(?: not)? (?:enough|sufficient|no) {_MATERIAL_NOUN}\b"
    r"|^there(?: is|'s| isn't)(?: not)? enough (?:here )?to (?:write|build|make|go on)\b"
    r"|^there(?: is|'s) no (?:story|narrative|post)(?: here)? (?:in|from|within|to (?:tell|write))\b"
    r"|^there(?: is|'s) no (?:story|narrative) (?:here )?(?:that i can)\b"
    rf"|^(?:yo )?no tengo (?:suficientes?|la suficiente|el suficiente|bastantes?|ninguna?) {_MATERIAL_NOUN}\b"
    rf"|^(?:yo )?no tengo {_MATERIAL_NOUN} (?:suficientes?|bastantes?)\b"
    rf"|^necesito (?:mas|algo mas de|un poco mas de) {_MATERIAL_NOUN}\b"
    rf"|^no hay (?:suficientes?|bastantes?) {_MATERIAL_NOUN}\b"
    r"|^no hay (?:suficiente|bastante|material suficiente) (?:para (?:escribir|crear|redactar))\b"
    r"|^no hay (?:una |ninguna )?historia (?:en|que contar|que escribir|para)\b"
)
_ASK_MATERIAL = re.compile(
    r"^(?:could|can|would|will) you (?:please )?(?:provide|share|send|give|supply|clarify)\b"
    r"|^please (?:provide|share|send|supply|give me)\b"
    r"|^if you (?:can|could) (?:please )?(?:give|provide|share|send|supply)\b"
    r"|^(?:podrias|puedes|podria|puede|podrian) (?:por favor )?(?:proporcionar|compartir|enviar|darme|pasarme"
    r"|mandarme|aclarar|contarme)\b"
    r"|^por favor,? (?:proporciona|comparte|envia|enviame|pasame|dame|mandame)\b"
    r"|^si (?:me )?(?:puedes|pudieras|podes) (?:darme|proporcionar|compartir|enviar|pasarme|dar|proporcionarme)\b"
)
_ASK_OBJECT = re.compile(
    r"\b(?:" + _MATERIAL_NOUN[3:-1] + r"|transcript|transcription|transcripcion)\b"
    r"|\b(?:more|additional|further|another|fuller|longer|mas|otro|otra)\b.*\b(?:video|story|historia|anecdota"
    r"|anecdote|example|ejemplo|moment|momento|scene|escena)\b"
)
_NOT_WRITTEN = re.compile(
    r"^(?:the )?(?:blog )?(?:post|story|article) (?:not written|was not written|wasn't written|cannot be written"
    r"|can't be written|could not be written|couldn't be written)\b"
    r"|^(?:el )?(?:post|articulo|texto|relato) no (?:escrito|se (?:puede|pudo) escribir)\b"
)


def _clause(sentence: str) -> str:
    """The refusal clause: up to the first comma or a "because/but/without" that starts the reason."""
    return re.split(r",|\b(?:because|since|as|but|porque|ya que|pero|sin)\b", sentence, maxsplit=1)[0]


_MISSING = re.compile(
    r"\b(?:inventing|making up|making things up|fabricating|guessing|more|enough|additional|further"
    r"|inventar|inventarme|mas|suficiente|ningun|ninguna)\b"
)


def _without_ok(sentence: str) -> bool:
    """True when "without X" names an emotion or a person, not missing material ("without crying")."""
    m = re.search(r"\b(?:without|sin)\b(.*)", sentence)
    return bool(m) and not (_REQUESTER_NOUN.search(m.group(1)) or _MISSING.search(m.group(1)))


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
    elif _ASK_MATERIAL.match(s) and _ASK_OBJECT.search(s):
        why = "asks for more material"
    elif _REFUSE_EN.match(s) or _REFUSE_ES.match(s):
        clause = _clause(s)
        about_writing = bool(_WRITE_VERB.search(clause) and _TEXT_NOUN.search(clause))
        about_requester = bool(_REQUESTER_NOUN.search(clause))
        if (about_writing or about_requester) and not _without_ok(s):
            why = "refusal to write"
    if why is None:
        return None
    return f"apology with {why}" if apology else why


# --- requester address ---------------------------------------------------------------------------------------

_REQUESTER = re.compile(
    r"\btranscripts?\b|\btranscription\b|\btranscripcion(?:es)?\b"
    r"|\b(?:the|your|this|tu|el) prompt\b"
    r"|\b(?:your|this) request\b|\b(?:tu|esta) (?:solicitud|peticion)\b|\blo que me (?:pediste|pides)\b"
    r"|\byour instructions\b|\btus instrucciones\b|\bthe (?:style|pipeline|writing) rules\b"
    r"|\bthe user\b|\bel usuario\b"
    r"|(?<!if )(?<!had )\byou (?:asked|requested)\b|\bme (?:pediste|has pedido|pides)\b"
    r"|\byou(?:'ve| have)? (?:provided|supplied)\b|\bthe (?:provided|supplied|given) "
    r"(?:video|material|text|content|transcript|information|notes|input)\b"
    r"|\bthe (?:material|materials|text|content|video|information|notes|clip|recording|input|inputs) "
    r"(?:that )?you (?:provided|shared|sent|gave|supplied|gave me)\b"
    r"|\bthe video(?:'s)? transcript\b|\bthe extraction report\b|\bthe inputs\b"
    r"|\b(?:el|la|los|las) (?:material|texto|contenido|video|informacion|notas|datos) que me "
    r"(?:diste|pasaste|enviaste|compartiste|proporcionaste|has dado|has pasado|has enviado)\b"
    r"|\bque me (?:diste|pasaste|enviaste|compartiste|proporcionaste)\b"
    r"|\bme (?:has )?(?:proporcionado|compartido)\b|\b(?:el|tu) informe de extraccion\b"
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
