"""The player clock following phazor's position, and the lyrics clock."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tauon.t_modules.t_enums import Backend, PlayingState
from tauon.t_modules.t_main import Tauon
from tauon.t_modules.t_phazor import SYNC_GAIN, SYNC_SETTLE, SYNC_STEP, ClockFollow


class FakeTimer:
	def __init__(self) -> None:
		self.elapsed = 0.0

	def set(self) -> None:
		self.elapsed = 0.0

	def get(self) -> float:
		return self.elapsed


def follower() -> ClockFollow:
	follow = ClockFollow()
	follow.timer = FakeTimer()
	return follow


def test_small_gap_eased_out() -> None:
	follow = follower()
	assert follow.step(10.0, 10.05) == pytest.approx(10.0 + 0.05 * SYNC_GAIN)
	assert follow.step(10.0, 9.95) == pytest.approx(10.0 - 0.05 * SYNC_GAIN)


def test_step_is_capped() -> None:
	assert follower().step(10.0, 10.25) == pytest.approx(10.0 + SYNC_STEP)


def test_converges() -> None:
	follow = follower()
	clock = 10.0
	for _ in range(60):
		clock = follow.step(clock, 10.08)
	assert clock == pytest.approx(10.08, abs=0.001)


def test_nothing_to_follow() -> None:
	follow = follower()
	assert follow.step(10.0, None) == 10.0
	assert follow.step(10.0, -0.5) == 10.0


def test_jump_waits_before_snapping() -> None:
	follow = follower()
	# A seek that hasn't reached the output yet
	assert follow.step(30.0, 12.0) == 30.0
	follow.timer.elapsed = SYNC_SETTLE / 2
	assert follow.step(30.0, 12.0) == 30.0
	follow.timer.elapsed = SYNC_SETTLE + 0.01
	assert follow.step(30.0, 12.0) == 12.0


def test_jump_that_resolves_is_forgotten() -> None:
	follow = follower()
	follow.step(30.0, 12.0)
	follow.timer.elapsed = 10.0
	# The output caught up, so the old jump mustn't snap the clock later
	follow.step(30.0, 30.01)
	assert follow.step(30.0, 12.0) == 30.0


# get_real_time

def make_tauon(heard: float | None, decode: float = 20.0, latency: float = 0.03,
		state: PlayingState = PlayingState.PLAYING, offset: int = -150) -> Tauon:
	tauon = Tauon.__new__(Tauon)
	tauon.prefs = SimpleNamespace(backend=Backend.PHAZOR, sync_lyrics_time_offset=offset)
	tauon.pctl = SimpleNamespace(
		read_heard_time=lambda: heard, decode_time=decode, output_latency=latency, playing_state=state)
	return tauon


def test_real_time_uses_heard_position() -> None:
	assert make_tauon(heard=19.97).get_real_time() == pytest.approx(19.97 + 0.15)


def test_real_time_falls_back_to_decode_minus_latency() -> None:
	assert make_tauon(heard=None).get_real_time() == pytest.approx(20.0 - 0.03 + 0.15)


def test_real_time_paused_uses_decode_time() -> None:
	tauon = make_tauon(heard=None, state=PlayingState.PAUSED)
	assert tauon.get_real_time() == pytest.approx(20.0 + 0.15)


def test_real_time_never_negative() -> None:
	assert make_tauon(heard=0.0, offset=500).get_real_time() == 0


# v83 migration: the old -150 ms lyrics offset default is dropped

@pytest.mark.parametrize(("stored", "expected"), [(-150, 0), (-300, -300), (0, 0), (200, 200)])
def test_v83_resets_old_lyrics_offset_default(tmp_path, stored: int, expected: int) -> None:
	from tauon.t_modules.t_db_migrate import database_migrate
	prefs = SimpleNamespace(sync_lyrics_time_offset=stored)
	database_migrate(
		tauon=SimpleNamespace(), db_version=82, master_library={}, legacy_track_misc={},
		install_mode=False, multi_playlist=[], a_cache_dir="",
		cache_directory=tmp_path, config_directory=tmp_path, install_directory=tmp_path, user_directory=tmp_path,
		gui=SimpleNamespace(), gen_codes={}, prefs=prefs, radio_playlists=[], theme=0, p_force_queue=[],
	)
	assert prefs.sync_lyrics_time_offset == expected


def test_new_profiles_default_to_no_offset() -> None:
	from tauon.t_modules.t_prefs import Prefs
	assert Prefs.__dataclass_fields__["sync_lyrics_time_offset"].default == 0
