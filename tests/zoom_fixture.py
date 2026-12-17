"""No Zoom calls: one fake, number-bound audio session per attempt."""
from unittest.mock import Mock


def fake_audio():
    audio = Mock()
    audio.audio_state.return_value = "not_joined"
    audio.ensure_audio_joined.return_value = "muted"
    audio.ensure_muted.return_value = True
    audio.leave.return_value = True
    return audio


def fake_handoff(meeting, store, run_id, active):
    """Unit boundary only. CalendarAudio exercises real pending + watch."""
    return active() and store.settle_join(meeting.attempt, "dispatched") == "dispatched"
