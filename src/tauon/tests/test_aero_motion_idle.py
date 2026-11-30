"""Candy Factory's ambient motion winds down while idle and starts again on focus or playback."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tauon.t_modules.t_aero import Aero
from tauon.t_modules.t_enums import PlayingState


def make_aero(state: PlayingState = PlayingState.PLAYING) -> tuple[Aero, SimpleNamespace]:
	aero = Aero.__new__(Aero)
	env = SimpleNamespace(focused=True)
	aero.prefs = SimpleNamespace(aero_motion=True)
	aero.gui = SimpleNamespace(lowered=False)
	aero.tauon = SimpleNamespace(pctl=SimpleNamespace(playing_state=state))
	aero.motion_speed = 1.0
	aero.motion_clock = 0.0
	aero._sky_clock = 0.0
	aero._motion_t = 1000.0
	aero._unfocused_since = None
	aero._idle_since = None
	aero._window_focused = lambda: env.focused
	return aero, env


def run(aero: Aero, start: float, seconds: float, step: float = 1 / 60) -> float:
	t = start
	for _ in range(round(seconds / step)):
		t += step
		aero._step_motion(t)
	return t


def test_unfocused_window_winds_down_and_refocus_starts_it_again() -> None:
	aero, env = make_aero()
	env.focused = False
	t = run(aero, 1000.0, Aero.IDLE_AFTER - 1)
	assert aero.motion_speed == 1.0
	t = run(aero, t, 2)
	assert 0 < aero.motion_speed < 1
	t = run(aero, t, Aero.WIND_DOWN)
	assert aero.motion_speed == 0
	clock = aero.motion_clock
	t = run(aero, t, 5)
	assert aero.motion_clock == clock

	env.focused = True
	t = run(aero, t, Aero.WIND_UP / 2)
	assert 0 < aero.motion_speed < 1
	run(aero, t, Aero.WIND_UP)
	assert aero.motion_speed == 1.0


def test_wind_down_slows_rather_than_stops() -> None:
	aero, env = make_aero()
	env.focused = False
	t = run(aero, 1000.0, Aero.IDLE_AFTER + 0.01)
	steps = []
	for _ in range(3):
		clock = aero.motion_clock
		t = run(aero, t, 1)
		steps.append(aero.motion_clock - clock)
	# Each second covers less ground than the one before
	assert steps[0] > steps[1] > steps[2] > 0


@pytest.mark.parametrize("state", [PlayingState.STOPPED, PlayingState.PAUSED])
def test_nothing_playing_winds_down_and_playback_starts_it(state: PlayingState) -> None:
	aero, _env = make_aero(state)
	t = run(aero, 1000.0, Aero.IDLE_AFTER + Aero.WIND_DOWN + 1)
	assert aero.motion_speed == 0
	aero.tauon.pctl.playing_state = PlayingState.PLAYING
	run(aero, t, Aero.WIND_UP + 0.1)
	assert aero.motion_speed == 1.0


def test_refocus_wakes_a_stopped_player_for_another_while() -> None:
	aero, env = make_aero(PlayingState.STOPPED)
	env.focused = False
	t = run(aero, 1000.0, Aero.IDLE_AFTER + Aero.WIND_DOWN + 1)
	assert aero.motion_speed == 0
	env.focused = True
	t = run(aero, t, Aero.WIND_UP + 0.1)
	assert aero.motion_speed == 1.0
	run(aero, t, Aero.IDLE_AFTER + Aero.WIND_DOWN)
	assert aero.motion_speed == 0


def test_playing_and_focused_keeps_moving() -> None:
	aero, _env = make_aero()
	run(aero, 1000.0, Aero.IDLE_AFTER * 3)
	assert aero.motion_speed == 1.0


def test_motion_off_or_lowered_stops_at_once() -> None:
	aero, _env = make_aero()
	aero.prefs.aero_motion = False
	aero._step_motion(1000.1)
	assert aero.motion_speed == 0
	aero.prefs.aero_motion = True
	aero.gui.lowered = True
	aero.motion_speed = 1.0
	aero._step_motion(1000.2)
	assert aero.motion_speed == 0


def test_sky_keeps_full_speed_when_the_clock_is_read_mid_frame() -> None:
	"""The seek tube and play orb step the clock during a frame; the sky still gets all of it."""
	aero, _env = make_aero()
	t = 1000.0
	moved = 0.0
	for _ in range(60):
		t += 1 / 60
		aero._step_motion(t)  # begin_frame's step
		moved += aero._sky_advance()
		aero._step_motion(t + 0.008)  # the seek tube, later in the frame
	assert moved == pytest.approx(1.0, abs=0.01)
