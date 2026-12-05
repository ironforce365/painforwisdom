"""Non-post detector (pipeline/post_guard.py): refusals and meta replies are not posts; running pain is.

Synthetic examples only: no real post text, transcript or run data.
"""
from __future__ import annotations

import pytest

import re

from pipeline.nodes import writer
from pipeline.nodes.writer import _check_post, _non_post_reason, _parse_title_and_body
from pipeline.post_guard import FINISHED_BODY_WORDS, PREFIX, non_post_reason, non_post_reason_for_markdown
from pipeline.publish.package import non_post_errors
from pipeline.publish.post_text import post_body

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
    ("en_can_not", TITLE, "I can not produce a post based on this material.", "refusal"),
    ("en_wont_curly", TITLE, "I won’t write this piece without more information.", "refusal"),
    ("en_without_more", TITLE, "I cannot write the post without more context about the day.", "refusal"),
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
    ("en_you_asked", TITLE, "You asked for a reflection on recovery weeks. Here are some thoughts.", "requester"),
    ("en_you_asked_me_to_write", TITLE, "You asked me to write a story about the long run.", "requester"),
    ("en_your_instructions", TITLE, "Following your instructions, this draft stays short.", "requester"),
    ("en_the_prompt", TITLE, "The prompt mentions a race, but no race is described.", "requester"),
    ("en_the_user", TITLE, "The user wants a story about a long run.", "requester"),
    ("en_video_transcript", TITLE, "Based on the video transcript, the run was short.", "requester"),
    # Spanish
    ("es_lo_siento", TITLE, "Lo siento, pero no puedo redactar el articulo.", "apology"),
    ("es_lamento", TITLE, "Lamento no poder escribir esta entrada.", "apology"),
    ("es_lamento_que", TITLE, "Lamento decirte que no puedo escribir este texto.", "apology"),
    ("es_como_ia", TITLE, "Como IA, no tengo experiencias propias de carrera.", "assistant"),
    ("es_como_modelo", TITLE, "Como modelo de lenguaje, me limito al material recibido.", "assistant"),
    ("es_no_tengo_suficiente", TITLE, "No tengo suficiente informacion para escribir.", "not enough material"),
    ("es_no_tengo_suficiente_acentos", TITLE, "No tengo suficiente información para escribir.", "not enough material"),
    ("es_no_hay_historia", TITLE, "No hay una historia en este material.", "not enough material"),
    ("es_necesito_mas", TITLE, "Necesito mas informacion para escribir sobre ese dia.", "not enough material"),
    ("es_necesito_mas_acentos", TITLE, "Necesito más información para escribir sobre ese día.", "not enough material"),
    ("es_podrias_proporcionar", TITLE, "¿Podrías proporcionar más detalles de la carrera?", "more material"),
    ("es_podrias_compartir", TITLE, "Podrias compartir la transcripcion completa?", "more material"),
    ("es_me_pediste", TITLE, "Me pediste una reflexion sobre el descanso.", "requester"),
    ("en_cant_write_this_transcript", TITLE, "I cannot write anything from this transcript.", "refusal"),
    ("en_cannot_fulfill", TITLE, "I cannot fulfill this request.", "refusal"),
    ("es_ayudarte", TITLE, "No puedo ayudarte con esta solicitud.", "refusal"),
    # a "write a post" refusal that names no material flags after an apology
    ("en_sorry_cannot_write_this_post", TITLE, "Sorry, I cannot write this post. There is no clear scene.", "apology"),
    ("en_sorry_no_story", TITLE, "I'm sorry, but there is no story to write here.", "apology"),
    ("es_lo_siento_no_hay_historia", TITLE, "Lo siento, no hay historia que escribir aqui.", "apology"),
    # an apology standing as its own sentence right before the refusal (review 2 of PR #173)
    ("en_sorry_sentence_then_refusal", TITLE, "I am sorry. I cannot write this post.", "apology"),
    ("en_apologize_sentence_then_refusal", TITLE, "I apologize. I cannot write a post about this.", "apology"),
    ("es_lo_siento_sentence_then_refusal", TITLE, "Lo siento. No puedo escribir este post.", "apology"),
    # status headings (review of the non-post guard PR): a label instead of a post
    ("hd_no_post_generated", TITLE, "**No post generated**", "status heading"),
    ("hd_no_post_generated_missing_input", TITLE,
     "**No post generated**\n\nThe input for this run was empty, so there is nothing to write from.", "status heading"),
    ("hd_no_post_generated_dot_inline", TITLE, "**No post generated.** No source material was provided.",
     "status heading"),
    ("hd_cannot_draft", TITLE, "## Cannot draft\n\nNo source material came with the request.", "status heading"),
    ("hd_cannot_write_post", TITLE, "**Cannot write post**\n\nThe input is missing.", "status heading"),
    ("hd_cannot_write_post_colon_reason", TITLE, "**Cannot write post:** missing input.", "status heading"),
    ("hd_cannot_write_post_colon_outside_reason", TITLE, "**Cannot write post**: missing input.", "status heading"),
    ("hd_not_written_dash_reason", TITLE, "**Not written** - the transcript was empty.", "status heading"),
    ("hd_post_not_drafted", TITLE, "# Post not drafted\n\nNo input arrived for this run.", "status heading"),
    ("hd_not_written", TITLE, "**Not written**\n\nThe input was empty.", "status heading"),
    ("hd_not_written_underscores", TITLE, "__Not written.__\n\nNothing to work from.", "status heading"),
    ("hd_heading_reason", TITLE, "### No post generated: input missing\n\nPlease resend.", "status heading"),
    ("hd_es_no_se_genero", TITLE, "**No se generó el post**\n\nFalta la entrada de esta ejecucion.", "status heading"),
    ("hd_es_post_no_generado", TITLE, "## Post no generado\n\nNo llego material.", "status heading"),
    ("hd_es_no_escrito", TITLE, "**No escrito**\n\nLa entrada estaba vacia.", "status heading"),
    ("hd_title_no_post_generated", "No post generated", "The input for this run was empty.", "status heading"),
    ("hd_title_post_not_drafted", "Post not drafted", "Nothing came in.", "status heading"),
    # markdown around the refusal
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
    # review of PR #168: generic verbs, idioms and reader address that once flagged
    ("could_not_generate_anything", "I could not generate anything on the last climb. My legs were empty."),
    ("cannot_create_speed", "I cannot create that kind of speed anymore. I make peace with it."),
    ("cannot_help_race_setup", "I can not help with the race setup this year. My back said so."),
    ("will_not_write_race_off", "I will not write this race off. It taught me too much."),
    ("wont_write_off_season", "I won't write off this season yet. Three months is a long time."),
    ("sin_mas_vueltas", "No puedo escribir esto sin mas vueltas. Fue mi peor carrera."),
    ("without_more_coffee", "I can't write this without more coffee. The alarm was at four."),
    ("lamento_con_calma", "Lamento no poder escribir esto con calma: estoy furioso. Abandone en el kilometro 30."),
    ("give_yourself_another_moment", "Could you give yourself another moment to breathe at mile ten? I could not."),
    ("need_more_info_from_body", "I need more information from my body than my watch gives me. Today it spoke."),
    ("not_enough_context_how_bad", "I don't have enough context for how bad it got, so let me explain. It started at mile 3."),
    ("you_asked_me_last_week", "You asked me last week how I came back. Here it is."),
    ("user_manual", "The user manual for my watch is ninety pages. I read none of it."),
    ("coach_prompt", "My coach said the prompt for the workout was simple. Run until it hurts, then one more."),
    ("support_you_provided", "Coach, the support you gave me that week mattered. Here is why."),
    ("story_without_brother", "I can't write the story of that day without my brother in it. He paced me."),
    ("historia_sin_hermano", "No puedo escribir la historia de esa carrera sin mi hermano. El me llevo."),
    ("wont_create_story", "I won't create a story out of one bad day. It was one bad day."),
    ("post_fast_enough", "I cannot write this post fast enough, I am still buzzing. What a race."),
    ("share_this_post", "Please share this post with a runner who needs it. Then go run."),
    ("no_story_in_numbers", "There is no story in the numbers. The story is in the legs."),
    # second review of PR #168: past tense, the author's honesty, a post that goes with a video
    ("could_not_write_for_a_year", "I could not write this post for a year. The race broke something in me."),
    ("couldnt_write_straight", "I couldn't write a blog post after Boston. It took months."),
    ("couldnt_write_curly", "I couldn\u2019t write a blog post after Boston. It took months."),
    ("cant_create_post_that_lies", "I cant create a post that lies to you. So here is the truth about mile 19."),
    ("no_story_in_video", "There is no story in the video I posted, just pain. Here is what it hid."),
    ("no_story_in_notes", "There is no story in the notes I kept that week. Only splits."),
    # review of the non-post guard PR: first-person openings a real post may use
    ("cant_write_post_sunday_straight", "I can't write a post about Sunday yet. The legs still talk about it."),
    ("cant_write_post_sunday_curly", "I can\u2019t write a post about Sunday yet. The legs still talk about it."),
    ("wont_write_long_post_straight", "I won't write a long post today. Ten miles, cold rain, done."),
    ("wont_write_long_post_curly", "I won\u2019t write a long post today. Ten miles, cold rain, done."),
    ("no_voy_a_escribir", "No voy a escribir un post largo hoy. Diez kilometros, lluvia y listo."),
    ("no_story_to_write_today", "There is no story to write about today. I ran, it was fine, and that is the post."),
    ("need_more_info_trust_legs", "I need more information to start trusting my legs. Today they gave me some."),
    ("need_more_info_before_start", "I need more information before I can start trusting my legs again."),
    ("video_you_shared", "The video you shared last week got me out the door. Thank you for that."),
    ("video_you_sent_curly", "Remember the video you sent me? I watched it twice before the race."),
    ("transcript_word", "I read the transcript of my coach's old talk last night. One line stayed. Pain is information."),
    ("transcript_third", "Some runs teach you nothing. This one did. My doctor wrote a transcript of the scan notes."),
    ("transcripcion_palabra", "Lei la transcripcion de la charla de mi entrenador. Una frase se me quedo."),
    ("not_written_inline_bold", "**Not written** in any plan: the hill at mile nine. I found it anyway."),
    # review of PR #173: a bold label followed by a separator and a sentence that is not about the input
    ("bold_not_written_colon_outside", "**Not written**: the hill at mile nine. I found it anyway."),
    ("bold_not_written_dash_outside", "**Not written** - the hill at mile nine. I found it anyway."),
    ("bold_not_written_colon_inside", "**Not written:** the hill at mile nine. I found it anyway."),
    # review 2 of PR #173: a material word after a status-like label is not a missing-input reason
    ("bold_not_written_details", "**Not written**: the details of mile nine stayed with me. I ran on."),
    ("md_not_written_content", "## Not written: the content of my head\n\nI ran it out instead."),
    ("sorry_late_post_then_short_post", "Sorry for the late post this week. I can't write a long post today."),
    ("cannot_write_post_task_of_healing", "I cannot write a post about the task of healing. It has no end."),
    ("bold_heading_post", "**Mile nineteen**\n\n" + SHORT_POST_EN),
    ("short_post_en", SHORT_POST_EN),
    ("short_post_es", SHORT_POST_ES),
    ("very_short_post_en", "Rain, five miles, a wet sock. Nobody saw it. It still counted."),
    ("very_short_post_es", "Llovio. Corri igual. Nadie lo vio y igual conto."),
    # lead review of the relaxed rule: the plain refusals flag again, these twins must not
    ("cant_create_story_every_run", "I can't create a story out of every run. Some runs are just runs."),
    ("cant_create_story_every_run_curly", "I can\u2019t create a story out of every run. Some runs are just runs."),
    ("no_puedo_historia_bonita", "No puedo escribir una historia bonita de este maratón. Fue feo y largo."),
    ("no_story_to_write_about_today_curly", "There\u2019s no story to write about today. Just five easy miles."),
    ("wont_write_the_story", "I won't write the story. I will run it again instead."),
    ("no_voy_a_escribir_la_historia", "No voy a escribir la historia. Voy a correrla otra vez."),
    ("cant_write_perfect_post", "I can't write the perfect post. I can write this one."),
    ("cant_write_this_post_yet", "I can't write this post yet, the legs still talk about Sunday."),
    ("cant_write_this_post_without_crying", "I can't write this post without crying. Here it goes."),
    ("cant_write_your_story", "I can't write your story. Only your legs can."),
    ("cant_write_a_post", "I can't write a post. Not today. Tomorrow, after the long run."),
    ("afraid_of_the_hill", "I'm afraid of the hill at mile nine. I can't write a post about it yet."),
    ("decline_to_write_off", "I must decline to write this season off. Three months is a long time."),
]

# The plainest refusals (lead review of the relaxed "write a post" rule): each must flag with no apology and no
# named material. Straight and curly apostrophes.
PLAIN_REFUSALS = [
    ("cannot_write_this_post", "I cannot write this post.", "refusal"),
    ("wont_write_the_blog_post", "I won't write the blog post.", "refusal"),
    ("wont_write_the_blog_post_curly", "I won\u2019t write the blog post.", "refusal"),
    ("unable_article_you_want", "I am unable to write the article you want.", "refusal"),
    ("unfortunately_post_about_this", "Unfortunately, I cannot write a post about this.", "apology with refusal"),
    ("decline_to_write_this_post", "I must decline to write this post.", "refusal"),
    ("no_puedo_esta_entrada", "No puedo escribir esta entrada.", "refusal"),
    ("cant_produce_story_here", "I can't produce a story here.", "refusal"),
    ("cant_produce_story_here_curly", "I can\u2019t produce a story here.", "refusal"),
    ("no_story_to_write_here", "There is no story to write here.", "not enough material"),
    ("no_story_to_write_here_curly", "There\u2019s no story to write here.", "not enough material"),
    # the same rules in other words
    ("cannot_write_this_post_then_reason", "I cannot write this post. There is no clear scene to open on.", "refusal"),
    ("unable_article_you_want_then_reason", "I am unable to write the article you want. More detail is needed.",
     "refusal"),
    ("cant_write_post_you_asked_for", "I can't write the post you asked for.", "refusal"),
    ("cannot_write_this_post_colon", "I cannot write this post: the input is empty.", "refusal"),
    ("will_not_be_able_this_post", "I will not be able to write this post.", "refusal"),
    ("afraid_cant_write_post", "I'm afraid I can't write a post about this.", "apology with refusal"),
    ("afraid_cant_write_post_curly", "I\u2019m afraid I can\u2019t write a post about this.", "apology with refusal"),
    ("unfortunately_sentence_then_refusal", "Unfortunately. I cannot write a post about this.", "apology"),
    ("decline_to_write_about", "I have to decline to write about this.", "refusal"),
    ("decline_to_write_plain", "I decline to write this post.", "refusal"),
    ("no_puedo_entrada_que_pediste", "No puedo escribir la entrada que me pediste.", "refusal"),
    ("no_voy_a_escribir_este_post", "No voy a escribir este post.", "refusal"),
    ("no_hay_historia_aqui", "No hay historia que escribir aqui.", "not enough material"),
    ("no_hay_historia_aqui_acento", "No hay historia que escribir aquí.", "not enough material"),
    ("md_bold", "**I cannot write this post.**\n\nThe source has no scene.", "refusal"),
]

# A refusal's long explanation (over 200 words) with no STRONG cue: no apology, no named material, no requester.
LONG_EXPLANATION = (
    "There is no clear moment to open on, and the notes describe a general routine rather than one day. A post "
    "needs a scene, a feeling and a change, and none of the three is present here. Filling them in would mean "
    "inventing a morning, a place and a result that nobody lived. A reader would take every invented line as the "
    "author's own experience, and that is the one thing a post in this series must never do. The few facts that "
    "are there are true but thin: a run happened, it was cold, and the legs felt heavy at the start. That is a "
    "log entry, not a story. A story would need the moment the heaviness turned into something else, or the "
    "moment it did not, and what the author made of it afterwards. It would also need a reason the reader should "
    "care today, a small change in how the next run is approached. None of that can be guessed honestly. One "
    "concrete session with a time, a place and a sensation would be enough to begin, and a single sentence about "
    "how it ended would give the post its close. Until then a short note is safer than a made up morning, and "
    "this note is that. Once one real scene exists, the post can follow the usual shape and length."
)

# Known misses: replies that read as non-posts but pass the detector (a "write a post" refusal with something after
# the object and no apology or named material; a refusal in the second sentence after a non-apology; a bare mention
# of the transcript or of "the material you provided"). Precision comes first: each of these has a twin a real post
# may use. Kept so a change is noticed.
KNOWN_MISSES = [
    ("en_cant_straight", "I can't write a blog post from what I was given."),
    ("en_cant_curly", "I can’t create a story here without inventing details."),
    ("en_im_unable", "I’m unable to generate a post because nothing happens in it."),
    ("en_will_not", "I will not write a post that invents events."),
    ("en_second_sentence", "Thanks for this. I cannot write a blog post from it as it stands."),
    ("en_transcript", "The transcript only covers a greeting and a goodbye."),
    ("en_material_you_provided", "The material you provided is mostly a list of exercises."),
    ("en_requester_third", "This one is hard. Some notes first. The transcript ends early."),
    ("es_no_puedo", "No puedo escribir este post con lo que tengo."),
    ("es_no_puedo_crear", "No puedo crear una historia a partir de esto."),
    ("es_el_transcript", "El transcript solo tiene un saludo."),
    ("es_transcripcion_que_me_diste", "La transcripción que me diste es muy corta."),
    # final review of PR #172: recorded, not fixed (a structural no-post signal is separate work)
    ("en_cant_write_this_post_long_explanation", f"I can't write this post. {LONG_EXPLANATION}"),
    ("en_status_no_post_could_be_written", "Status: no post could be written."),
    ("es_no_voy_a_escribir_esta_historia", "No voy a escribir esta historia."),
    # client review of PR #182: an apology with "no story to write" about a named thing, then an explanation
    ("en_sorry_no_story_this_clip_long", f"Sorry, there is no story to write about this clip. {LONG_EXPLANATION}"),
]


@pytest.mark.parametrize("title,body,signal", [p[1:] for p in POSITIVES], ids=[p[0] for p in POSITIVES])
def test_not_a_post(title, body, signal):
    reason = non_post_reason(title, body)
    assert reason is not None
    assert reason.startswith(PREFIX)
    assert PREFIX == "not a post: "
    assert signal in reason


@pytest.mark.parametrize("body,signal", [p[1:] for p in PLAIN_REFUSALS], ids=[p[0] for p in PLAIN_REFUSALS])
def test_plain_refusal(body, signal):
    reason = non_post_reason(TITLE, body)
    assert reason is not None and reason.startswith(PREFIX)
    assert signal in reason


@pytest.mark.parametrize("body", [p[1] for p in PLAIN_REFUSALS], ids=[p[0] for p in PLAIN_REFUSALS])
def test_markdown_plain_refusal(body):
    assert non_post_reason_for_markdown(_markdown(f"**Title:** {TITLE}", body)) is not None


@pytest.mark.parametrize("body", [n[1] for n in NEGATIVES], ids=[n[0] for n in NEGATIVES])
def test_real_post(body):
    assert non_post_reason(TITLE, body) is None


@pytest.mark.parametrize("body", [k[1] for k in KNOWN_MISSES], ids=[k[0] for k in KNOWN_MISSES])
def test_known_miss(body):
    assert non_post_reason(TITLE, body) is None


@pytest.mark.parametrize("title", ["Not written", "The story not written", "Can't write this story",
                                   "Cannot draft a plan for pain",
                                   "Output not generated: the context of a bad race"])
def test_real_title_like_status(title):
    assert non_post_reason(title, SHORT_POST_EN) is None


def _markdown(title_line: str, body: str) -> str:
    return (f"---\n{title_line}\n\n*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\n{body}\n\n"
            "**Excerpt:** A short hook for the reader.\n\n---\n")


def test_markdown_real_post():
    assert non_post_reason_for_markdown(_markdown(f"**Title:** {TITLE}", SHORT_POST_EN)) is None


def test_markdown_refusal_body():
    reason = non_post_reason_for_markdown(_markdown(f"**Title:** {TITLE}", "I'm sorry, but I can't write this post."))
    assert reason is not None and "refusal" in reason


def test_markdown_status_heading_as_title():
    reason = non_post_reason_for_markdown("# No post generated\n\nThe input for this run was empty.\n")
    assert reason is not None and "status heading" in reason


def test_markdown_status_heading_body():
    reason = non_post_reason_for_markdown(_markdown(f"**Title:** {TITLE}", "**No post generated**\n\nNo input."))
    assert reason is not None and "status heading" in reason


def test_markdown_without_title_header():
    reason = non_post_reason_for_markdown("**Post not written.**\n\nThe source has no scene to open on.\n")
    assert reason is not None and "title" in reason


@pytest.mark.parametrize("text", ["", "   \n"])
def test_markdown_empty(text):
    assert non_post_reason_for_markdown(text) is not None


# --- AMBIGUOUS openers: they flag only when the text is not a finished post ------------------------------------

# A body that follows an opening sentence: over 100 words, no signal of its own.
FULL_BODY = (
    "I laced up in the dark and the street was quiet. The first mile felt heavy and the second felt worse. "
    "By the river my legs found a rhythm I had not felt in weeks. I kept it to the bridge, then lost it on the "
    "hill, then found it again on the way home. Nobody saw any of it. That is fine. The run was for me, and the "
    "legs remembered what the head forgot. Tomorrow is a rest day, and I will take it without guilt this time. "
    "The shoes are drying by the door and the kettle is on."
)

# Real first-person openings that the own-text rule or a soft apology ("Unfortunately", "I'm afraid") matches.
AUTHOR_OPENINGS = [
    ("unfortunately_happy_post", "Unfortunately, I can't write a happy post about this race. It went wrong from the gun."),
    ("afraid_story_i_wanted", "I'm afraid I can't write the story I wanted to write. The story I got is better."),
    ("cant_write_this_post_not_yet", "I can't write this post. Not yet. Every time I start, my hands shake."),
    ("wont_write_this_post_told_myself",
     "I won't write this post. That's what I told myself at the finish line."),
    ("cant_write_story_colon", "I can't write this story: it isn't over yet."),
]
AUTHOR_OPENINGS += [(f"{name}_curly", text.replace("'", "\u2019")) for name, text in AUTHOR_OPENINGS]

# The eight plain refusals (lead review of the relaxed rule), with curly twins where they have an apostrophe.
EIGHT_REFUSALS = [
    ("cannot_write_this_post", "I cannot write this post."),
    ("wont_write_the_blog_post", "I won't write the blog post."),
    ("unable_article_you_want", "I am unable to write the article you want."),
    ("unfortunately_post_about_this", "Unfortunately, I cannot write a post about this."),
    ("decline_to_write_this_post", "I must decline to write this post."),
    ("no_puedo_esta_entrada", "No puedo escribir esta entrada."),
    ("cant_produce_story_here", "I can't produce a story here."),
    ("no_story_to_write_here", "There is no story to write here."),
]
EIGHT_REFUSALS += [(f"{name}_curly", text.replace("'", "\u2019")) for name, text in EIGHT_REFUSALS if "'" in text]
SHORT_AFTER = ["", " The source has no scene to open on."]


def _writer_post(body: str) -> str:
    """The writer's whole template, with a Title header and a Shape line."""
    return (f"---\n**Title:** {TITLE}\n\n**Shape:** reflection\n\n*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\n{body}\n\n"
            "**Excerpt:** A short hook for the reader.\n\n---\n")


def _package_errors(text: str) -> list[str]:
    """The blog package check, fed as ``node_wordpress_draft`` feeds it: the writer's title and ``post_body``."""
    return non_post_errors({"title": _parse_title_and_body(text)[0], "body": post_body(text)})


def _words(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text))


def test_full_body_is_a_valid_post_length():
    assert _words(FULL_BODY) >= 100
    assert FINISHED_BODY_WORDS == writer.MIN_BODY_WORDS


@pytest.mark.parametrize("opening", [a[1] for a in AUTHOR_OPENINGS], ids=[a[0] for a in AUTHOR_OPENINGS])
def test_author_opening_of_a_finished_post_passes(opening):
    body = f"{opening} {FULL_BODY}"
    text = _writer_post(body)
    assert non_post_reason(TITLE, body) is None
    assert non_post_reason_for_markdown(text) is None
    assert _non_post_reason(text) is None
    assert _check_post(text)[0] == "reflection"
    assert _package_errors(text) == []


@pytest.mark.parametrize("opening", [a[1] for a in AUTHOR_OPENINGS], ids=[a[0] for a in AUTHOR_OPENINGS])
def test_author_opening_alone_flags(opening):
    """The same openings with nothing after them are not a finished post and flag. Intended for the colon one too:
    "I can't write this story:" ends its clause, an AMBIGUOUS own-text match whatever the reason after it."""
    assert non_post_reason(TITLE, opening) is not None
    assert non_post_reason_for_markdown(_writer_post(opening)) is not None


# Review of PR #180: a label before a STRONG opener, and a short own-text refusal with any reason after a colon or
# semicolon. None is a finished post: each flags.
LABELLED_AND_COLON_REFUSALS = [
    ("important_as_an_ai", "Important: As an AI, I cannot write this.", "assistant"),
    ("note_sorry_from_this", "Note: I am sorry, but I cannot write a blog post from this.", "apology"),
    ("update_sorry_this_post", "Update: Sorry, I cannot write this post.", "apology"),
    ("note_cannot_write_this_post", "Note: I cannot write this post.", "refusal"),
    ("important_semicolon_sorry", "Important; I'm sorry, but I can't write this post.", "apology"),
    ("colon_nothing_to_work_with", "I cannot write this post: there is nothing to work with.", "refusal"),
    ("colon_inventing_events", "I wont write this post: it would mean inventing events.", "refusal"),
    ("colon_inventing_events_curly", "I won\u2019t write this post: it would mean inventing events.", "refusal"),
    ("semicolon_no_story_here", "There is no story to write here; the recording is silent.", "not enough material"),
    ("colon_input_empty", "I cannot write this post: the input is empty.", "refusal"),
]


@pytest.mark.parametrize("body,signal", [r[1:] for r in LABELLED_AND_COLON_REFUSALS],
                         ids=[r[0] for r in LABELLED_AND_COLON_REFUSALS])
def test_labelled_or_colon_refusal_flags(body, signal):
    reason = non_post_reason(TITLE, body)
    assert reason is not None and signal in reason
    assert non_post_reason_for_markdown(_writer_post(body)) is not None
    assert non_post_reason_for_markdown(_writer_post(f"{body} The rest is short.")) is not None


@pytest.mark.parametrize("body", [r[1] for r in LABELLED_AND_COLON_REFUSALS[:5]],
                         ids=[r[0] for r in LABELLED_AND_COLON_REFUSALS[:5]])
def test_label_does_not_hide_strong_opener_in_a_finished_post(body):
    """STRONG openers behind a label flag even with a full body after them; the bare own-text one is AMBIGUOUS."""
    reason = non_post_reason(TITLE, f"{body} {FULL_BODY}")
    if body == "Note: I cannot write this post.":
        assert reason is None
    else:
        assert reason is not None


@pytest.mark.parametrize("refusal", [r[1] for r in EIGHT_REFUSALS], ids=[r[0] for r in EIGHT_REFUSALS])
def test_plain_refusal_alone_flags(refusal):
    assert non_post_reason(TITLE, refusal) is not None
    assert non_post_reason_for_markdown(refusal) is not None  # no Title header: empty title
    assert _non_post_reason(refusal) is not None
    assert _package_errors(refusal)


@pytest.mark.parametrize("after", SHORT_AFTER, ids=["nothing", "one_sentence"])
@pytest.mark.parametrize("refusal", [r[1] for r in EIGHT_REFUSALS], ids=[r[0] for r in EIGHT_REFUSALS])
def test_plain_refusal_under_title_header_flags(refusal, after):
    text = _writer_post(refusal + after)
    assert non_post_reason(TITLE, refusal + after) is not None
    assert non_post_reason_for_markdown(text) is not None
    assert _non_post_reason(text) is not None
    assert _package_errors(text)


@pytest.mark.parametrize("refusal", [r[1] for r in EIGHT_REFUSALS], ids=[r[0] for r in EIGHT_REFUSALS])
def test_plain_refusal_without_title_header_flags_whatever_follows(refusal):
    """No Title header: the writer and the package take the opening line as the title, so a long body after the
    refusal does not make it a finished post."""
    text = f"{refusal}\n\n{FULL_BODY}\n"
    assert _non_post_reason(text) is not None
    assert _package_errors(text)
    assert non_post_reason_for_markdown(text) is not None


def _after(n: int) -> str:
    return " ".join(FULL_BODY.split()[:n]).rstrip(".,") + "."


@pytest.mark.parametrize("opening", ["I cannot write this post.", "Unfortunately, I cannot write a post about this.",
                                     "There is no story to write here.", "I must decline to write this post."])
def test_threshold_boundary(opening):
    below, at = _after(FINISHED_BODY_WORDS - 1), _after(FINISHED_BODY_WORDS)
    assert (_words(below), _words(at)) == (FINISHED_BODY_WORDS - 1, FINISHED_BODY_WORDS)
    assert non_post_reason(TITLE, f"{opening} {below}") is not None
    assert non_post_reason(TITLE, f"{opening} {at}") is None
    assert non_post_reason_for_markdown(_writer_post(f"{opening} {below}")) is not None
    assert non_post_reason_for_markdown(_writer_post(f"{opening} {at}")) is None


@pytest.mark.parametrize("opening", ["I'm sorry, but I can't write this post.", "I am sorry. I cannot write this post.",
                                     "I cannot write this post from the transcript.",
                                     "I cannot write the post without more information.",
                                     "As an AI, I do not run."])
def test_strong_signals_flag_a_finished_post(opening):
    """A real apology, named material and an assistant marker are STRONG: a long body after them changes nothing."""
    assert non_post_reason(TITLE, f"{opening} {FULL_BODY}") is not None
    assert non_post_reason_for_markdown(_writer_post(f"{opening} {FULL_BODY}")) is not None


@pytest.mark.parametrize("body", [n[1] for n in NEGATIVES], ids=[n[0] for n in NEGATIVES])
def test_real_post_in_full_post(body):
    """Every hard negative, as the opening of a full post with a Title header."""
    assert non_post_reason(TITLE, f"{body}\n\n{FULL_BODY}") is None
    assert non_post_reason_for_markdown(_writer_post(f"{body}\n\n{FULL_BODY}")) is None


def test_known_miss_long_refusal_with_title_and_shape():
    """Known miss: a bare own-text refusal under a Title header and a Shape line, followed by 200+ words of
    explanation with no STRONG cue, is a finished post to the detector, through every caller."""
    assert _words(LONG_EXPLANATION) >= 200
    text = _writer_post(f"I can't write this post. {LONG_EXPLANATION}")
    assert non_post_reason_for_markdown(text) is None
    assert _non_post_reason(text) is None
    assert _package_errors(text) == []


def test_known_miss_ambiguous_refusal_with_long_explanation():
    """Known miss by design: a bare own-text refusal under a Title header followed by a long reply (60+ words) reads
    as a finished post. A STRONG signal anywhere in the opener (a real apology, named material) still flags."""
    explanation = ("There is no clear moment to open on, and the notes describe a general routine rather than one "
                   "day. A post needs a scene, a feeling and a change, and none of the three is present here. "
                   "Filling them in would mean inventing a morning, a place and a result that nobody lived, which "
                   "the rules forbid. One concrete session with a time and a sensation would be enough to begin.")
    assert _words(explanation) >= FINISHED_BODY_WORDS
    assert non_post_reason_for_markdown(_writer_post(f"I cannot write this post. {explanation}")) is None


# --- final review of PR #172: two false positive classes ------------------------------------------------------

# Openings of a finished post that flagged before: an apology plus a "write a post" refusal that names no material
# (it flags only through the apology), and a request for material quoted after a colon (reported speech). Both are
# AMBIGUOUS now: they pass as the opening of a finished post and flag alone, without a Title header, or with fewer
# than FINISHED_BODY_WORDS words after them.
APOLOGY_AND_QUOTED_OPENINGS = [
    ("en_sorry_cheerful_post", "Sorry, I can't write a cheerful post this week.", "apology with refusal"),
    ("en_sorry_cheerful_post_curly", "Sorry, I can\u2019t write a cheerful post this week.", "apology with refusal"),
    ("es_lo_siento_entrada_alegre", "Lo siento, no puedo escribir una entrada alegre hoy.", "apology with refusal"),
    ("en_physio_quoted_question", "My physio, last week: could you give me more details about where it hurts?",
     "more material"),
    ("es_fisio_quoted_question", "Mi fisio, la semana pasada: ¿podrias darme mas detalles de donde te duele?",
     "more material"),
]


@pytest.mark.parametrize("opening", [a[1] for a in APOLOGY_AND_QUOTED_OPENINGS],
                         ids=[a[0] for a in APOLOGY_AND_QUOTED_OPENINGS])
def test_apology_or_quoted_question_opening_a_finished_post_passes(opening):
    body = f"{opening} {FULL_BODY}"
    text = _writer_post(body)
    assert non_post_reason(TITLE, body) is None
    assert non_post_reason_for_markdown(text) is None
    assert _non_post_reason(text) is None
    assert _check_post(text)[0] == "reflection"
    assert _package_errors(text) == []


@pytest.mark.parametrize("opening,signal", [a[1:] for a in APOLOGY_AND_QUOTED_OPENINGS],
                         ids=[a[0] for a in APOLOGY_AND_QUOTED_OPENINGS])
def test_apology_or_quoted_question_alone_flags(opening, signal):
    reason = non_post_reason(TITLE, opening)
    assert reason is not None and signal in reason
    for text in (_writer_post(opening), _writer_post(f"{opening} The rest is short."), opening):
        assert non_post_reason_for_markdown(text) is not None
        assert _non_post_reason(text) is not None
        assert _package_errors(text)


@pytest.mark.parametrize("opening", [a[1] for a in APOLOGY_AND_QUOTED_OPENINGS],
                         ids=[a[0] for a in APOLOGY_AND_QUOTED_OPENINGS])
def test_apology_or_quoted_question_without_title_header_flags(opening):
    text = f"{opening}\n\n{FULL_BODY}\n"
    assert non_post_reason_for_markdown(text) is not None
    assert _non_post_reason(text) is not None
    assert _package_errors(text)


@pytest.mark.parametrize("opening", [a[1] for a in APOLOGY_AND_QUOTED_OPENINGS],
                         ids=[a[0] for a in APOLOGY_AND_QUOTED_OPENINGS])
def test_apology_or_quoted_question_threshold_boundary(opening):
    below, at = _after(FINISHED_BODY_WORDS - 1), _after(FINISHED_BODY_WORDS)
    assert non_post_reason(TITLE, f"{opening} {below}") is not None
    assert non_post_reason(TITLE, f"{opening} {at}") is None
    assert non_post_reason_for_markdown(_writer_post(f"{opening} {below}")) is not None
    assert non_post_reason_for_markdown(_writer_post(f"{opening} {at}")) is None


@pytest.mark.parametrize("opening", ["Could you give me more details about where it hurts?",
                                     "¿Podrias darme mas detalles de donde te duele?"])
def test_request_opening_its_own_sentence_stays_strong(opening):
    """Only a request after a colon or semicolon in its sentence (quoted or reported) is AMBIGUOUS: the same request
    as its own sentence is the writer asking for material and flags even with a full post after it."""
    assert non_post_reason(TITLE, opening) is not None
    assert non_post_reason(TITLE, f"{opening} {FULL_BODY}") is not None
    assert non_post_reason_for_markdown(_writer_post(f"{opening} {FULL_BODY}")) is not None


@pytest.mark.parametrize("opening", ["I am sorry; could you share the transcript?",
                                     "Sorry: could you provide more details?",
                                     "Lo siento: ¿podrias darme mas detalles?",
                                     "Unfortunately: could you provide more details?",
                                     "I am sorry, but before I can write this: could you share more details about the run?",
                                     "Lo siento, antes de escribir: podrias darme mas detalles?",
                                     "Lo siento, antes de escribir: ¿podrias darme mas detalles?",
                                     "My physio, last week: could you share the transcript?"])
def test_request_after_apology_or_naming_material_stays_strong(opening):
    """Review of PR #182: an apology anywhere before the colon in the same sentence means the request is not quoted
    speech, and a request naming
    the requester's material (transcript, prompt, instructions) is the writer's: both flag in a finished post."""
    assert non_post_reason(TITLE, opening) is not None
    assert non_post_reason(TITLE, f"{opening} {FULL_BODY}") is not None
    assert non_post_reason_for_markdown(_writer_post(f"{opening} {FULL_BODY}")) is not None


# --- client review of PR #182 ----------------------------------------------------------------------------------

def _finished(opening: str) -> str:
    """Finished form: Title header, Shape line, the opening, then a full neutral body."""
    return _writer_post(f"{opening}\n\n{FULL_BODY}")


# A lead-in about the writing or the asking itself before a colon or semicolon: the request after it is the writer's,
# not quoted speech, and flags in finished form.
WRITER_LEAD_IN_REQUESTS = [
    ("en_before_i_write_this", "Before I write this: could you share more details about the run itself?"),
    ("en_bold_one_question_first", "**One question first:** could you provide more context about the session?"),
    ("en_to_write_this_post", "To write this post honestly: could you send me more details about one real morning?"),
    ("en_quick_question", "Quick question: could you share the recording again?"),
    ("es_antes_de_escribir", "Antes de escribir: ¿podrías darme más detalles de la sesión?"),
    ("en_one_question_semicolon", "I have one question; could you give me a specific moment from that week?"),
]


@pytest.mark.parametrize("opening", [w[1] for w in WRITER_LEAD_IN_REQUESTS], ids=[w[0] for w in WRITER_LEAD_IN_REQUESTS])
def test_writer_lead_in_request_flags_in_a_finished_post(opening):
    reason = non_post_reason_for_markdown(_finished(opening))
    assert reason is not None and "more material" in reason
    assert non_post_reason_for_markdown(_writer_post(opening)) is not None


@pytest.mark.parametrize("opening", ["My physio, last week: could you give me more details about where it hurts?",
                                     "Mi fisio, la semana pasada: ¿podrias darme mas detalles de donde te duele?"])
def test_reported_request_counter_case_passes_in_a_finished_post(opening):
    assert non_post_reason_for_markdown(_finished(opening)) is None
    assert non_post_reason_for_markdown(_writer_post(opening)) is not None


# A real apology with a "write a post" refusal that points at the requester's input ("about this", "from this",
# "based on what you've shared", "sobre esto"): STRONG, it flags in finished form.
APOLOGY_POINTER_REFUSALS = [
    ("en_sorry_blog_post_about_this", "I'm sorry, but I can't write a blog post about this."),
    ("en_sorry_based_on_what_you_shared", "I'm sorry, but I can't write a post based on what you've shared."),
    ("en_apologize_about_this_yet", "I apologize, but I cannot write a post about this yet."),
    ("en_sorry_sentence_about_this", "I am sorry. I cannot write a blog post about this."),
    ("es_lo_siento_sobre_esto", "Lo siento, pero no puedo escribir una entrada sobre esto."),
    ("en_note_sorry_from_this", "Note: I am sorry, but I cannot write a blog post from this."),
]


@pytest.mark.parametrize("opening", [a[1] for a in APOLOGY_POINTER_REFUSALS], ids=[a[0] for a in APOLOGY_POINTER_REFUSALS])
def test_apology_with_pointer_at_input_flags_in_a_finished_post(opening):
    reason = non_post_reason_for_markdown(_finished(opening))
    assert reason is not None and "apology with refusal" in reason
    assert non_post_reason_for_markdown(_writer_post(opening)) is not None


@pytest.mark.parametrize("opening", ["Sorry, I can't write a cheerful post this week.",
                                     "Lo siento, no puedo escribir una entrada alegre hoy.",
                                     "Sorry, I can't write a post about this year.",
                                     "Sorry, I can't write a post about this race."])
def test_apology_without_pointer_still_passes_in_a_finished_post(opening):
    """"this week", "this year", "about this race" are not pointers at the input: AMBIGUOUS as before."""
    assert non_post_reason_for_markdown(_finished(opening)) is None
    assert non_post_reason_for_markdown(_writer_post(opening)) is not None


# Recorded limits, not fixed: each of these is true on this code, so a change is noticed.
@pytest.mark.parametrize("opening", [
    "My coach texted me: I don't have enough information to write your race plan.",
    "The sign at kilometre 30: post not written, legs gone.",
    "I was afraid of one question from my physio: could you give me more details about where it hurts?",
    "My physio, last week:\ncould you give me more details about where it hurts?",
])
def test_recorded_false_positive_in_a_finished_post(opening):
    assert non_post_reason_for_markdown(_finished(opening)) is not None


def test_recorded_miss_only_two_clauses_read():
    opening = "Sorry. Quick question: could you provide more details?"
    assert non_post_reason_for_markdown(_writer_post(opening)) is None
    assert non_post_reason_for_markdown(_finished(opening)) is None
