import itertools

import pytest

from pam_analyzer.widgets.playback_clock import PlaybackClock

_FRAME_S = 0.016


class _Now:
    def __init__(self) -> None:
        self.s = 0.0

    def __call__(self) -> float:
        return self.s


@pytest.fixture
def now(qapp) -> _Now:
    return _Now()


@pytest.fixture
def clock(now) -> PlaybackClock:
    return PlaybackClock(now=now)


def _ffmpeg_reports(until_s: float) -> list[tuple[float, float]]:
    """(time, position) pairs as traced on QMediaPlayer's FFmpeg backend: every 100 ms, in 85.33 ms steps."""
    buffer_s = 4096 / 48_000
    reports = []
    t = 0.1
    while t < until_s:
        reports.append((t, (t // buffer_s) * buffer_s))
        t += 0.1
    return reports


def _frames(clock: PlaybackClock, now: _Now, reports: list[tuple[float, float]], until_s: float):
    """(time, position) at each frame, with the reports fed in between as they arrive."""
    pending = list(reports)
    frames = []
    while now.s < until_s:
        while pending and pending[0][0] <= now.s:
            clock.report(pending.pop(0)[1])
        frames.append((now.s, clock.position()))
        now.s += _FRAME_S
    return frames


def test_runs_at_wall_clock_speed_between_reports(clock, now):
    now.s = 100.0
    clock.seek(10.0)
    clock.start()

    now.s = 100.25

    assert clock.position() == 10.25


def test_follows_buffer_steps_without_jumps(clock, now):
    clock.start()
    frames = _frames(clock, now, _ffmpeg_reports(5.0), 5.0)

    steps = [b[1] - a[1] for a, b in itertools.pairwise(frames)]
    # Each frame moves close to one frame's worth of time, where the raw reports move 0 or 85 ms
    assert all(0.8 * _FRAME_S < step < 1.2 * _FRAME_S for step in steps)
    assert all(abs(position - t) < 0.1 for t, position in frames)


def test_takes_a_jump_at_once(clock, now):
    clock.start()
    now.s = 0.1

    clock.report(30.0)

    assert clock.position() == 30.0


def test_stands_still_while_stopped(clock, now):
    clock.seek(10.0)

    now.s = 3.0

    assert clock.position() == 10.0


def test_starts_from_the_last_seek(clock, now):
    clock.seek(10.0)
    now.s = 3.0
    clock.start()

    now.s = 3.5

    assert clock.position() == 10.5


def test_stopping_moves_to_the_given_position(clock, now):
    moves = []
    clock.moved.connect(moves.append)
    clock.start()
    now.s = 1.0

    clock.stop(0.98)

    assert moves == [0.98]
    assert clock.position() == 0.98
