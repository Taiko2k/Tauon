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
		track.is_network = track.is_cue = track.is_embed_cue = False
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


def join_discs(pctl: PlayerCtl) -> PlayerCtl:
	"""Make the first two folders CD1 and CD2 of one album."""
	for track_id in (1, 2, 3, 4, 5, 6):
		track = pctl.master_library[track_id]
		track.parent_folder_path = "/music/Set/CD1" if track_id < 4 else "/music/Set/CD2"
		track.album = "Set"
	return pctl


@pytest.mark.parametrize(("start", "following", "previous"), [(3, 4, 2), (6, 1, 5), (1, 2, 6), (7, 7, 7)])
def test_a_disc_set_repeats_as_one_album(start: int, following: int, previous: int) -> None:
	pctl = join_discs(repeat_album(playing=start))
	pctl.advance()
	assert playing(pctl) == following
	pctl = join_discs(repeat_album(playing=start))
	pctl.back()
	assert playing(pctl) == previous


def test_discs_named_in_the_album_tag_repeat_as_one_album() -> None:
	pctl = repeat_album(playing=6)
	for track_id in (1, 2, 3, 4, 5, 6):
		pctl.master_library[track_id].album = "Set (Disc 1)" if track_id < 4 else "Set (Disc 2)"
	pctl.advance()
	assert playing(pctl) == 1


def test_same_named_editions_do_not_join() -> None:
	pctl = repeat_album(playing=6)
	for track_id in (1, 2, 3, 4, 5, 6):
		pctl.master_library[track_id].album = "Set"
	pctl.advance()
	assert playing(pctl) == 4


@pytest.mark.parametrize("true_shuffle", [True, False])
def test_shuffled_repeat_covers_every_disc_and_nothing_else(true_shuffle: bool) -> None:
	pctl = join_discs(repeat_album(playing=1))
	pctl.random_mode = True
	pctl.prefs.true_shuffle = true_shuffle
	played = set()
	for _ in range(12 if true_shuffle else 200):
		pctl.advance()
		played.add(playing(pctl))
	assert played == {1, 2, 3, 4, 5, 6}


@pytest.mark.parametrize("mode", [StopMode.ALBUM, StopMode.ALBUM_PERSIST])
@pytest.mark.parametrize(("start", "stops"), [(3, False), (6, True)])
def test_stop_after_album_waits_for_the_last_disc(mode: StopMode, start: int, stops: bool) -> None:
	pctl = make_track_end(join_discs(repeat_album(playing=start, repeat=False)))
	pctl.stop_mode = mode
	pctl.stop = Mock()
	pctl.start_commit = Mock()
	pctl.test_progress()
	assert pctl.stop.called == stops
	if not stops:
		pctl.start_commit.assert_called_once_with(4)


@pytest.mark.parametrize("mode", [StopMode.ALBUM, StopMode.ALBUM_PERSIST])
def test_stop_after_album_still_splits_a_mixed_folder_by_album_name(mode: StopMode) -> None:
	pctl = make_track_end(repeat_album(playing=5, repeat=False))
	pctl.master_library[6].album = "Another"
	pctl.stop_mode = mode
	pctl.stop = Mock()
	pctl.test_progress()
	pctl.stop.assert_called_once()


def test_album_shuffle_plays_a_disc_set_through() -> None:
	pctl = join_discs(repeat_album(playing=3, repeat=False))
	pctl.random_mode = pctl.album_shuffle_mode = True
	pctl.advance()
	assert playing(pctl) == 4


def test_album_shuffle_never_starts_at_a_later_disc() -> None:
	for _ in range(30):
		pctl = join_discs(repeat_album([*ALBUMS, [8]], playing=7, repeat=False))
		pctl.random_mode = pctl.album_shuffle_mode = True
		pctl.advance()
		assert playing(pctl) in (1, 8)
