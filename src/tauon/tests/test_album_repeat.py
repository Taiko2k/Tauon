# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_main import PlayerCtl, PlayingState, StopMode
from tauon.tests.test_ban import ban, make_pctl

ALBUMS = [[1, 2, 3], [4, 5, 6], [7]]


def repeat_album(folders: list[list[int]] = ALBUMS, *, playing: int, repeat: bool = True) -> PlayerCtl:
	pctl = make_pctl(folders)
	pctl.repeat_mode = pctl.album_repeat_mode = repeat
	pctl.prefs.back_restarts = False
	pctl.prefs.album_mode = False
	pctl.prefs.end_setting = "stop"
	pctl.gui.combo_mode = False
	pctl.tauon.notify_song = Mock()
	pctl.track_queue = [playing]
	pctl.playlist_playing_position = pctl.playing_playlist().index(playing)
	return pctl


def playing(pctl: PlayerCtl) -> int:
	track_id = pctl.track_queue[pctl.queue_step]
	assert pctl.playing_playlist()[pctl.playlist_playing_position] == track_id
	return track_id


@pytest.mark.parametrize(("start", "expected"), [(4, 6), (5, 4), (1, 3), (7, 7)])
def test_previous_stays_in_the_album(start: int, expected: int) -> None:
	pctl = repeat_album(playing=start)
	pctl.back()
	assert playing(pctl) == expected


@pytest.mark.parametrize(("start", "expected"), [(6, 4), (5, 6), (3, 1), (7, 7)])
def test_next_stays_in_the_album(start: int, expected: int) -> None:
	pctl = repeat_album(playing=start)
	assert pctl.advance(dry=True) == expected
	pctl.advance()
	assert playing(pctl) == expected


def test_without_album_repeat_the_buttons_leave_the_album() -> None:
	pctl = repeat_album(playing=4, repeat=False)
	pctl.back()
	assert playing(pctl) == 3
	pctl = repeat_album(playing=6, repeat=False)
	pctl.advance()
	assert playing(pctl) == 7


def test_track_repeat_alone_does_not_loop_the_album() -> None:
	pctl = repeat_album(playing=6)
	pctl.album_repeat_mode = False
	pctl.advance()
	assert playing(pctl) == 7


def test_wrapping_steps_over_bans_in_the_album() -> None:
	pctl = repeat_album(playing=5)
	pctl.prefs.ban_skip_normal = True
	ban(pctl, 4, 6)
	pctl.advance()
	assert playing(pctl) == 5
	pctl.back()
	assert playing(pctl) == 5


def test_position_out_of_sync_follows_the_playing_track() -> None:
	pctl = repeat_album(playing=4)
	pctl.playlist_playing_position = 0
	pctl.back()
	assert playing(pctl) == 6


def make_track_end(pctl: PlayerCtl) -> PlayerCtl:
	pctl.tauon.chrome_mode = False
	pctl.windows_progress = SimpleNamespace(update=Mock())
	pctl.lfm_scrobbler = SimpleNamespace(a_sc=False, start_queue=Mock())
	pctl.multi_playlist[0].persist_time_positioning = False
	for track in pctl.master_library.values():
		track.is_network = False
	pctl.commit = None
	pctl.ab_repeat_a = pctl.ab_repeat_b = -1
	pctl.playing_length = 100
	pctl.decode_time = pctl.playing_time = pctl.a_time = 99.5
	pctl.pause_queue = False
	return pctl


def test_track_end_loops_back_to_the_album_start() -> None:
	pctl = make_track_end(repeat_album(playing=6))
	pctl.test_progress()
	assert playing(pctl) == 4


def test_stop_after_album_still_stops_where_the_album_loops() -> None:
	pctl = make_track_end(repeat_album(playing=6))
	pctl.stop_mode = StopMode.ALBUM
	pctl.stop = Mock()
	pctl.test_progress()
	pctl.stop.assert_called_once()
	assert pctl.stop_mode == StopMode.OFF
	assert playing(pctl) == 6
	assert pctl.playing_state == PlayingState.PLAYING
