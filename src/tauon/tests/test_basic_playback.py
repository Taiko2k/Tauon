"""Everyday play-order behaviour of PlayerCtl: next, previous, end of playlist, repeat, shuffle, queue, jump."""
# Copyright © 2026, Tauon contributors

import random
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_enums import PlayingState, StopMode
from tauon.t_modules.t_main import PlayerCtl, queue_item_gen
from tauon.tests.test_ban import make_pctl

TRACKS = [1, 2, 3, 4, 5]


def make_player(ids: list[int] = TRACKS, *, playing: int | None = None) -> PlayerCtl:
	pctl = make_pctl([ids])
	pctl.prefs.back_restarts = False
	pctl.prefs.album_mode = False
	pctl.prefs.end_setting = "stop"
	pctl.gui.combo_mode = False
	pctl.tauon.notify_song = Mock()
	if playing is not None:
		pctl.track_queue = [playing]
		pctl.queue_step = 0
		pctl.playlist_playing_position = ids.index(playing)
	return pctl


def current(pctl: PlayerCtl) -> int:
	return pctl.track_queue[pctl.queue_step]


def queue(pctl: PlayerCtl, *track_ids: int) -> None:
	uuid = pctl.multi_playlist[0].uuid_int
	pctl.force_queue = [queue_item_gen(track_id, TRACKS.index(track_id), uuid) for track_id in track_ids]


def test_next_plays_following_track_and_moves_position() -> None:
	pctl = make_player(playing=2)
	pctl.advance()
	assert current(pctl) == 3
	assert pctl.playlist_playing_position == 2


def test_repeated_next_walks_the_playlist_in_order() -> None:
	pctl = make_player()
	seen = []
	for _step in range(4):
		pctl.advance()
		seen.append(current(pctl))
	assert seen == [2, 3, 4, 5]
	assert pctl.playlist_playing_position == 4


def test_track_end_advance_plays_next_track() -> None:
	pctl = make_player(playing=1)
	pctl.advance(end=True)
	assert current(pctl) == 2


def test_previous_goes_back_one_track() -> None:
	pctl = make_player(playing=3)
	pctl.back()
	assert current(pctl) == 2
	assert pctl.playlist_playing_position == 1


def test_previous_after_next_returns_to_start() -> None:
	pctl = make_player(playing=1)
	pctl.advance()
	pctl.back()
	assert current(pctl) == 1
	assert pctl.playlist_playing_position == 0


def test_previous_at_first_track_stays_put() -> None:
	pctl = make_player(playing=1)
	pctl.back()
	assert current(pctl) == 1
	assert pctl.playlist_playing_position == 0


def test_previous_restarts_track_when_played_past_six_seconds() -> None:
	pctl = make_player(playing=3)
	pctl.prefs.back_restarts = True
	pctl.playing_time = 20
	pctl.seek_time = Mock()
	pctl.back()
	pctl.seek_time.assert_called_once_with(0)
	assert current(pctl) == 3


def test_previous_goes_back_early_in_track_even_with_back_restarts() -> None:
	pctl = make_player(playing=3)
	pctl.prefs.back_restarts = True
	pctl.playing_time = 2
	pctl.seek_time = Mock()
	pctl.back()
	pctl.seek_time.assert_not_called()
	assert current(pctl) == 2


def test_stop_at_end_of_playlist_stops_playback() -> None:
	pctl = make_player(playing=5)
	pctl.prefs.end_setting = "stop"
	pctl.advance(end=True)
	assert pctl.playing_state == PlayingState.STOPPED
	assert current(pctl) == 5


def test_repeat_playlist_wraps_to_first_track() -> None:
	pctl = make_player(playing=5)
	pctl.prefs.end_setting = "repeat"
	pctl.advance(end=True)
	assert current(pctl) == 1
	assert pctl.playlist_playing_position == 0
	assert pctl.playing_state == PlayingState.PLAYING


def test_cycle_with_single_playlist_wraps_to_first_track() -> None:
	pctl = make_player(playing=5)
	pctl.prefs.end_setting = "cycle"
	pctl.multi_playlist[0].hidden = False
	pctl.advance(end=True)
	assert current(pctl) == 1


def test_advance_setting_stops_after_last_playlist() -> None:
	pctl = make_player(playing=5)
	pctl.prefs.end_setting = "advance"
	pctl.advance(end=True)
	assert pctl.playing_state == PlayingState.STOPPED


def test_dry_advance_at_end_of_playlist_returns_none() -> None:
	pctl = make_player(playing=5)
	assert pctl.advance(dry=True) is None


def test_track_end_with_repeat_track_replays_same_track() -> None:
	pctl = make_player(playing=3)
	pctl.repeat_mode = True
	pctl.lfm_scrobbler = SimpleNamespace(a_sc=False, start_queue=Mock())
	pctl.windows_progress = SimpleNamespace(update=Mock())
	pctl.multi_playlist[0].persist_time_positioning = False
	pctl.ab_repeat_a = pctl.ab_repeat_b = -1
	pctl.commit = None
	pctl.tauon.chrome_mode = False
	pctl.stop_mode = StopMode.OFF
	pctl.master_library[3].is_network = False
	pctl.master_library[3].fullpath = "/3.mp3"
	pctl.master_library[3].start_time = 0
	pctl.playing_length = 100
	pctl.decode_time = pctl.playing_time = pctl.a_time = 99.5
	pctl.test_progress()
	assert pctl.playerCommand == "open"
	assert pctl.playerSubCommand == "repeat"
	assert pctl.commit == 3
	assert current(pctl) == 3


def test_manual_next_with_repeat_track_still_moves_on() -> None:
	pctl = make_player(playing=3)
	pctl.repeat_mode = True
	pctl.advance()
	assert current(pctl) == 4


def test_shuffle_plays_every_track_once() -> None:
	random.seed(1234)
	pctl = make_player(playing=1)
	pctl.random_mode = True
	seen = []
	for _step in range(len(TRACKS)):
		pctl.advance(end=True)
		seen.append(current(pctl))
	assert sorted(seen) == TRACKS


def test_shuffle_never_repeats_track_immediately() -> None:
	random.seed(99)
	pctl = make_player(list(range(1, 21)), playing=1)
	pctl.random_mode = True
	previous = current(pctl)
	for _step in range(60):
		pctl.advance(end=True)
		assert current(pctl) != previous
		previous = current(pctl)


def test_shuffle_previous_returns_to_last_played() -> None:
	random.seed(7)
	pctl = make_player(playing=1)
	pctl.random_mode = True
	pctl.advance()
	first = current(pctl)
	pctl.advance()
	pctl.back()
	assert current(pctl) == first


def test_queued_track_plays_before_playlist_order() -> None:
	pctl = make_player(playing=1)
	queue(pctl, 4)
	pctl.advance()
	assert current(pctl) == 4
	assert pctl.playlist_playing_position == 3
	assert pctl.force_queue == []


def test_queue_plays_in_order_then_playlist_resumes_after_queued_track() -> None:
	pctl = make_player(playing=1)
	queue(pctl, 4, 2)
	played = []
	for _step in range(3):
		pctl.advance(end=True)
		played.append(current(pctl))
	assert played == [4, 2, 3]


def test_dry_advance_prefers_queued_track() -> None:
	pctl = make_player(playing=1)
	queue(pctl, 5)
	assert pctl.advance(dry=True) == 5
	assert len(pctl.force_queue) == 1


def test_jump_sets_current_track_and_position() -> None:
	pctl = make_player(playing=1)
	pctl.jump(4, 3)
	assert current(pctl) == 4
	assert pctl.playlist_playing_position == 3


def test_next_after_jump_continues_from_jumped_track() -> None:
	pctl = make_player(playing=1)
	pctl.jump(3, 2)
	pctl.advance()
	assert current(pctl) == 4


def test_previous_after_jump_goes_to_track_before_it() -> None:
	pctl = make_player(playing=1)
	pctl.jump(4, 3)
	pctl.back()
	assert current(pctl) == 3


def test_dry_advance_returns_next_id_without_changing_state() -> None:
	pctl = make_player(playing=2)
	assert pctl.advance(dry=True) == 3
	assert current(pctl) == 2
	assert pctl.playlist_playing_position == 1
	assert pctl.track_queue == [2]


def test_empty_playlist_advance_stops() -> None:
	pctl = make_player()
	pctl.multi_playlist[0].playlist_ids = []
	pctl.stop = Mock()
	pctl.advance()
	pctl.stop.assert_called_once()
