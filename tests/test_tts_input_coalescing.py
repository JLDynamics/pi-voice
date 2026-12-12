from queue import Queue
from threading import Event

import numpy as np

from chatbot.pipeline.control import SESSION_END
from chatbot.pipeline.messages import EndOfResponse, TTSInput
from chatbot.TTS.siri_tts_handler import SiriTTSHandler


def _make_handler():
    handler = object.__new__(SiriTTSHandler)
    handler.queue_in = Queue()
    handler.queue_out = Queue()
    handler.stop_event = Event()
    return handler


def test_coalesce_merges_ready_sentences_and_leaves_response_end():
    handler = _make_handler()

    handler.queue_in.put(TTSInput(text="Second sentence.", language_code="en"))
    handler.queue_in.put(TTSInput(text="Third sentence.", language_code="en"))
    handler.queue_in.put(EndOfResponse())

    text = handler._coalesce(TTSInput(text="First sentence.", language_code="en"))

    assert text == "First sentence. Second sentence. Third sentence."
    remaining = handler.queue_in.get_nowait()
    assert isinstance(remaining, EndOfResponse)


def test_coalesce_stops_before_control_messages():
    handler = _make_handler()

    handler.queue_in.put(SESSION_END)
    text = handler._coalesce(TTSInput(text="Hello.", language_code="en"))

    assert text == "Hello."
    assert handler.queue_in.get_nowait() == SESSION_END


def test_slower_nora_spaces_phrases_but_never_delays_a_new_answer(monkeypatch):
    monkeypatch.delenv("SIRI_RATE", raising=False)
    handler = _make_handler()
    handler.voice = "Nora"
    handler._common_setup(Event(), None, None, None, None, "siri")
    block = np.ones(handler.blocksize, dtype=np.int16)
    handler._process = lambda text: iter([block])

    def render(turn):
        return np.concatenate(list(handler.process(TTSInput(text="Hi.", language_code="en", turn_id=turn))))

    assert np.array_equal(render("one"), block)
    second = render("one")
    assert len(second) == 18 * handler.blocksize
    assert not second[: -handler.blocksize].any()
    assert np.array_equal(render("two"), block)
    list(handler.process(EndOfResponse()))
    assert np.array_equal(render("two"), block)
