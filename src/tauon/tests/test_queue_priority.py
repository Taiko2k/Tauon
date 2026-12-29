# Copyright © 2026, Tauon contributors

from unittest.mock import Mock

import pytest

from tauon.t_modules.t_enums import QueueType, StopMode
from tauon.t_modules.t_main import MenuTrackRef, PlayerCtl, SearchOverlay, Tauon, queue_item_gen
from tauon.tests.test_auto_queue import make_auto_queue, queued_ids


@pytest.mark.parametrize(
	("origins", "position"),
	[
		([], 0),
		([False, False], 2),
		([True, True], 0),
		([False, False, True, True], 2),
		([True, False, True, False, True], 4),
	],
)
def test_manual_item_follows_last_manual_item(origins: list[bool], position: int) -> None:
	pctl = PlayerCtl.__new__(PlayerCtl)
	before = [queue_item_gen(index, index, 100, auto_queued=auto) for index, auto in enumerate(origins)]
	pctl.force_queue = before[:]
	manual = queue_item_gen(25, 24, 100)
	pctl.add_to_queue(manual)
	assert pctl.force_queue == [*before[:position], manual, *before[position:]]
	assert not manual.auto_queued


def make_tauon() -> Tauon:
	box = make_auto_queue()
	box.toggle_auto_queue()
	tauon = Tauon.__new__(Tauon)
	tauon.pctl = box.pctl
	tauon.prefs = box.prefs
	tauon.gui = box.gui
	tauon.queue_box = box
	tauon.queue_add_timer = Mock()
	tauon.gui.frame_callback_list = []
	tauon.gui.album_tab_mode = False
	tauon.pctl.default_playlist = tauon.pctl.multi_playlist[0].playlist_ids
	tauon.pctl.selected_in_playlist = 24
	return tauon


@pytest.mark.parametrize("action", ["track", "selected", "album", "search"])
def test_queue_add_actions_prioritize_manual_items_and_show_correct_toast(action: str) -> None:
	tauon = make_tauon()
	pctl = tauon.pctl
	automatic = pctl.force_queue[:]
	if action == "track":
		tauon.add_to_queue(MenuTrackRef(25, 24, 100))
	elif action == "selected":
		tauon.add_selected_to_queue()
	elif action == "album":
		tauon.add_album_to_queue(25, 24, 100)
	else:
		search = SearchOverlay.__new__(SearchOverlay)
		search.pctl = pctl
		search.tauon = tauon
		search.prefs = tauon.prefs
		search.queue_track_result(25, 100)
	assert queued_ids(tauon.queue_box) == [25, *range(2, 12)]
	assert pctl.force_queue[1:] == automatic
	assert tauon.gui.toast_queue_object is pctl.force_queue[0]
	assert pctl.force_queue[0].type == (QueueType.ALBUM if action == "album" else QueueType.TRACK)


@pytest.mark.parametrize("matched", [21, 25, 30])
def test_album_search_result_queues_from_first_track(matched: int) -> None:
	tauon = make_tauon()
	pctl = tauon.pctl
	pctl.force_queue.clear()
	playlist = pctl.multi_playlist[0].playlist_ids
	for track_id in playlist:
		pctl.master_library[track_id].parent_folder_path = "/music/other"
	for track_id in range(21, 31):
		# A disc set counts as one album
		pctl.master_library[track_id].parent_folder_path = f"/music/album/CD{1 if track_id < 26 else 2}"
	search = SearchOverlay.__new__(SearchOverlay)
	search.pctl = pctl
	search.tauon = tauon
	search.prefs = tauon.prefs
	search.queue_album_result(matched, 100)
	item = pctl.force_queue[0]
	assert item.type == QueueType.ALBUM
	assert (item.track_id, item.position) == (21, playlist.index(21))


def test_multiple_manual_additions_preserve_selection_order_and_play_before_auto_items() -> None:
	tauon = make_tauon()
	pctl = tauon.pctl
	automatic = pctl.force_queue[:]
	tauon.gui.shift_selection = [24, 26, 25]
	tauon.add_selected_to_queue_multi()
	assert queued_ids(tauon.queue_box) == [25, 27, 26, *range(2, 12)]
	for expected in (25, 27, 26):
		pctl.advance(end=True)
		assert pctl.playing_object().index == expected
		assert pctl.force_queue[-10:] == automatic
	pctl.advance(end=True)
	assert pctl.playing_object().index == 2
	assert queued_ids(tauon.queue_box) == list(range(3, 13))


def test_priority_still_applies_to_auto_items_after_auto_queue_is_disabled() -> None:
	tauon = make_tauon()
	tauon.queue_box.toggle_auto_queue()
	tauon.add_to_queue(MenuTrackRef(25, 24, 100))
	assert queued_ids(tauon.queue_box) == [25, *range(2, 12)]


def test_manual_tracks_inside_an_auto_album_keep_the_group_ahead_of_new_additions() -> None:
	tauon = make_tauon()
	pctl = tauon.pctl
	album = queue_item_gen(5, 4, 100, QueueType.ALBUM, auto_queued=True)
	manual_child = queue_item_gen(6, 5, 100)
	album.tracks = [manual_child, queue_item_gen(7, 6, 100, auto_queued=True)]
	pctl.force_queue.insert(0, album)
	tauon.add_to_queue(MenuTrackRef(25, 24, 100))
	assert queued_ids(tauon.queue_box) == [5, 25, *range(2, 12)]
	assert album.tracks[0] is manual_child


def test_add_next_still_precedes_existing_manual_items() -> None:
	tauon = make_tauon()
	tauon.add_to_queue(MenuTrackRef(25, 24, 100))
	tauon.add_to_queue_next(MenuTrackRef(27, 26, 100))
	assert queued_ids(tauon.queue_box) == [27, 25, *range(2, 12)]


def test_manual_addition_clears_stop_at_end_of_queue() -> None:
	tauon = make_tauon()
	tauon.prefs.stop_end_queue = True
	tauon.pctl.stop_mode = StopMode.TRACK
	tauon.add_to_queue(MenuTrackRef(25, 24, 100))
	assert tauon.pctl.stop_mode == StopMode.OFF
