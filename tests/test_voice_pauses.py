from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest

from chatbot.pipeline.speculative_turns import SpeculativeTurnTracker
from chatbot.STT.turn_timing import hesitation_only, pause_budget_s, thinking_pause_ms


@pytest.mark.parametrize(
    "text", ["I'm being.", "Yeah, you know, um,", "Come out and then.", "Be able to", "I can, uh..."]
)
def test_unfinished_words_override_confident_acoustic_end(text):
    assert pause_budget_s(text, 0.95, 800, 3400) == 2.6


@pytest.mark.parametrize("text", ["Can you hear me?", "Stop.", "Thanks!", "I'm done."])
def test_clear_requests_keep_short_path(text):
    assert pause_budget_s(text, 0.1, 800, 3400) == 0


def test_acoustic_uncertainty_and_existing_silence_count_toward_budget(monkeypatch):
    assert (
        0
        < pause_budget_s("I was just chatting.", 0.4, 800, 3400)
        < pause_budget_s("I was just chatting.", 0.1, 800, 3400)
    )
    assert 0 < pause_budget_s("I was just chatting.", 0.9, 800, 3400) < 2
    assert pause_budget_s("Let me think.", 0.0, 3600, 3400) == 0
    monkeypatch.setenv("VOICE_THINKING_PAUSE_MS", "0")
    assert pause_budget_s("Um.", 0.1, 800, thinking_pause_ms()) == 0
    monkeypatch.setenv("VOICE_THINKING_PAUSE_MS", "invalid")
    assert thinking_pause_ms() == 5500


@pytest.mark.parametrize("resume", [True, False])
def test_pause_waits_for_verification_but_only_owner_replaces_turn(resume):
    tracker = SpeculativeTurnTracker()
    tracker.observe("phrase", 0)
    tracker.checking_speaker(True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(tracker.wait_for_continuation, "phrase", 0, 0.01)
        deadline = monotonic() + 1
        while not tracker.awaiting_continuation("phrase", 0) and monotonic() < deadline:
            sleep(0.001)
        sleep(0.02)
        assert not result.done()
        if resume:
            assert tracker.begin_reopen_candidate("phrase", 0) == 1
            assert tracker.confirm_reopen_candidate("phrase", 0, 1)
        tracker.checking_speaker(False)
        assert result.result(timeout=0.5) is not resume
        assert not tracker.awaiting_continuation("phrase", 0)


def test_adapts_to_verified_pauses_and_restarts_even_when_acoustics_say_done():
    def forecast(history, revision=0):
        return pause_budget_s("I have been testing the changes.", 0.95, 800, 5500, pauses_ms=history, revision=revision)

    fast = (1100,) * 16
    slow = (3500,) * 16
    assert forecast(fast) < forecast(()) < forecast(slow) < forecast(slow, 2)
    assert forecast((4200,) * 16, 7) == 4.7
    assert forecast(fast + (7999,)) == forecast(fast)
    assert pause_budget_s("Yeah, I think.", 0.97, 800, 5500) == 4.7
    assert pause_budget_s("Um, you know, I tried it.", 0.95, 800, 5500) > forecast(())
    assert pause_budget_s("Then, um, how many days are in a week?", 0.03, 800, 5500, pauses_ms=slow, revision=4) == 0
    assert pause_budget_s("I tried it, that's all.", 0.03, 800, 5500, pauses_ms=slow, revision=4) == 0


def test_fluent_direct_request_does_not_need_a_question_mark():
    assert pause_budget_s("Please tell me how many days there are in a week.", 0.96, 800, 5500) == 0
    assert pause_budget_s("Please tell me about.", 0.96, 800, 5500) == 4.7
    assert pause_budget_s("Please tell me, um, something.", 0.96, 800, 5500) > 0


def test_only_isolated_filled_pauses_are_silent():
    assert hesitation_only("Um.")
    assert hesitation_only("Uh, umm...")
    for answer in ("Yes.", "No.", "Um, no.", "I was wondering, um", "Uhm, can you hear me?"):
        assert not hesitation_only(answer)


@pytest.mark.parametrize("resume", [True, False])
def test_speech_during_generation_rechecks_identity_before_first_word(resume):
    tracker = SpeculativeTurnTracker()
    tracker.observe("phrase", 0)
    assert tracker.wait_for_continuation("phrase", 0, 0, reply_guard_s=0)
    assert tracker.awaiting_continuation("phrase", 0)
    tracker.checking_speaker(True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(tracker.release_reply, "phrase", 0)
        with pytest.raises(TimeoutError):
            result.result(timeout=0.03)
        if resume:
            assert tracker.begin_reopen_candidate("phrase", 0) == 1
            assert tracker.confirm_reopen_candidate("phrase", 0, 1)
        tracker.checking_speaker(False)
        assert result.result(timeout=0.5) is not resume
    if not resume:
        tracker.checking_speaker(True)
        assert tracker.release_reply("phrase", 0)  # later chunks do not pause


def test_stalled_mic_cannot_deadlock_a_draft_and_reset_clears_guard():
    tracker = SpeculativeTurnTracker()
    tracker._SPEAKER_CHECK_TIMEOUT_S = 0.02
    tracker.observe("phrase", 0)
    assert tracker.wait_for_continuation("phrase", 0, 0, reply_guard_s=0)
    tracker.checking_speaker(True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(tracker.release_reply, "phrase", 0).result(timeout=0.5)
    assert tracker.wait_for_continuation("phrase", 0, 0, reply_guard_s=1)
    tracker.reset()
    assert not tracker.awaiting_continuation("phrase", 0)


def test_listening_cue_needs_sustained_unfinished_speech_and_time_to_resume():
    from chatbot.STT.turn_timing import listening_pause

    assert listening_pause("It took a while and then.", 13000, 0.9, 2.0)
    assert listening_pause("We have to wait a few weeks, and he was asking me, um", 10592, 0.7, 2)
    assert not listening_pause("I'm trying to find the word. Please wait a moment.", 14000, 0.1, 3)
    assert listening_pause("I was thinking about a garden.", 11000, 0.15, 2.0)
    assert not listening_pause("It took a while and then.", 4000, 0.15, 2.0)
    assert not listening_pause("It took a while and then.", 14000, 0.15, 0.7)
    assert not listening_pause("What do you think?", 14000, 0.10, 3.5)
    assert not listening_pause("Give me a second.", 14000, 0.10, 3.5)
    assert not listening_pause("I don't want to be interrupted. Let me think.", 14000, 0.10, 3.5)


def test_pause_plan_accounts_for_elapsed_stt_and_reserves_output_guard():
    from chatbot.STT.turn_timing import plan_pause

    def plan(text, verified=True, elapsed=0.4):
        return plan_pause(
            text,
            probability=0.1,
            silence_ms=800,
            maximum_ms=5500,
            pauses_ms=(),
            revision=1,
            elapsed_s=elapsed,
            verified=verified,
            active_ms=14000,
        )

    paused = plan("I was going to...")
    assert paused.wait_s == pytest.approx(3.65)
    assert paused.guard_s == pytest.approx(0.65) and paused.cue
    unverified = plan("I was going to...", verified=False)
    assert unverified.wait_s == pytest.approx(4.3)
    assert unverified.guard_s is None and not unverified.cue
    clear = plan("What day is it?")
    assert clear.wait_s == 0 and clear.guard_s == pytest.approx(0.2) and not clear.cue
    expired = plan("I was going to...", elapsed=5)
    assert expired.wait_s == expired.guard_s == 0 and not expired.cue
