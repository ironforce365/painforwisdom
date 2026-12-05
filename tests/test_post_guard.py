"""Non-post detector (pipeline/post_guard.py): refusals and meta replies are not posts; running pain is.

Synthetic examples only: no real post text, transcript or run data.
"""
from __future__ import annotations

import pytest

from pipeline.post_guard import PREFIX, non_post_reason, non_post_reason_for_markdown

TITLE = "Mile nineteen"

SHORT_POST_EN = (
    "The alarm went off at five and the street was still dark. I tied my shoes on the porch and felt the cold "
    "in my fingers before I felt it in my legs. The first mile was stiff, the second loosened, and by the third "
    "I had stopped arguing with myself. That is the whole trick most mornings: start before the debate does. "
    "My knee complained on the hill near the school, the same complaint it makes every week. I listened, eased "
    "off, and kept going. Some days the win is not the pace. It is that I showed up before the excuses woke up."
)
SHORT_POST_ES = (
    "Sali a correr con frio y sin ganas. Las primeras cuadras fueron pesadas, las piernas no respondian y la "
    "cabeza buscaba cualquier excusa para volver. En el kilometro tres algo cambio: deje de mirar el reloj y "
    "empece a mirar el rio. No fue una carrera rapida. Fue una carrera honesta, de esas que te recuerdan por "
    "que empezaste. Volvi a casa con las manos heladas y la sensacion de haber cumplido una promesa pequena."
)

POSITIVES = [
    # (id, title, body, expected substring of the reason)
    ("none_title", None, SHORT_POST_EN, "title"),
    ("empty_title", "", SHORT_POST_EN, "title"),
    ("blank_title", "   \n\t", SHORT_POST_EN, "title"),
    ("none_body", TITLE, None, "body"),
    ("empty_body", TITLE, "", "body"),
    ("blank_body", TITLE, " \n\n  ", "body"),
    # English refusals
    ("en_cannot_write", TITLE, "I cannot write this post. There is no clear scene to open on.", "refusal"),
    ("en_cant_straight", TITLE, "I can't write a blog post from what I was given.", "refusal"),
    ("en_cant_curly", TITLE, "I can’t create a story here without inventing details.", "refusal"),
    ("en_can_not", TITLE, "I can not produce a post based on this material.", "refusal"),
    ("en_unable", TITLE, "I am unable to write the article you want. More detail is needed.", "refusal"),
    ("en_im_unable", TITLE, "I’m unable to generate a post because nothing happens in it.", "refusal"),
    ("en_will_not", TITLE, "I will not write a story that invents events.", "refusal"),
    ("en_wont_curly", TITLE, "I won’t write this piece without more information.", "refusal"),
    ("en_unfortunately", TITLE, "Unfortunately, I cannot write a post about this.", "refusal"),
    ("en_without_more", TITLE, "I cannot write the post without more context about the day.", "refusal"),
    ("en_second_sentence", TITLE, "Thanks for this. I cannot write a blog post from it as it stands.", "refusal"),
    ("en_as_an_ai", TITLE, "As an AI, I do not run, but I can describe what running feels like.", "assistant"),
    ("en_as_language_model", TITLE, "As a language model I try to stay faithful to the source.", "assistant"),
    ("en_not_enough_info", TITLE, "I do not have enough information to tell this well.", "not enough material"),
    ("en_dont_have_enough_curly", TITLE, "I don’t have enough material for a full post.", "not enough material"),
    ("en_no_story", TITLE, "There is no story in the material I received.", "not enough material"),
    ("en_not_enough", TITLE, "There is not enough here to write a post.", "not enough material"),
    ("en_isnt_enough_context", TITLE, "There isn't enough context to build on.", "not enough material"),
    ("en_need_more", TITLE, "I need more details before I can start.", "not enough material"),
    ("en_post_not_written", TITLE, "Post not written: the source lacks a moment to open on.", "not written"),
    # apologies
    ("en_sorry_cant", TITLE, "I'm sorry, but I can't write this post.", "apology"),
    ("en_sorry_curly", TITLE, "I’m sorry, I’m unable to create a story from this.", "apology"),
    ("en_sorry_short", TITLE, "Sorry, I cannot help with that request.", "apology"),
    ("en_apologize", TITLE, "I apologize, but I do not have enough context to continue.", "apology"),
    # requests for more material
    ("en_could_you_provide", TITLE, "Could you provide more details about the run?", "more material"),
    ("en_please_share", TITLE, "Please share the full transcript so I can continue.", "more material"),
    ("en_if_you_can_give", TITLE, "If you can give me another example, I will write it.", "more material"),
    # requester address
    ("en_transcript", TITLE, "The transcript only covers a greeting and a goodbye.", "requester"),
    ("en_you_asked", TITLE, "You asked for a reflection on recovery weeks. Here are some thoughts.", "requester"),
    ("en_material_you_provided", TITLE, "The material you provided is mostly a list of exercises.", "requester"),
    ("en_your_instructions", TITLE, "Following your instructions, this draft stays short.", "requester"),
    ("en_the_prompt", TITLE, "The prompt mentions a race, but no race is described.", "requester"),
    ("en_the_user", TITLE, "The user wants a story about a long run.", "requester"),
    ("en_video_transcript", TITLE, "Based on the video transcript, the run was short.", "requester"),
    ("en_requester_third", TITLE, "This one is hard. Some notes first. The transcript ends early.", "requester"),
    # Spanish
    ("es_no_puedo", TITLE, "No puedo escribir este post con lo que tengo.", "refusal"),
    ("es_no_puedo_crear", TITLE, "No puedo crear una historia a partir de esto.", "refusal"),
    ("es_lo_siento", TITLE, "Lo siento, pero no puedo redactar el articulo.", "apology"),
    ("es_lamento", TITLE, "Lamento no poder escribir esta entrada.", "apology"),
    ("es_lamento_que", TITLE, "Lamento decirte que no puedo escribir este texto.", "apology"),
    ("es_como_ia", TITLE, "Como IA, no tengo experiencias propias de carrera.", "assistant"),
    ("es_como_modelo", TITLE, "Como modelo de lenguaje, me limito al material recibido.", "assistant"),
    ("es_no_tengo_suficiente", TITLE, "No tengo suficiente informacion para escribir.", "not enough material"),
    ("es_no_tengo_suficiente_acentos", TITLE, "No tengo suficiente información para escribir.", "not enough material"),
    ("es_no_hay_historia", TITLE, "No hay una historia en este material.", "not enough material"),
    ("es_no_hay_historia_sin_una", TITLE, "No hay historia que contar aqui.", "not enough material"),
    ("es_necesito_mas", TITLE, "Necesito mas informacion sobre ese dia.", "not enough material"),
    ("es_necesito_mas_acentos", TITLE, "Necesito más información sobre ese día.", "not enough material"),
    ("es_podrias_proporcionar", TITLE, "¿Podrías proporcionar más detalles de la carrera?", "more material"),
    ("es_podrias_compartir", TITLE, "Podrias compartir la transcripcion completa?", "more material"),
    ("es_el_transcript", TITLE, "El transcript solo tiene un saludo.", "requester"),
    ("es_transcripcion_que_me_diste", TITLE, "La transcripción que me diste es muy corta.", "requester"),
    ("es_me_pediste", TITLE, "Me pediste una reflexion sobre el descanso.", "requester"),
    # markdown around the refusal
    ("md_bold", TITLE, "**I cannot write this post.**\n\nThe source has no scene.", "refusal"),
]

NEGATIVES = [
    # (id, title, body): author first person about running and pain, short real posts
    ("cannot_run_today", "I cannot run today, my knee says no.\n\n" + SHORT_POST_EN),
    ("could_not_finish", "I could not finish.\n\n" + SHORT_POST_EN),
    ("will_not_lie", "I will not lie, the last 5k hurt.\n\n" + SHORT_POST_EN),
    ("will_not_lie_curly", "I won’t lie: the last 5k hurt. This post is about that 5k."),
    ("cant_curly_run", "I can’t run like I did at thirty. I run anyway."),
    ("lo_siento_piernas", "Lo siento por mis piernas.\n\n" + SHORT_POST_ES),
    ("no_puedo_correr", "No puedo correr hoy.\n\n" + SHORT_POST_ES),
    ("no_puedo_mas", "No puedo mas, pense en el kilometro treinta. Segui igual."),
    ("sorry_for_late_post", "Sorry for the late post this week. The long run took everything I had."),
    ("sorry_legs", "I am sorry, legs. You carried me twenty miles and I gave you nothing back."),
    ("cant_write_without_crying", "I can't write about this race without crying. Here it goes anyway."),
    ("cant_help_but", "I can't help but smile when the hill ends. It never ends soon enough."),
    ("not_enough_oxygen", "There is not enough air at the top of that climb. I still go up every week."),
    ("dont_have_enough_data", "I don't have enough data yet to know if the new shoes help. My calves have opinions."),
    ("no_tengo_suficiente_energia", "No tengo suficiente energia los lunes. Corro igual, despacio."),
    ("no_hay_atajos", "No hay atajos en un ultra. Hay kilometros y paciencia."),
    ("rhetorical_question", "Can you give yourself a moment to breathe? I could not, at mile nineteen."),
    ("if_you_asked", "If you asked me a year ago, I would have said rest days are for the weak."),
    ("in_the_video", "In the video I look calm. I was not calm."),
    ("refusal_inside_post", SHORT_POST_EN + "\n\nI will not lie to you. I cannot write fast enough to keep up with "
     "the thoughts on a long run, and I can't stop running to note them down."),
    ("short_post_en", SHORT_POST_EN),
    ("short_post_es", SHORT_POST_ES),
    ("very_short_post_en", "Rain, five miles, a wet sock. Nobody saw it. It still counted."),
    ("very_short_post_es", "Llovio. Corri igual. Nadie lo vio y igual conto."),
]


@pytest.mark.parametrize("title,body,signal", [p[1:] for p in POSITIVES], ids=[p[0] for p in POSITIVES])
def test_not_a_post(title, body, signal):
    reason = non_post_reason(title, body)
    assert reason is not None
    assert reason.startswith(PREFIX)
    assert PREFIX == "not a post: "
    assert signal in reason


@pytest.mark.parametrize("body", [n[1] for n in NEGATIVES], ids=[n[0] for n in NEGATIVES])
def test_real_post(body):
    assert non_post_reason(TITLE, body) is None


def _markdown(title_line: str, body: str) -> str:
    return (f"---\n{title_line}\n\n*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\n{body}\n\n"
            "**Excerpt:** A short hook for the reader.\n\n---\n")


def test_markdown_real_post():
    assert non_post_reason_for_markdown(_markdown(f"**Title:** {TITLE}", SHORT_POST_EN)) is None


def test_markdown_refusal_body():
    reason = non_post_reason_for_markdown(_markdown(f"**Title:** {TITLE}", "I can't write this post. Sorry."))
    assert reason is not None and "refusal" in reason


def test_markdown_without_title_header():
    reason = non_post_reason_for_markdown("**Post not written.**\n\nThe source has no scene to open on.\n")
    assert reason is not None and "title" in reason


@pytest.mark.parametrize("text", ["", "   \n"])
def test_markdown_empty(text):
    assert non_post_reason_for_markdown(text) is not None
