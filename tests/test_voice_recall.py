from chatbot.LLM.voice_recall import focus_recall

PACK = """[Background context from the shared conversation. It may be incomplete or stale.]

Latest:
2026-08-20T16:24:35.000Z User: Get the garden notes from Pi.
2026-08-20T16:24:37.000Z Pi: [Pi result "garden"] The seeds are in planting.txt.

Previous:
2026-08-19T10:05:01.000Z User: Let's call the garden Amber Vale.
2026-08-19T10:05:02.000Z Agent: The garden is called Apple Grove.
2026-08-19T10:05:04.000Z User: Lunch is ready.

[End of background. The next user message is the user talking now.]"""


def msg(text, role="user"):
    return {"role": role, "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}]}


def test_recall_uses_user_and_pi_sources_instead_of_repeating_a_completed_request():
    question = "What did I call the garden and where are the seeds?"
    items = [msg(PACK), msg("Please repeat blue sky."), msg("Blue sky!", "assistant"), msg(question)]
    focus_recall(items)
    assert len(items) == 2
    assert items[0] == msg(PACK)
    assert items[-1]["role"] == "user"
    query = items[-1]["content"][0]["text"]
    assert query.endswith(question)
    assert "Amber Vale" in query and "planting.txt" in query
    assert "Apple Grove" not in query and "Lunch" not in query


def test_recall_keeps_newer_corrections_and_tool_pairs():
    correction = msg("We've renamed the garden Violet Hill.")
    call = {"type": "function_call", "call_id": "c"}
    output = {"type": "function_call_output", "call_id": "c"}
    items = [msg(PACK), correction, call, output, msg("What did we name the garden?")]
    focus_recall(items)
    assert items[1:4] == [correction, call, output]
    assert "Newer corrections" in items[-1]["content"][0]["text"]


def test_recall_skips_unrelated_turns_commands_and_non_replay_chats():
    for text in ("Let's plant a garden.", "What did we name the dog?", "[FINAL] What was the garden called?"):
        items = [msg(PACK), msg(text)]
        focus_recall(items)
        assert items[-1] == msg(text)
    items = [msg("My garden is growing."), msg("What did I call the garden?")]
    focus_recall(items)
    assert items[-1] == msg("What did I call the garden?")


def test_recall_limits_excerpt_size_and_count():
    history = PACK.replace(
        "Lunch is ready.", "\n".join(f"2026-08-21T10:05:0{i}.000Z User: garden " + "x" * 800 for i in range(8))
    )
    items = [msg(history), msg("What did I call the garden?")]
    focus_recall(items)
    assert len(items[-1]["content"][0]["text"]) < 2100
