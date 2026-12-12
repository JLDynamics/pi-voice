import logging

from chatbot.pipeline.turn_trace import timeline, trace


def test_trace_reports_only_numeric_turn_metrics(caplog):
    with caplog.at_level(logging.INFO):
        trace("turn_3", 1, "audio", 1243.6)
        trace("turn_3", 0, "cue")
        trace("private text", 2, "cue")
    assert "private text" not in caplog.text
    rows = list(timeline([*caplog.messages, "transcript: private text", "voice-timing turn_2 1 audio 3 secret"]))
    assert rows == [
        {"turn": "turn_3", "revision": 1, "stage": "audio", "ms": 1244},
        {"turn": "turn_3", "revision": 0, "stage": "cue"},
    ]
