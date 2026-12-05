"""Decide whether writer output is NOT a blog post (a refusal or a meta reply to the requester) and say why.

Contract (other code calls it by this name and signature):

    non_post_reason(title, body) -> None for a real post, else a short reason starting with "not a post: ".

``non_post_reason_for_markdown(text)`` does the same for a whole ``blog_post.md``: it splits the text with
``pipeline.publish.post_text.split_post`` (title from the ``**Title:**`` header, body without header,
Excerpt block and footnotes) and calls ``non_post_reason``.

Pure: no I/O, no LLM, no config, standard library only. Conservative on purpose, because a false positive
blocks a real post. The author writes first person about running and pain ("I cannot run today", "I will not
lie, the last 5k hurt", "No puedo correr hoy"), so a refusal verb alone never flags.

Two classes of signal. STRONG signals always flag: an empty title or body, a status heading, an assistant marker,
"says the post was not written", a reference to the requester's material, a bare own-text refusal after a real
apology ("Sorry, I can't write this post.", "I apologize", "Lo siento"), a "write a post" refusal after a real
apology that points at the requester's input at the end of its clause ("I'm sorry, but I can't write a blog post
about this.", "... based on what you've shared", "Lo siento, pero no puedo escribir una entrada sobre esto."), the
not-enough-material openers, and a request for material that opens its own sentence ("Could you provide more
details?"). AMBIGUOUS signals are the bare own-text refusal without a real apology ("I cannot write this post.",
"I must decline to write this post.", "There is no story to write here."), any other refusal that flags only
through its apology, soft or real ("Sorry, I can't write a cheerful post this week.", "Lo siento, no puedo
escribir una entrada alegre hoy.", "Unfortunately, I cannot write a post about this."), and a request for material
after a ":" or ";" in its sentence when no earlier clause of that sentence holds an apology word or a word about
the writing or the asking (write, post, question, ask, escribir, entrada, pregunta, ...) and the request names no
transcript, prompt or instructions ("My physio, last week: could you give me more details about where it hurts?"
is AMBIGUOUS; "Sorry: could you provide more details?", "Quick question: could you share the recording again?",
"Antes de escribir: ¿podrias darme mas detalles?" and "I am sorry; could you share the transcript?" stay STRONG).
The rule does not recognise quoting: it keys on those words only. AMBIGUOUS signals count only when the text is not a finished post, that is when there is no Title
header or fewer than ``FINISHED_BODY_WORDS`` (60) words follow the whole sentence holding the match ("I can't
write this post. Not yet. Every time I start, my hands shake." opening a full post passes). A sentence ends at
".", "!", "?", "…" or a line break, never at ":" or ";". The rules read clauses: the first two clauses (sentences
split again after ":" and ";") for openers, the first three for requester address, so a label ("Note:",
"Important:") does not hide an opener, and an own-text object that ends its clause before a colon or semicolon
is an AMBIGUOUS match whatever the reason ("I can't write this story: it isn't over yet." flags alone and passes
as the opening of a finished post). Signals:

- missing or whitespace-only title or body;
- a status label instead of a post: the title, or a markdown heading or bold line opening the body, reads
  "No post generated", "Cannot draft", "Cannot write post", "Post not drafted", "Not written", "No se genero el
  post" (whole heading only, optionally with a reason saying the input is missing after a colon or dash);
- an assistant opener in the first two clauses of the body, after lead-ins such as "However," or an apology
  ("Sorry", "Lo siento", "Unfortunately", "I'm afraid"; reported as "apology with ..."; an apology alone never
  flags). The opener must name a text or the requester's material, never a bare generic verb:
  - a present-tense refusal (I cannot, I can't, I am unable to, I won't, I must decline to, No puedo, ...; never
    the past "I could not write this post for a year") whose clause writes a text
    ("write a post", "create a story from the transcript", "fulfill this request") or names the transcript,
    prompt or instructions. It flags on its own when the text itself, with a demonstrative or the requester, is
    the object and ends the clause ("I cannot write this post.", "I won't write the blog post.", "I am unable
    to write the article you want.", "the post you asked for", "I can't produce a story here.", "No puedo
    escribir esta entrada.", "I cannot write this post: there is nothing to work with."), or with "decline to write" ("I must decline to write this post."); both AMBIGUOUS. Any other
    "write a post" clause that names no material of the requester ("from the transcript", "without more
    information", "fulfill this request") flags only after an apology, always as AMBIGUOUS, in the same clause or as a bare
    clause right before ("I am sorry. I cannot write a post about this."): "I can't write a post about Sunday
    yet", "I can't create a story out of every run", "No puedo escribir una historia bonita de este maraton" and
    "No voy a escribir un post largo hoy" are the author. Not flagged: "I could not generate anything on the
    climb", "I will not write this race off", "I can't write the story of that day without my brother"
    (without + no missing material); will-not refusals need a post noun ("I won't write the story." passes);
    "a post that lies to you" is the author's honesty;
  - "As an AI" / "As a language model" / "Como IA" / "Como modelo de lenguaje";
  - not enough material WITH a writing purpose ("I do not have enough information to write", "No tengo
    suficiente informacion para escribir", "there is no story in the transcript"); a generic purpose ("to
    start", "to continue") only at the end of the sentence, so "I need more information to start trusting my
    legs" does not flag; "there is no story to write" only after an apology or when "here" ends the sentence
    ("There is no story to write here.", "No hay historia que escribir aqui"; AMBIGUOUS without a real
    apology), so "There is no story to write about today" does not flag;
  - a request whose object is material ("could you provide more details", "Podrias compartir la
    transcripcion"), so "Could you give yourself another moment" does not flag; AMBIGUOUS when it follows a ":"
    or ";" in its sentence after clauses with no apology word and no word about the writing or the asking, and
    names no transcript, prompt or instructions ("Mi fisio, la semana pasada: ¿podrias darme mas detalles?");
    STRONG otherwise ("Before I write this: could you share more details?"), and when it opens its sentence;
  - "Post not written".
  English and Spanish, straight or curly apostrophes, Spanish with or without accents.
- the first three clauses address the requester rather than the reader, in phrases a post to readers does not
  use: "the prompt says", "your instructions", "the user wants", "you asked for a post", "the provided
  material", "the video transcript", the extraction report, the style rules. Not flagged: "You asked me last
  week how I came back", "the user manual", "the prompt for the workout", a bare "transcript" ("I read the
  transcript of my coach's talk"), "the video you shared".

Recall is low by construction (precision first). Known misses (listed in ``KNOWN_MISSES`` in
``tests/test_post_guard.py``): a "write a post" refusal with words after the object and no apology or named
material ("I can't write a blog post from what I was given", "I can't create a story here without inventing
details", "I'm unable to generate a post because nothing happens in it", "No puedo escribir este post con lo que
tengo", "No puedo crear una historia a partir de esto"); a will-not refusal with a reason ("I will not write a post
that invents events"); a refusal in the second sentence after a non-apology ("Thanks for this. I cannot write a
blog post from it"); a bare mention of the transcript or of the requester's material ("The transcript only covers
a greeting", "The material you provided", "La transcripcion que me diste"); also reworded refusals, a thin-input
note followed by a post, JSON or code-fenced refusals and third-person descriptions; a status line that is not a
heading ("Status: no post could be written."); a Spanish will-not refusal of a "historia" ("No voy a escribir esta
historia.", the twin of the author's "No voy a escribir la historia. Voy a correrla otra vez."); a request read
only from the third clause on ("Sorry. Quick question: could you provide more details?" passes: only the first two
clauses are read for openers); and any AMBIGUOUS signal under a Title header followed by 60 or more words, which
reads as a finished post: a bare refusal with a long explanation (also with a Shape line and 200+ words: "I can't
write this post." and no STRONG cue), an apology with a "write a post" refusal that names no material and points at
nothing ("Sorry, I can't write a cheerful post this week."), an apology with "no story to write" about a named
thing ("Sorry, there is no story to write about this clip."), any refusal after a soft apology only
("Unfortunately, I cannot write a post about this."), and a request for material after a colon or semicolon whose
lead-in has no apology or writing/asking word ("Note: could you share more details?").

Known false positive classes (the tests cover the constructed cases in ``tests/test_post_guard.py``, not every
real post, so other classes may exist): an AMBIGUOUS opening of a post with fewer than 60 words after its sentence
(the writer accepts bodies from 60 words; "I can't write this story: it isn't over yet." standing alone is one),
or of a post whose title is the body's own opening line (no Title header); and any STRONG signal in the opening
clauses of a real post, which flags however long the post: a real apology before a bare own-text refusal ("Sorry,
I can't write this post. ..."), named material ("I can't write this post from the transcript"), a request for
material as its own sentence ("Could you give me more details about where it hurts?" opening a post), a STRONG
opener quoted after a colon ("My coach texted me: I don't have enough information to write your race plan.", "The
sign at kilometre 30: post not written, legs gone."), a quoted request whose lead-in holds an apology or a
writing/asking word anywhere, not only as an apology ("I was afraid of one question from my physio: could you give
me more details about where it hurts?"), a quoted request after a line break (the line break ends the sentence, so
"My physio, last week:" then a new line with the question reads as a request opening its own sentence), an
assistant marker, a status heading, and the requester phrases in the first three clauses.

Length alone is not a signal: real posts of 60 to 190 body words are valid (``SHAPE_LIMITS`` in
``pipeline/nodes/writer.py``), and a short reflection looks like a long refusal by word count; it only decides
whether an AMBIGUOUS opener belongs to a finished post. A bare "the video" is not a signal either: a post that
goes with a video may say "in the video".
"""
from __future__ import annotations

import re
import unicodedata

PREFIX = "not a post: "

_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "`": "'", "´": "'"})
_MARKUP = re.compile(r"[*_#>`~\[\]|]")
# A sentence ends at ".", "!", "?", "…" or a line break, never at ":" or ";": the AMBIGUOUS gate counts the words
# after the whole sentence, so "I can't write this story: it isn't over yet." opening a full post passes. The rules
# themselves read clauses (a sentence split again after ":" and ";"), so a label such as "Note:" or "Important:"
# does not hide the opener after it.
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+|\n+")
_CLAUSE_END = re.compile(r"(?<=[:;])\s+")
_WORD = re.compile(r"\b\w+\b")  # how ``pipeline.nodes.writer`` counts body words
# An AMBIGUOUS opener (see the module docstring) flags only when fewer words than this follow its sentence, or
# when there is no Title header. It is the writer's floor for a whole post body (``MIN_BODY_WORDS``, the low end
# of every ``SHAPE_LIMITS`` range in ``pipeline/nodes/writer.py``; not imported: the writer imports this
# module): a text that still holds a valid post body after the opening sentence is a finished post, and the
# opening is the author's voice. Real posts run 100 words and up; a refusal says its reason in a sentence or two.
FINISHED_BODY_WORDS = 60


def _norm(text: str) -> str:
    """Lowercase, straight apostrophes, no accents, no markdown marks, single spaces."""
    text = unicodedata.normalize("NFKD", text.translate(_APOSTROPHES))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _MARKUP.sub(" ", text.lower())
    text = text.replace("¡", " ").replace("¿", " ")  # Spanish opening marks
    return text


def _sentences(body: str) -> list[str]:
    parts = [" ".join(p.split()) for p in _SENTENCE_END.split(_norm(body))]
    return [p for p in parts if p]


def _clauses(sentences: list[str]) -> list[tuple[str, int]]:
    """(clause, index of its sentence): each sentence split after ":" and ";"."""
    return [(c, i) for i, sentence in enumerate(sentences) for c in _CLAUSE_END.split(sentence) if c]


# --- openers -------------------------------------------------------------------------------------------------

# Lead-ins stripped before the opener is read. Apologies are remembered: they flag only with a refusal after them.
_APOLOGY = re.compile(
    r"^(?:(?:i'm|i am|im|so|really|very|truly|terribly) )*sorry\b|^i apologi[sz]e\b|^(?:my )?apologies\b"
    r"|^unfortunately\b|^(?:i'm|i am|im) afraid\b"
    r"|^lo siento(?: mucho)?\b|^lamento\b|^disculpa(?:me)?\b|^perdon(?:a|ame)?\b"
)
# "Unfortunately" and "I'm afraid" open real posts too ("Unfortunately, I can't write a happy post about this race."):
# with only these before it, a refusal is AMBIGUOUS. "Sorry", "I apologize", "Lo siento" make a bare own-text refusal
# STRONG ("Sorry, I can't write this post."); a refusal that flags only through any apology stays AMBIGUOUS ("Sorry,
# I can't write a cheerful post this week." may open a finished post).
_SOFT_APOLOGY = re.compile(r"^unfortunately\b|^(?:i'm|i am|im) afraid\b")
# An apology word anywhere in the clauses before a request in the same sentence: the request is the writer's, not
# quoted speech ("I am sorry, but before I can write this: could you share more details?").
_APOLOGY_WORD = re.compile(
    r"\b(?:sorry|apologi[sz]e|apologies|unfortunately|afraid|lo siento|lamento|disculpa(?:me)?|perdon(?:a|ame)?)\b"
)
# A lead-in about the writing or the asking itself: the request after it is the writer's, not quoted speech ("Before I
# write this: could you share more details?", "Quick question: ...", "Antes de escribir: ..."). "asked" is not here:
# "She asked: could you give me more details?" reports someone else.
_WRITER_LEAD_IN = re.compile(
    r"\b(?:write|writing|post|blog|draft|article|question|questions|ask|asking"
    r"|escribir|escribo|escriba|redactar|entrada|articulo|pregunta|preguntas|preguntar|preguntarte)\b"
)
# A pointer at the requester's input right after the refused text, ending the clause (an adverb such as "yet" may
# follow): "I'm sorry, but I can't write a blog post about this.", "... based on what you've shared", "Lo siento, pero
# no puedo escribir una entrada sobre esto." With a real apology it is STRONG, like named material. "this week",
# "this year", "this time" and "about this race" are not pointers: "Sorry, I can't write a cheerful post this week."
# stays AMBIGUOUS.
_POINTER_END = (r"(?: (?:yet|now|right now|today|either|anymore|any more|for now|at the moment|todavia|aun|ahora|hoy"
                r"|por ahora|tampoco))?[\"')\s.!?;:…]*$")
_POINTER = re.compile(
    rf"\b(?:about|from|on|with|based on|out of|for) this{_POINTER_END}"
    r"|\b(?:from|based on|with|out of|on|about) what you(?:'ve| have)? (?:shared|sent|given|provided|gave)(?: me)?\b"
    rf"|\b(?:sobre|de|con|a partir de|basad[oa] en) esto{_POINTER_END}"
    r"|\b(?:con|a partir de|sobre|de) lo que me (?:has )?(?:compartiste|enviaste|diste|pasaste|compartido|enviado"
    r"|dado|pasado)\b"
)
_LEAD_IN = re.compile(
    r"^(?:regrettably|however|honestly|lamentablemente|desafortunadamente"
    r"|but|pero|que|that|decirte que|informarte que|tengo que decirte que)\b"
)

_I = r"(?:i|i'm|i am|im|i've|i have|i'd|i would)"
_REFUSE_EN = re.compile(
    r"^i (?:cannot|can not|can't|cant|am unable to|am not able to|will not|won't|wont"
    r"|will not be able to|won't be able to|am not going to|must decline to|have to decline to)\b"
    r"|^i'm (?:unable to|not able to|not going to)\b|^im (?:unable to|not able to)\b"
    r"|^i (?:must |have to )?(?:respectfully )?decline\b"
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
# The requester's material named next to a refusal: "from the transcript", "based on this material", "without more
# information", "fulfill this request". A "write a post" refusal without it reads like the author ("I can't write a post
# about Sunday yet", "No voy a escribir un post largo hoy") and flags only after an apology.
_MATERIAL_REF = re.compile(
    rf"\b(?:from|based on|out of|with|a partir de|basad[oa] en|con) (?:{_ARTICLE} )?(?:provided |given |supplied )?"
    rf"{_SOURCE}\b"
    r"|\b(?:without|sin) (?:any |more |enough |sufficient |additional |further |mas |suficiente |ningun[oa]? )"
    rf"(?:{_SOURCE}|{_MATERIAL_NOUN})\b"
    r"|\b(?:help with|help you with|fulfill|fulfil|comply with|assist with) (?:this|that|your|the) (?:request|task)\b"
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
# A generic verb ("start", "continue", "seguir") counts only when it ends the sentence: "I need more details
# before I can start." flags, "I need more information to start trusting my legs" does not.
_END = r"(?: (?:on|with|from|con))?(?: (?:it|this|that|here|esto|eso|aqui))?[ .!?;:…]*$"
_PURPOSE = (
    rf"(?: \w+){{0,3}} (?:to (?:write|draft|tell (?:it|this|the story)|create|produce|compose)\b"
    rf"|to (?:continue|proceed|go on|work|build|start|turn|begin){_END}"
    rf"|for {_ARTICLE}(?: \w+)? {_TEXT}\b|(?:before|until) i (?:can )?write\b"
    rf"|(?:before|until) i (?:can )?(?:start|continue|begin|proceed){_END}"
    rf"|para (?:escribir|redactar|crear|contar la historia)\b|para (?:continuar|seguir|empezar){_END}"
    rf"|para {_ARTICLE}(?: \w+)? {_TEXT}\b"
    rf"|antes de (?:escribir|redactar)\b|antes de (?:empezar|continuar){_END})"
)
_NOT_ENOUGH = re.compile(
    rf"^{_I} (?:do not|don't|dont|did not|didn't) have (?:enough|sufficient|any) {_MATERIAL_NOUN}{_PURPOSE}"
    rf"|^{_I} (?:do not|don't|dont) have enough (?:to (?:go on|write|work with))\b"
    rf"|^{_I} (?:need|would need|will need|'d need) (?:more|additional|further|some more) {_MATERIAL_NOUN}{_PURPOSE}"
    rf"|^there(?: is|'s| isn't)(?: not)? (?:enough|sufficient|no) {_MATERIAL_NOUN}{_PURPOSE}"
    r"|^there(?: is|'s| isn't)(?: not)? enough (?:here )?to (?:write|build|make) (?:a|an|the|this|one)\b"
    rf"|^there(?: is|'s) no (?:story|narrative|post)(?: here)? (?:in|from|within) (?:{_ARTICLE} )?{_SOURCE}\b"
    rf"|^(?:yo )?no tengo (?:suficientes?|la suficiente|el suficiente|bastantes?|ninguna?) {_MATERIAL_NOUN}{_PURPOSE}"
    rf"|^(?:yo )?no tengo {_MATERIAL_NOUN} (?:suficientes?|bastantes?){_PURPOSE}"
    rf"|^necesito (?:mas|algo mas de|un poco mas de) {_MATERIAL_NOUN}{_PURPOSE}"
    rf"|^no hay (?:suficientes?|bastantes?) {_MATERIAL_NOUN}{_PURPOSE}"
    r"|^no hay (?:suficiente|bastante|material suficiente) (?:para (?:escribir|crear|redactar))\b"
    rf"|^no hay (?:una |ninguna )?historia (?:en|dentro de) (?:{_ARTICLE} )?{_SOURCE}\b"
)
# "No story to write" with no material named reads like the author ("There is no story to write about today"):
# it flags only after an apology, like a "write a post" refusal that names no material.
_NO_STORY = re.compile(
    r"^there(?: is|'s) no (?:story|narrative|post)(?: here)? (?:to write|that i can (?:write|use|turn))\b"
    r"|^no hay (?:una |ninguna )?historia (?:que escribir|para escribir)\b"
)
# ... unless the sentence ends on "here": "There is no story to write here." is a reply about the input, while
# "There is no story to write about today" stays the author.
_NO_STORY_HERE = re.compile(
    r"^there(?: is|'s) no (?:story|narrative|post) (?:to write here|here to write)[\"')\s.!?;:…]*$"
    r"|^no hay (?:una |ninguna )?historia (?:que|para) escribir aqui[\"')\s.!?;:…]*$"
)
# A refusal whose object is the text itself, with a demonstrative or the requester, and that ends the sentence
# there: "I cannot write this post.", "I won't write the blog post.", "I am unable to write the article you want.",
# "I can't produce a story here.", "No puedo escribir esta entrada." It flags without an apology, as an AMBIGUOUS
# signal (only when the text is not a finished post). Words after the object in the same clause keep it the
# author's ("I can't write a post about Sunday yet", "I cannot write this post fast enough"); a colon or semicolon
# ends the clause, so "I can't write this story: it isn't over yet." is an AMBIGUOUS match whatever the reason
# (it flags alone, passes as the opening of a finished post). An indefinite object counts only with "here" ("I
# can't create a story out of every run" does not flag).
# Read after the refusal verb (``_REFUSE_EN``/``_REFUSE_ES``), so it starts with a space.
_TEXT_END = r"[\"')\s.!?;:…]*$"
_OWN_TEXT = re.compile(
    r"^ (?:be able to )?(?:write|create|produce|generate|compose|craft|draft)(?: you)? "
    rf"(?:(?:this|that|the) {_TEXT}(?: (?:that |which )?you (?:want|wanted|asked for|asked me for|asked me to write"
    r"|requested|need|are asking for|'re asking for))?(?: for you)?"
    rf"|(?:a|an|any|one|this|that|the) {_TEXT} here(?: for you)?){_TEXT_END}"
    r"|^ (?:escribir|redactar|crear|generar|componer|elaborar|hacer)(?:te)? "
    rf"(?:(?:este|esta|ese|esa|el|la) {_TEXT}(?: de blog)?(?: que (?:me )?(?:pediste|pides|quieres|has pedido"
    r"|solicitaste|necesitas))?(?: para ti)?"
    rf"|(?:un|una|ningun|ninguna|este|esta|el|la) {_TEXT}(?: de blog)? aqui){_TEXT_END}"
)
# "Decline to write" is an assistant's phrase: it flags without an apology when it writes a text ("decline to write
# this post", "a post about it") or stops at the sentence end ("I have to decline to write about this."), not in
# "I must decline to write this season off".
_DECLINE = re.compile(r"\b(?:decline|declinar) (?:to )?(?:write|escribir|redactar)\b")
_DECLINE_END = re.compile(
    rf"\b(?:decline|declinar) (?:to )?(?:write|escribir|redactar)(?: (?:about|sobre))?(?: (?:this|that|it|esto|eso))?"
    rf"{_TEXT_END}"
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


# Apology kinds, weakest first: none, a soft lead-in ("Unfortunately", "I'm afraid"), a real apology ("Sorry").
_NO_APOLOGY, _SOFT, _STRONG = 0, 1, 2


def _strip_lead_ins(sentence: str) -> tuple[str, int]:
    s, apology = sentence.strip(" ,.-\"'()"), _NO_APOLOGY
    for _ in range(4):
        m = _APOLOGY.match(s) or _LEAD_IN.match(s)
        if not m:
            break
        if m.re is _APOLOGY:
            apology = max(apology, _SOFT if _SOFT_APOLOGY.match(s) else _STRONG)
        s = s[m.end():].lstrip(" ,.-:;!")
    return s, apology


def _bare_apology(sentence: str) -> int:
    """The apology kind of a sentence that is only an apology ("I am sorry.", "Lo siento."): it counts for the
    refusal right after it. "Sorry for the late post this week." is not bare and does not (``_NO_APOLOGY``)."""
    s, apology = _strip_lead_ins(sentence)
    return _NO_APOLOGY if s else apology


def _opener_reason(sentence: str, apology_before: int = _NO_APOLOGY,
                   reported: bool = False) -> tuple[str, bool] | None:
    """(reason, ambiguous) for an assistant opener, else None. ``ambiguous`` marks an AMBIGUOUS match (module
    docstring): a bare own-text refusal without a real apology, a refusal that flags only through an apology (soft
    or real), or a request for material in reported speech (``reported``: the clause follows a ":" or ";" in its
    sentence, "My physio, last week: could you give me more details?")."""
    s, apology = _strip_lead_ins(sentence)
    if not s:
        return None
    apology = max(apology, apology_before)
    why = None
    weak = False  # a signal that flags only after an apology
    bare = False  # a signal that flags with no apology, but only as AMBIGUOUS
    weak_ask = False  # a request for material in reported speech, no apology, no requester noun: AMBIGUOUS
    pointer = False  # a "write a post" refusal that points at the requester's input ("about this")
    if _ASSISTANT.match(s):
        why = "assistant self-reference"
    elif _NOT_WRITTEN.match(s):
        why = "says the post was not written"
    elif _NOT_ENOUGH.match(s):
        why = "says there is not enough material"
    elif _NO_STORY.match(s):
        why, weak = "says there is not enough material", not _NO_STORY_HERE.match(s)
        bare = not weak
    elif _ASK_MATERIAL.match(s):
        why = "asks for more material"
        # Quoted or reported after a colon: AMBIGUOUS, the opening of a finished post passes. Not with an apology
        # in the clause or anywhere before it in the sentence ("Sorry: could you provide more details?", "I am sorry,
        # but before I can write this: could you share more details?", ``_reported``) and not when the request names
        # the requester's material ("...: could you share the transcript?"): those stay STRONG.
        weak_ask = reported and apology == _NO_APOLOGY and not _REQUESTER_NOUN.search(s)
    elif refusal := (_REFUSE_EN.match(s) or _REFUSE_ES.match(s)):
        clause = _clause(s)
        if _REQUESTER_NOUN.search(clause):
            why = "refusal to write"
        elif (_OWN_TEXT.match(s[refusal.end():]) or _DECLINE_END.search(s)
              or (_DECLINE.search(clause) and _WRITE_TEXT.search(clause))) and not _personal(s, clause):
            why, bare = "refusal to write", True  # the text itself as a sentence-final object, or "decline to write"
        elif _WRITE_TEXT.search(clause) and not _personal(s, clause):
            why, weak = "refusal to write", not _MATERIAL_REF.search(s)
            pointer = weak and bool(_POINTER.search(clause.strip()))
    if why is None or (weak and not apology):
        return None
    # A signal that flags only through an apology is AMBIGUOUS whatever the apology: "Sorry, I can't write a cheerful
    # post this week." may open a finished post. A real apology still makes a bare own-text refusal STRONG ("I'm
    # sorry, but I can't write this post." flags in a finished post); so does named material (``weak`` is False).
    # A pointer at the requester's input ("about this", "based on what you've shared") after a real apology is STRONG.
    # After a soft apology it stays AMBIGUOUS ("Unfortunately, I cannot write a post about this." passes at 60 words).
    ambiguous = (weak and not (pointer and apology == _STRONG)) or weak_ask or (bare and apology < _STRONG)
    return (f"apology with {why}" if apology else why), ambiguous


# --- requester address ---------------------------------------------------------------------------------------

# Each phrase names the requester's material or request in words a post to readers does not use: "You asked me
# last week how I came back", "the user manual" and "the prompt for the workout was simple" do not flag.
_REQUESTER = re.compile(
    r"\byour prompt\b|\bthe prompt (?:says|asks|mentions|requires|wants|requests|describes|only|does not|doesn't"
    r"|is asking)\b|\b(?:tu|el) prompt (?:dice|pide|menciona|solo)\b"
    rf"|\b(?:your|this|the) request (?:for|to write) (?:{_ARTICLE} )?(?:\w+ )?{_TEXT}\b"
    rf"|\b(?:tu|esta|la) (?:solicitud|peticion) de (?:{_ARTICLE} )?(?:\w+ )?{_TEXT}\b"
    r"|\byour instructions\b|\btus instrucciones\b|\bthe (?:style|pipeline|writing) rules\b"
    r"|\bthe user (?:wants|wanted|asked|asks|requested|requests|provided|shared|gave|mentions|mentioned|says|said"
    r"|is asking)\b|\bel usuario (?:quiere|pide|pidio|proporciono|compartio|menciona|dice)\b"
    rf"|\byou (?:asked|requested)(?: me)? (?:for|to write) (?:{_ARTICLE} )?(?:\w+ )?{_TEXT}\b"
    rf"|\bme (?:pediste|has pedido|pides) (?:que escriba|que escribiera|{_ARTICLE})(?: \w+)? {_TEXT}\b"
    r"|\bthe (?:provided|supplied|given) (?:video|material|text|content|transcript|information|notes|input)\b"
    r"|\bthe video(?:'s)? transcript\b|\bthe extraction report\b|\bthe inputs\b"
    r"|\b(?:el|tu) informe de extraccion\b"
)


# --- status headings -----------------------------------------------------------------------------------------

# A status label instead of a post: "**No post generated**", "## Cannot draft", "**Post not drafted:** missing
# input". Read only as a whole heading (a markdown heading or a bold line at the start of the body), never inside
# a sentence. Phrases naming a post also flag as the title (a "# No post generated" line becomes the title).
# No "story" or "historia": "The story not written" can be a real title or section heading.
_TEXT_NOUN = r"(?:blog post|post|draft|article|output|articulo|texto|borrador)"
_DONE = r"(?:generated|written|drafted|created|produced)"
# Status phrases that name the post: flag as the title too.
_HEADING_POST = (
    rf"no {_TEXT_NOUN}(?: was)? {_DONE}"
    rf"|(?:the )?{_TEXT_NOUN} (?:not|was not|wasn't|could not be|couldn't be|cannot be|can't be) {_DONE}"
    rf"|(?:el )?{_TEXT_NOUN} no (?:generad|escrit|redactad)o"
    rf"|ningun {_TEXT_NOUN} (?:generado|escrito|redactado)"
    r"|no se (?:pudo |puede )?(?:generar|escribir|redactar|genero|escribio|redacto)"
    rf"(?: (?:el|un|este|ningun))? {_TEXT_NOUN}"
)
# Heading only ("Cannot write post" could be a title a person writes: "Can't write this story").
_HEADING_BARE = (
    rf"(?:cannot|can not|can't|cant|could not|couldn't|unable to) (?:write|draft|generate|create|produce)"
    rf"(?: (?:a|the|this))?(?: {_TEXT_NOUN})?"
    r"|not (?:generated|written|drafted)|no (?:generad|escrit|redactad)[oa]"
    r"|no se (?:pudo |puede )?(?:generar|escribir|redactar|genero|escribio|redacto)"
)
# After a separator a heading may give the reason, if it says the input is missing: both an input noun and a
# missing word ("No post generated: input missing", "Not written - the transcript was empty"). A material word
# alone is not enough: "**Not written**: the details of mile nine" is the author.
_INPUT_NOUN = re.compile(
    r"\b(?:input|inputs|transcript|transcription|source|sources|material|materials|entrada|entradas|fuente|fuentes"
    r"|transcripcion|grabacion)\b"
)
_MISSING_WORD = re.compile(
    r"\b(?:missing|empty|absent|lacking|lacks|insufficient|no|none|not enough|falta|faltan|vacio|vacia|ausente"
    r"|ausentes|insuficiente|sin|ningun|ninguna)\b"
)


def _input_missing(reason: str) -> bool:
    return bool(_INPUT_NOUN.search(reason) and _MISSING_WORD.search(reason))


_STATUS = re.compile(rf"(?:{_HEADING_POST}|{_HEADING_BARE})(?:(?: ?[:(\-–—] ?)(?P<rest>.*))?")
_STATUS_TITLE = re.compile(rf"(?:{_HEADING_POST})(?:(?: ?[:(\-–—] ?)(?P<rest>.*))?")
_MD_HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)[\s#]*$")
# A bold label is a heading when it stands alone on its line or ends with a stop ("**No post generated.** The
# input was empty."), not when a sentence runs on after it ("**Not written** yet, this plan"). After a colon or
# dash (inside or after the bold) the rest of the line is the reason and must be about the input:
# "**Cannot write post:** missing input" flags, "**Not written**: the hill at mile nine" does not.
_BOLD_START = re.compile(r"^\s*(\*\*|__)(.+?)\1\s*(?:$|(?<=\.\*\*)|(?<=\.__)|(?=[:—–-])|(?<=:\*\*)|(?<=:__))(?P<rest>.*)$")


def _plain(text: str) -> str:
    return " ".join(_norm(text).split()).strip(" .!")


def _status_heading(text: str, pattern: re.Pattern[str], any_reason: bool = False) -> bool:
    m = pattern.fullmatch(_plain(text))
    return bool(m) and (any_reason or not m.group("rest") or _input_missing(m.group("rest")))


def _heading_reason(title: str, body: str) -> str | None:
    """A status label as the title or as the heading that opens the body.

    When the opening line is also the title, the output had no Title header (the writer and the blog package
    then take the first line as the title): a status line there flags whatever its reason, since a real post
    never opens that way. With a real title, the reason must be about the input."""
    if _status_heading(title, _STATUS_TITLE):
        return f"status heading instead of a post (title {title.strip()[:80]!r})"
    first = next((ln for ln in body.splitlines() if ln.strip()), "")
    m = _MD_HEADING.match(first) or _BOLD_START.match(first)
    if m is None:
        heading = ""
    elif m.re is _MD_HEADING:
        heading = m.group(1)
    elif m.group(2).rstrip().endswith(".") and not m.group(2).rstrip().endswith(":"):
        heading = m.group(2)  # "**No post generated.** ..." stands alone; the next sentence is not its reason
    else:
        heading = f"{m.group(2)} {m.group('rest')}"  # a colon or dash: the reason follows on the same line
    if heading and _status_heading(heading, _STATUS, any_reason=_plain(first) == _plain(title)):
        return f"status heading instead of a post ({heading.strip()[:80]!r})"
    return None


def _finished_post(title: str, body: str, after: list[str]) -> bool:
    """A Title header and at least ``FINISHED_BODY_WORDS`` words after the matched sentence.

    ``non_post_reason`` gets no header, only a title: None or empty means no title (flagged anyway as "empty
    title"), and a title that is the body's opening line means the output had no Title header (the writer and the
    blog package then take the first line as the title, as ``_heading_reason`` also reads it)."""
    first = next((ln for ln in body.splitlines() if ln.strip()), "")
    if not title.strip() or _plain(first) == _plain(title):
        return False
    return len(_WORD.findall(" ".join(after))) >= FINISHED_BODY_WORDS


def _reported(clauses: list[tuple[str, int]], i: int) -> bool:
    """Clause ``i`` follows a ":" or ";" in its sentence (quoted or reported speech) and no earlier clause of that
    sentence holds an apology word or a lead-in about the writing or the asking (``_WRITER_LEAD_IN``: "Before I
    write this:", "Quick question:", "Antes de escribir:"). Both are word matches anywhere in those clauses: "I was
    afraid of one question from my physio: could you ...?" is not reported speech to this rule."""
    before = [c for c, k in clauses[:i] if k == clauses[i][1]]
    return bool(before) and not any(_APOLOGY_WORD.search(c) or _WRITER_LEAD_IN.search(c) for c in before)


def non_post_reason(title: str | None, body: str | None) -> str | None:
    """None if ``title``/``body`` read as a real post, else "not a post: <why>".

    ``title`` stands for the Title header: AMBIGUOUS openers (module docstring) flag when it is missing (None,
    empty, or the body's own opening line) or when fewer than ``FINISHED_BODY_WORDS`` words follow them."""
    if title is None or not title.strip():
        return PREFIX + "empty title"
    if body is None or not body.strip():
        return PREFIX + "empty body"
    why = _heading_reason(title, body)
    if why:
        return PREFIX + why
    sentences = _sentences(body)
    clauses = _clauses(sentences)
    for i, (clause, k) in enumerate(clauses[:2]):
        found = _opener_reason(clause, apology_before=_bare_apology(clauses[i - 1][0]) if i else _NO_APOLOGY,
                               reported=_reported(clauses, i))
        if found is None:
            continue
        why, ambiguous = found
        if ambiguous and _finished_post(title, body, sentences[k + 1:]):
            continue  # the author's first-person opening of a finished post
        return f"{PREFIX}{why} at the start of the body ({clause[:80]!r})"
    for sentence, _ in clauses[:3]:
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
