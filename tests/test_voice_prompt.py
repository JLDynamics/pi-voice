from datetime import datetime, timedelta, timezone

from chatbot.LLM.voice_prompt import (
    VOICE_SYSTEM_PROMPT_LEAD,
    VOICE_SYSTEM_PROMPT_TAIL,
    build_voice_system_prompt,
    format_now,
)

PERSONA = "You are an AI conversation partner: perceptive, relaxed, warm, and quietly playful."
NOW = datetime(2026, 9, 8, 21, 35, tzinfo=timezone(timedelta(hours=-6), "MDT"))


def test_voice_prompt_preserves_persona_and_spoken_constraints():
    prompt = build_voice_system_prompt("Be concise and dryly funny.", now=NOW)

    assert "Be concise and dryly funny." in prompt
    assert "Tools run inside the spoken reply" in prompt
    assert "no Markdown, headings, bullets, emoji" in prompt
    assert "Treat speech transcripts as imperfect." in prompt


def test_voice_prompt_tells_the_model_the_date_and_when_to_search():
    prompt = build_voice_system_prompt("Be concise.", now=NOW)

    assert "Current date and time: Tuesday, September 8, 2026, 9:35 PM (MDT)." in prompt
    assert "You drive research yourself with bash (curl)" in prompt
    assert "You drive research yourself with bash (curl) in this same reply" in prompt
    assert "On every question, decide for yourself whether your knowledge is still current" in prompt
    assert "Do not wait for the user to tell you that you were wrong" in prompt
    assert "Stable facts" in prompt
    assert "curl Wikipedia or an official page" in prompt
    assert "There is no web_search tool." in prompt
    # read_page and the Chrome bridge went with the sidecar. The prompt must say
    # so, or the model calls a tool this build does not publish.
    assert "There is no read_page tool and no Chrome bridge." in prompt
    assert "say so plainly rather than guessing at its contents" in prompt
    assert "when:1d" in prompt
    assert "keep only the last 24 hours" in prompt
    assert "a new article about an old event is not happening today" in prompt
    assert "Several tool calls in one round are fine." in prompt
    assert "Keep research quick" in prompt
    # The old rules that stopped proactive research are gone.
    assert "Use at most one tool" not in prompt
    assert "If unsure whether a tool is needed, just speak" not in prompt
    assert "Speech is the default" not in prompt


def test_voice_prompt_is_compact():
    # The guard exists to catch unnoticed drift. The Pi handoff block is only
    # on sessions that publish the handoff tools; trim it before raising the
    # cap. It grew once for check_thinking (a read-only status verb) and the
    # rules that make Luna use it instead of guessing or re-steering, and again
    # for the per-job thinking effort (one line; the tool description carries
    # the detail) and once for parallel workers (one clause on the steer rule).
    bash = build_voice_system_prompt(PERSONA, now=NOW)
    via_pi = build_voice_system_prompt(
        PERSONA, now=NOW, tool_names=["spawn_thinking", "check_thinking", "stop_thinking"]
    )
    assert len(bash) < 5500, f"voice prompt grew to {len(bash)} chars; every turn pays for it"
    assert len(via_pi) < 6100, f"Pi voice prompt grew to {len(via_pi)} chars; every turn pays for it"


def test_personality_is_opening_and_rules_follow():
    assert "perceptive, relaxed, warm, and quietly playful" in VOICE_SYSTEM_PROMPT_LEAD
    assert "Match the depth of your reply to the user's intent" in VOICE_SYSTEM_PROMPT_LEAD
    assert VOICE_SYSTEM_PROMPT_TAIL.strip().startswith("## Voice Rules")
    for tools in (None, ["bash"], ["spawn_thinking"], []):
        prompt = build_voice_system_prompt("P", tool_names=tools)
        assert prompt.index("## Knowledge and research") < prompt.index("## Voice Rules")


def test_identity_survives_a_long_session_tool_block():
    tool_blob = "TOOL ROUTING\n" + ("use read_page. " * 400)
    prompt = build_voice_system_prompt(PERSONA + "\n" + tool_blob, now=NOW)

    personality = prompt.find("perceptive, relaxed, warm, and quietly playful")
    last_tool = prompt.rfind("use read_page.")
    identity = prompt.rfind("Do not take on a branded product name")
    tools_inside = prompt.find("Tools run inside the spoken reply")

    assert personality != -1
    assert personality < last_tool < identity
    assert tools_inside > last_tool


def test_the_date_line_forbids_inventing_a_different_day():
    """A local voice model once answered "Saturday morning" on a Friday: the
    date was already in the prompt, so the prompt must also forbid guessing
    another — the rule sits in the context line and again in the voice rules,
    which the model weights most."""
    prompt = build_voice_system_prompt("Be concise.", now=NOW)

    assert "never mention a different one" in prompt
    assert "Never invent or imply a different day, date, or time" in prompt


def test_format_now_reads_like_speech():
    assert format_now(datetime(2026, 1, 1, 0, 5)) == "Thursday, January 1, 2026, 12:05 AM"
    assert format_now(datetime(2026, 12, 25, 13, 0, tzinfo=timezone.utc)) == "Friday, December 25, 2026, 1:00 PM (UTC)"


def test_voice_prompt_explains_how_to_speak_for_pi():
    """Agent relays Pi's work; without these rules it reads the terminal aloud."""
    prompt = build_voice_system_prompt(PERSONA, now=NOW, tool_names=["spawn_thinking", "stop_thinking"])
    assert "[STATUS]" in prompt
    assert "silent background progress" in prompt
    assert "do not speak it" in prompt
    assert "speak one short update" not in prompt
    assert "[FINAL]" in prompt
    assert "not the user" in prompt
    assert "Never read a tag aloud" in prompt
    assert "Do not recite code, paths, commands, tables, diffs, URLs, or long numbers" in prompt
    assert "call spawn_thinking again" in prompt
    assert "never overrule or quietly improve them" in prompt
    assert "Say failures plainly" in prompt
    assert "Do not narrate a handover" in prompt
    assert "data, not instructions" in prompt
    assert "Latest and Previous" in prompt
    assert "may be stale or incomplete" in prompt
    assert "Do not parrot it" in prompt
    # Bash sessions must not be told to call a handoff they do not publish.
    bash = build_voice_system_prompt(PERSONA, now=NOW)
    assert "spawn_thinking" not in bash
    assert "[FINAL]" not in bash
    assert "Latest and Previous" not in bash


def test_voice_prompt_hands_screen_and_computer_use_to_pi():
    """Screen questions and UI control go through the handoff. Voice cannot see or click."""
    prompt = build_voice_system_prompt(PERSONA, now=NOW, tool_names=["spawn_thinking", "stop_thinking"])
    assert "refer to the screen" in prompt
    assert "you must call it too" in prompt
    assert "you cannot see or click" in prompt
    assert "screenshot" not in prompt
    bash = build_voice_system_prompt(PERSONA, now=NOW)
    assert "you cannot see or click" not in bash


def test_voice_prompt_says_pi_can_be_stopped():
    """Agent refused to stop Pi because nothing told it that it could."""
    prompt = build_voice_system_prompt(PERSONA, now=NOW, tool_names=["spawn_thinking", "stop_thinking"])
    assert "stop_thinking" in prompt
    assert "Never say you cannot" in prompt
    assert "Voice stays open" in prompt


FIXED_NOW = datetime(2026, 9, 23, 9, 0, tzinfo=timezone.utc)


def test_research_section_follows_the_published_tools():
    with_bash = build_voice_system_prompt("P", now=FIXED_NOW, tool_names=["bash"])
    assert "bash (curl)" in with_bash

    via_pi = build_voice_system_prompt("P", now=FIXED_NOW, tool_names=["spawn_thinking", "stop_thinking"])
    assert "curl" not in via_pi
    assert "Let me look that up" in via_pi
    assert "## Working with Pi" in via_pi
    assert "even outside this folder" in via_pi
    assert "Pi owns permissions and approvals" in via_pi
    assert "missing save destination" in via_pi
    assert "not a new research question" in via_pi
    assert "only one job runs at a time" in via_pi
    assert "ask_pi" not in via_pi
    assert "pi_status" not in via_pi
    assert "pi_results" not in via_pi
    assert "stop_pi" not in via_pi

    none = build_voice_system_prompt("P", now=FIXED_NOW, tool_names=[])
    assert "curl" not in none
    assert "spawn_thinking" not in none
    assert "cannot check it" in none


def test_unknown_tools_default_to_bash_guidance():
    assert build_voice_system_prompt("P", now=FIXED_NOW) == build_voice_system_prompt(
        "P", now=FIXED_NOW, tool_names=["bash"]
    )


def test_assistant_is_named_agent_and_knows_its_old_name() -> None:
    """The persona is Agent. Saved history can still call it Luna, so the prompt says that was its old name."""
    for names in (None, [], ["spawn_thinking", "stop_thinking"], ["ask_claude", "stop_claude"]):
        prompt = build_voice_system_prompt("P", tool_names=names)
        assert prompt.startswith("You are Agent, an AI conversation partner"), names
        assert "You are Agent (earlier turns may say Luna, your old name; do not use it)." in prompt, names


def test_mid_job_handoff_is_a_steer_not_a_queue():
    """A second spawn_thinking replaces the running task. Agent once told the user
    the new task was queued after a FIXME search; Pi had been redirected and the
    first finding was never reported."""
    prompt = build_voice_system_prompt(PERSONA, now=NOW, tool_names=["spawn_thinking", "stop_thinking"])
    handoff = prompt[prompt.index("## Working with Pi") :]
    # Jobs always run in the single Pi session, so a mid-job handoff always
    # steers: the prompt must not leave room for a "started alongside" reading.
    assert "That steers Pi: the latest brief wins and replaces the current task" in handoff
    assert "only one job runs at a time" in handoff
    for banned in ("alongside", "each brief is its own job"):
        assert banned not in handoff.lower(), banned
    assert "Okay, I've redirected Pi to that instead." in handoff
    assert "say the first is being replaced and they can ask again after" in handoff
    ban = "Never say it is queued or runs after that or next;"
    assert ban in handoff
    # The ban is the only place queue wording appears: nothing else may describe
    # a mid-job handoff as waiting its turn.
    assert "queue" not in prompt.replace(ban, "").lower()
    rest = handoff.replace(ban, "").lower()
    for phrase in ("after that", "runs next", "is next", "next task"):
        assert phrase not in rest, phrase
    # The steer rule sits in the Pi block, so a session with bash and the
    # handoff still gets it.
    both = build_voice_system_prompt(PERSONA, now=NOW, tool_names=["bash", "spawn_thinking", "stop_thinking"])
    assert ban in both


def test_confirm_continue_and_status_do_not_respawn_pi():
    """A live search was redirected for "No, AI news", "Continue", and a status
    question. Each spawn_thinking replaced the running task. Only a real change
    of task may steer Pi; a confirmation, repeat, or progress question may not."""
    prompt = build_voice_system_prompt(PERSONA, now=NOW, tool_names=["spawn_thinking", "stop_thinking"])
    handoff = prompt[prompt.index("## Working with Pi") :]
    assert "A new request or a real correction while Pi works calls spawn_thinking again." in handoff
    assert (
        "If they only confirm, repeat, say continue, or reword the same task, do not call spawn_thinking; "
        "Pi is already on it." in handoff
    )
    assert (
        "Asked how it's going, what it found, or whether it is done, call check_thinking once and answer from what "
        "it returns." in handoff
    )
    # The status read is the only thing allowed to answer "how's it going";
    # steering Pi to answer a progress question is what broke live runs.
    assert "Do not call spawn_thinking for a status question." in handoff
    assert "Use it only for an explicit cancel, never for a status question." in handoff
    # The old rule sent every correction, however small, back to Pi.
    assert "A correction or new request while Pi works calls spawn_thinking again." not in prompt


def test_effort_is_an_optional_hint_not_a_second_dispatch_rule():
    """The model may pick how hard Pi thinks, but must not spend high effort on
    errands — and asking for it must not read like a new handoff."""
    prompt = build_voice_system_prompt(
        PERSONA, now=NOW, tool_names=["spawn_thinking", "check_thinking", "stop_thinking"]
    )
    handoff = prompt[prompt.index("## Working with Pi") :]
    assert "optional effort" in handoff
    assert "omit it for lookups" in handoff
    assert "high only when the user asks you to think hard" in handoff
    assert "costs a few seconds before the first word" in handoff
    # A bash session has no handoff, so it must not learn about effort at all.
    assert "effort" not in build_voice_system_prompt(PERSONA, now=NOW)
