# Copyright © 2026, Tauon contributors

import random
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_enums import PlayingState
from tauon.t_modules.t_extra import StarRecord
from tauon.t_modules.t_main import MenuTrackRef, PlayerCtl, Tauon
from tauon.tests.test_auto_queue import make_auto_queue, queued_ids


def make_pctl(folders: list[list[int]], *, shuffle: bool = False, albums: bool = False) -> PlayerCtl:
	box = make_auto_queue(0)
	pctl = box.pctl
	playlist = [track_id for folder in folders for track_id in folder]
	pctl.multi_playlist[0].playlist_ids = playlist
	pctl.default_playlist = playlist
	pctl.master_library = {
		track_id: SimpleNamespace(
			index=track_id, artist="a", title=str(track_id), filename=f"{track_id}.mp3",
			parent_folder_path=f"folder-{number}", length=60, skips=0,
			album=f"Album {number}", album_artist="a", disc_number="")
		for number, folder in enumerate(folders)
		for track_id in folder
	}
	pctl.star_store = SimpleNamespace(db={}, object_key=lambda track: (track.artist, track.title, track.filename))
	pctl.track_queue = [playlist[0]]
	pctl.queue_step = 0
	pctl.playlist_playing_position = 0
	pctl.playing_state = PlayingState.PLAYING
	pctl.random_mode = shuffle
	pctl.album_shuffle_mode = albums
	pctl.album_repeat_mode = False
	pctl.repeat_mode = False
	pctl.shuffle_pools = {}
	pctl.force_queue = []
	pctl.prefs.true_shuffle = True
	pctl.prefs.album_shuffle_lock_mode = False
	pctl.prefs.playback_follow_cursor = False
	pctl.prefs.ban_skip_shuffle = True
	pctl.prefs.ban_skip_normal = False
	pctl.prefs.banned_folders = set()
	return pctl


def ban(pctl: PlayerCtl, *track_ids: int) -> None:
	for track_id in track_ids:
		track = pctl.master_library[track_id]
		pctl.star_store.db[pctl.star_store.object_key(track)] = StarRecord(hated=True)


def play_on(pctl: PlayerCtl, count: int) -> list[int]:
	played = []
	for _step in range(count):
		pctl.advance(end=True)
		played.append(pctl.track_queue[pctl.queue_step])
	return played


def test_normal_playback_plays_bans_by_default() -> None:
	pctl = make_pctl([[1, 2, 3, 4]])
	ban(pctl, 2)
	assert play_on(pctl, 3) == [2, 3, 4]


def test_normal_playback_steps_over_bans_when_enabled() -> None:
	pctl = make_pctl([[1, 2, 3, 4, 5]])
	pctl.prefs.ban_skip_normal = True
	ban(pctl, 2, 3)
	assert pctl.advance(dry=True) == 4
	assert play_on(pctl, 2) == [4, 5]


def test_normal_playback_ends_when_only_bans_are_left() -> None:
	pctl = make_pctl([[1, 2, 3]])
	pctl.prefs.ban_skip_normal = True
	ban(pctl, 2, 3)
	assert pctl.advance(dry=True) is None
	pctl.advance(end=True)
	assert pctl.playing_state == PlayingState.STOPPED


def test_normal_playback_repeat_skips_bans_at_the_top() -> None:
	pctl = make_pctl([[1, 2, 3]])
	pctl.prefs.ban_skip_normal = True
	pctl.prefs.end_setting = "repeat"
	ban(pctl, 1, 3)
	pctl.track_queue = [2]
	pctl.playlist_playing_position = 1
	assert play_on(pctl, 2) == [2, 2]


def test_a_playlist_of_only_bans_still_plays() -> None:
	pctl = make_pctl([[1, 2, 3]])
	pctl.prefs.ban_skip_normal = True
	ban(pctl, 1, 2, 3)
	assert play_on(pctl, 2) == [2, 3]


def test_jump_plays_a_banned_track_regardless() -> None:
	pctl = make_pctl([[1, 2, 3]])
	pctl.prefs.ban_skip_normal = True
	ban(pctl, 3)
	pctl.jump(3, 2)
	assert pctl.track_queue[pctl.queue_step] == 3


def test_back_steps_over_bans() -> None:
	pctl = make_pctl([[1, 2, 3]])
	pctl.prefs.ban_skip_normal = True
	pctl.prefs.back_restarts = False
	pctl.prefs.album_mode = False
	pctl.gui.combo_mode = False
	pctl.tauon.notify_song = Mock()
	ban(pctl, 2)
	pctl.track_queue = [3]
	pctl.playlist_playing_position = 2
	pctl.back()
	assert pctl.track_queue[pctl.queue_step] == 1
	assert pctl.playlist_playing_position == 0


def test_shuffle_never_picks_a_banned_track() -> None:
	pctl = make_pctl([list(range(1, 21))], shuffle=True)
	ban(pctl, *range(1, 16))
	assert set(play_on(pctl, 40)) <= set(range(16, 21))


def test_shuffle_plays_bans_when_the_setting_is_off() -> None:
	pctl = make_pctl([list(range(1, 11))], shuffle=True)
	pctl.prefs.ban_skip_shuffle = False
	ban(pctl, *range(1, 6))
	assert set(play_on(pctl, 10)) == set(range(1, 11))


def test_shuffle_without_a_pool_never_picks_a_banned_track() -> None:
	pctl = make_pctl([list(range(1, 11))], shuffle=True)
	pctl.prefs.true_shuffle = False
	ban(pctl, *range(1, 10))
	assert set(play_on(pctl, 10)) == {10}


def test_shuffle_dry_run_predicts_an_unbanned_track() -> None:
	pctl = make_pctl([list(range(1, 11))], shuffle=True)
	ban(pctl, *range(1, 10))
	for _step in range(5):
		assert pctl.advance(dry=True) == 10


def test_shuffle_skips_banned_folders() -> None:
	pctl = make_pctl([[1, 2, 3], [4, 5, 6]], shuffle=True)
	pctl.prefs.banned_folders = {"folder-0"}
	assert set(play_on(pctl, 12)) == {4, 5, 6}


def test_repeat_folder_in_shuffle_stays_on_unbanned_tracks() -> None:
	pctl = make_pctl([[1, 2, 3], [4, 5, 6]], shuffle=True)
	pctl.album_repeat_mode = True
	pctl.repeat_mode = True
	ban(pctl, 2)
	assert set(play_on(pctl, 12)) == {1, 3}


def test_album_shuffle_never_opens_a_banned_folder() -> None:
	random.seed(1)
	pctl = make_pctl([[1, 2], [3, 4], [5, 6], [7, 8]], shuffle=True, albums=True)
	pctl.prefs.banned_folders = {"folder-1", "folder-2"}
	assert set(play_on(pctl, 20)) == {1, 2, 7, 8}


def test_album_shuffle_steps_over_banned_tracks() -> None:
	pctl = make_pctl([[1, 2, 3, 4], [5, 6]], shuffle=True, albums=True)
	ban(pctl, 2, 3, 5)
	assert pctl.advance(dry=True) == 4
	assert play_on(pctl, 2) == [4, 6]


def test_album_shuffle_ignores_folder_bans_when_the_setting_is_off() -> None:
	pctl = make_pctl([[1, 2], [3, 4]], shuffle=True, albums=True)
	pctl.prefs.ban_skip_shuffle = False
	pctl.prefs.banned_folders = {"folder-1"}
	assert play_on(pctl, 3) == [2, 3, 4]


def test_album_shuffle_with_one_playable_album_restarts_it() -> None:
	pctl = make_pctl([[1, 2], [3, 4]], shuffle=True, albums=True)
	pctl.prefs.banned_folders = {"folder-1"}
	ban(pctl, 1)
	pctl.track_queue = [2]
	pctl.playlist_playing_position = 1
	assert play_on(pctl, 2) == [2, 2]


@pytest.mark.parametrize("shuffle", [False, True])
def test_auto_queue_leaves_out_bans(shuffle: bool) -> None:
	box = make_auto_queue(shuffle=shuffle)
	pctl = box.pctl
	pctl.star_store = SimpleNamespace(db={}, object_key=lambda track: track.index)
	pctl.prefs.ban_skip_shuffle = True
	pctl.prefs.ban_skip_normal = True
	pctl.prefs.banned_folders = {"album-1"}
	pctl.star_store.db[3] = StarRecord(hated=True)
	box.toggle_auto_queue()
	assert len(queued_ids(box)) == 10
	assert not {3, 5, 6, 7, 8} & set(queued_ids(box))


def test_banning_a_track_takes_it_out_of_the_auto_queue() -> None:
	box = make_auto_queue()
	pctl = box.pctl
	pctl.star_store = SimpleNamespace(db={}, object_key=lambda track: track.index)
	pctl.prefs.ban_skip_shuffle = True
	pctl.prefs.ban_skip_normal = True
	pctl.prefs.banned_folders = set()
	box.toggle_auto_queue()
	assert 3 in queued_ids(box)
	pctl.star_store.db[3] = StarRecord(hated=True)
	box.drop_banned_auto_items()
	assert 3 not in queued_ids(box)
	assert len(queued_ids(box)) == 10


def test_banned_folder_follows_a_rename() -> None:
	pctl = make_pctl([[1]])
	pctl.prefs.banned_folders = {"/m/a", "/m/a/sub", "/m/ab"}
	pctl.move_banned_folders("/m/a", "/m/b")
	assert pctl.prefs.banned_folders == {"/m/b", "/m/b/sub", "/m/ab"}


def make_tauon() -> Tauon:
	box = make_auto_queue(0)
	pctl = make_pctl([[1, 2]])
	tauon = Tauon.__new__(Tauon)
	tauon.pctl = pctl
	tauon.prefs = pctl.prefs
	tauon.gui = Mock()
	tauon.queue_box = Mock()
	tauon.colours = SimpleNamespace(menu_text=None, menu_background=None)
	tauon.star_store = SimpleNamespace(
		db={},
		full_get=lambda index: tauon.star_store.db.get(index),
		insert=lambda index, record: tauon.star_store.db.__setitem__(index, record),
	)
	assert box is not None
	return tauon


def test_track_ban_menu_toggles_and_keeps_the_rest_of_the_record() -> None:
	tauon = make_tauon()
	ref = MenuTrackRef(1, 0, 100)
	tauon.star_store.db[1] = StarRecord(playtime=9, loved=True)
	assert tauon.ban_track_deco(ref).text == "Ban Track"
	tauon.toggle_track_ban(ref)
	assert tauon.get_ban_index(1)
	assert tauon.ban_track_deco(ref).text == "Un-Ban Track"
	assert tauon.star_store.db[1].loved
	assert tauon.star_store.db[1].playtime == 9
	tauon.toggle_track_ban(ref)
	assert not tauon.get_ban_index(1)


def test_folder_ban_menu_toggles() -> None:
	tauon = make_tauon()
	ref = MenuTrackRef(1, 0, 100)
	assert tauon.ban_folder_deco(ref).text == "Ban Folder"
	tauon.toggle_folder_ban(ref)
	assert tauon.prefs.banned_folders == {"folder-0"}
	assert tauon.ban_folder_deco(ref).text == "Un-Ban Folder"
	tauon.toggle_folder_ban(ref)
	assert tauon.prefs.banned_folders == set()


def test_menu_icons_are_only_orange_while_banned() -> None:
	tauon = make_tauon()
	ref = MenuTrackRef(1, 0, 100)
	tauon.track_menu = SimpleNamespace(reference=ref)
	tauon.folder_menu = SimpleNamespace(reference=ref)
	assert tauon.ban_track_menu_colour() is None
	assert tauon.ban_folder_menu_colour() is None
	tauon.toggle_track_ban(ref)
	tauon.toggle_folder_ban(ref)
	assert tauon.ban_track_menu_colour() is not None
	assert tauon.ban_folder_menu_colour() is not None
