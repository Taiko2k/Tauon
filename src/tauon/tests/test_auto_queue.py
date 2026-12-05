# Copyright © 2026, Tauon contributors

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_enums import PlayingState, QueueType, StopMode
from tauon.t_modules.t_extra import ColourRGBA, TauonQueueItem
from tauon.t_modules.t_main import QueueBox, queue_item_gen
from tauon.tests.test_queue_albums import attach_ui, make_queue


def make_auto_queue(size: int = 30, *, shuffle: bool = False) -> QueueBox:
	box, album = make_queue()
	pctl = box.pctl
	pctl.multi_playlist[0].playlist_ids = list(range(1, size + 1))
	pctl.master_library = {
		track_id: SimpleNamespace(index=track_id, parent_folder_path=f"album-{(track_id - 1) // 4}", length=60, skips=0)
		for track_id in range(1, size + 1)
	}
	pctl.force_queue = []
	pctl.track_queue = [1] if size else []
	pctl.queue_step = 0 if size else -1
	pctl.playlist_playing_position = 0 if size else -1
	pctl.playing_state = PlayingState.PLAYING
	pctl.random_mode = shuffle
	pctl.shuffle_pools = {}
	pctl.prefs.true_shuffle = True
	pctl.prefs.end_setting = "stop"
	assert not album.auto_queued
	return box


def queued_ids(box: QueueBox) -> list[int]:
	return [item.track_id for item in box.pctl.force_queue]


def switch_track(box: QueueBox, track_id: int, playlist: int = 0) -> None:
	pctl = box.pctl
	pctl.active_playlist_playing = playlist
	pctl.track_queue.append(track_id)
	pctl.queue_step = len(pctl.track_queue) - 1
	pctl.playlist_playing_position = pctl.playing_playlist().index(track_id)
	box.update_auto_queue()


def test_normal_auto_queue_fills_ten_and_refills_on_actual_playback() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	assert queued_ids(box) == list(range(2, 12))
	assert all(item.auto_queued and item.type == QueueType.TRACK for item in box.pctl.force_queue)
	for track_id in range(2, 6):
		remaining = box.pctl.force_queue[1:]
		box.pctl.advance(end=True)
		assert box.pctl.playing_object().index == track_id
		assert box.pctl.force_queue[:9] == remaining
		assert queued_ids(box) == list(range(track_id + 1, track_id + 11))
		box.update_auto_queue()
		assert box.pctl.force_queue[:9] == remaining


def test_lookahead_does_not_consume_or_regenerate_queue() -> None:
	box = make_auto_queue(shuffle=True)
	box.toggle_auto_queue()
	state = box.auto_queue_state()
	items = [asdict(item) for item in box.pctl.force_queue]
	pool = box.pctl.shuffle_pools[100][:]
	for _attempt in range(3):
		assert box.pctl.advance(dry=True) == items[0]["track_id"]
	assert [asdict(item) for item in box.pctl.force_queue] == items
	assert box.auto_queue_state() == state
	assert box.pctl.shuffle_pools[100] == pool


def test_removing_an_auto_item_adds_a_new_track_instead_of_readding_it() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	removed = box.pctl.force_queue[5]
	box.remove_item(removed.uuid_int)
	box.update_auto_queue()
	assert queued_ids(box) == [2, 3, 4, 5, 6, 8, 9, 10, 11, 12]


@pytest.mark.parametrize("true_shuffle", [False, True])
def test_shuffle_fills_unique_random_tracks_and_refills_without_replacing_remaining(true_shuffle: bool) -> None:
	box = make_auto_queue(shuffle=True)
	box.prefs.true_shuffle = true_shuffle
	box.toggle_auto_queue()
	assert len(box.pctl.force_queue) == 10
	assert len(set(queued_ids(box))) == 10
	assert 1 not in queued_ids(box)
	remaining = box.pctl.force_queue[1:]
	box.pctl.advance(end=True)
	assert box.pctl.force_queue[:9] == remaining
	assert len(set(queued_ids(box))) == 10
	assert box.pctl.playing_object().index not in queued_ids(box)


def test_true_shuffle_uses_unplayed_pool_before_starting_another_cycle() -> None:
	box = make_auto_queue(shuffle=True)
	box.pctl.shuffle_pools[100] = list(range(2, 16))
	box.toggle_auto_queue()
	assert set(queued_ids(box)) <= set(range(2, 16))
	assert len(box.pctl.shuffle_pools[100]) == 4
	remaining_pool = box.pctl.shuffle_pools[100][:]
	box.pctl.advance(end=True)
	assert box.pctl.force_queue[-1].track_id in remaining_pool


@pytest.mark.parametrize("shuffle", [False, True])
def test_switching_modes_rebuilds_only_automatic_items(shuffle: bool) -> None:
	box = make_auto_queue(shuffle=shuffle)
	manual = queue_item_gen(25, 24, 100)
	box.pctl.force_queue = [manual]
	box.toggle_auto_queue()
	old_auto_ids = {item.uuid_int for item in box.pctl.force_queue if item.auto_queued}
	box.pctl.random_mode = not shuffle
	box.update_auto_queue()
	assert box.pctl.force_queue[0] is manual
	assert not manual.auto_queued
	assert len(box.pctl.force_queue) == 10
	assert not old_auto_ids.intersection(item.uuid_int for item in box.pctl.force_queue)
	assert box.auto_queue_mode is not shuffle
	if shuffle:
		assert queued_ids(box) == [25, *range(2, 11)]


def test_manual_switch_in_normal_mode_repopulates_from_new_track_and_preserves_manual_items() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	manual = queue_item_gen(27, 26, 100)
	box.pctl.force_queue.insert(3, manual)
	switch_track(box, 15)
	assert queued_ids(box) == [27, *range(16, 25)]
	assert box.pctl.force_queue[0] is manual


def test_manual_switch_in_shuffle_mode_preserves_existing_queue() -> None:
	box = make_auto_queue(shuffle=True)
	box.toggle_auto_queue()
	before = list(box.pctl.force_queue)
	switch_track(box, 30)
	assert box.pctl.force_queue == before
	assert box.auto_queue_mode


def test_manual_switch_with_stale_playlist_position_uses_actual_playing_track() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	box.pctl.track_queue.append(15)
	box.pctl.queue_step = 1
	box.update_auto_queue()
	assert queued_ids(box) == list(range(16, 26))


def test_switching_to_another_playing_playlist_rebuilds_normal_auto_items() -> None:
	box = make_auto_queue()
	box.pctl.multi_playlist.append(SimpleNamespace(uuid_int=200, playlist_ids=list(range(15, 31))))
	box.toggle_auto_queue()
	switch_track(box, 15, playlist=1)
	assert queued_ids(box) == list(range(16, 26))
	assert all(item.playlist_id == 200 for item in box.pctl.force_queue)


def test_mode_change_preserves_manual_albums_and_manual_tracks_inside_groups() -> None:
	box = make_auto_queue()
	album = queue_item_gen(5, 4, 100, QueueType.ALBUM)
	manual_child = queue_item_gen(6, 5, 100)
	album.tracks = [manual_child, queue_item_gen(7, 6, 100, auto_queued=True)]
	collapsed = queue_item_gen(13, 12, 100, QueueType.ALBUM)
	box.pctl.force_queue = [album, collapsed]
	box.toggle_auto_queue()
	box.pctl.random_mode = True
	box.update_auto_queue()
	assert box.pctl.force_queue[:2] == [album, collapsed]
	assert album.tracks == [manual_child]
	assert collapsed.tracks is None
	assert sum(len(box.album_tracks(item)) for item in box.pctl.force_queue) == 10


def test_manual_queue_longer_than_limit_is_never_truncated() -> None:
	box = make_auto_queue()
	manual_items = [queue_item_gen(track_id, track_id - 1, 100) for track_id in range(2, 16)]
	box.pctl.force_queue = manual_items[:]
	box.toggle_auto_queue()
	box.pctl.random_mode = True
	box.update_auto_queue()
	assert box.pctl.force_queue == manual_items


def test_disabling_auto_queue_keeps_current_items_and_stops_refilling() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	before = box.pctl.force_queue[:]
	box.toggle_auto_queue()
	box.update_auto_queue()
	assert box.pctl.force_queue == before
	box.pctl.advance(end=True)
	assert box.pctl.force_queue == before[1:]


def test_reenabling_normal_auto_queue_after_a_manual_switch_rebuilds_generated_items() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	manual = queue_item_gen(27, 26, 100)
	box.pctl.force_queue.append(manual)
	box.toggle_auto_queue()
	switch_track(box, 15)
	box.toggle_auto_queue()
	assert queued_ids(box) == [27, *range(16, 25)]
	assert box.pctl.force_queue[0] is manual


def test_ui_update_waits_for_queue_consumption_before_checking_for_manual_switch() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	remaining = box.pctl.force_queue[1:]
	entered_playback = Event()
	release_playback = Event()
	started_update = Event()
	finished_update = Event()

	def play_target(*_args: object, **_kwargs: object) -> None:
		entered_playback.set()
		assert release_playback.wait(2)

	def update() -> None:
		started_update.set()
		box.update_auto_queue()
		finished_update.set()

	box.pctl.play_target = play_target
	with ThreadPoolExecutor(max_workers=2) as executor:
		playback = executor.submit(box.pctl.advance, end=True)
		try:
			assert entered_playback.wait(2)
			updating = executor.submit(update)
			assert started_update.wait(2)
			assert not finished_update.wait(0.05)
		finally:
			release_playback.set()
		playback.result(timeout=2)
		updating.result(timeout=2)
	assert finished_update.is_set()
	assert box.pctl.force_queue[:9] == remaining
	assert queued_ids(box) == list(range(3, 13))


@pytest.mark.parametrize("shuffle", [False, True])
@pytest.mark.parametrize("size", [0, 1, 4])
def test_short_or_empty_playlists_have_no_duplicates_or_infinite_refill(size: int, shuffle: bool) -> None:
	box = make_auto_queue(size, shuffle=shuffle)
	box.toggle_auto_queue()
	assert len(box.pctl.force_queue) == max(0, size - 1)
	assert len(set(queued_ids(box))) == len(queued_ids(box))
	before = box.pctl.force_queue[:]
	box.pctl.update_shuffle_pool = Mock(wraps=box.pctl.update_shuffle_pool)
	box.update_auto_queue()
	assert box.pctl.force_queue == before
	box.pctl.update_shuffle_pool.assert_not_called()


def test_normal_repeat_wraps_at_playlist_end() -> None:
	box = make_auto_queue(4)
	box.prefs.end_setting = "repeat"
	box.toggle_auto_queue()
	assert queued_ids(box) == [2, 3, 4, 1, 2, 3, 4, 1, 2, 3]
	box.pctl.advance(end=True)
	assert queued_ids(box) == [3, 4, 1, 2, 3, 4, 1, 2, 3, 4]


def test_non_repeating_queue_runs_out_at_playlist_end() -> None:
	box = make_auto_queue(4)
	box.toggle_auto_queue()
	for expected in (2, 3, 4):
		box.pctl.advance(end=True)
		assert box.pctl.playing_object().index == expected
	assert not box.pctl.force_queue
	box.update_auto_queue()
	assert not box.pctl.force_queue


def test_shuffle_refill_prevents_stop_at_empty_queue_on_short_playlist() -> None:
	box = make_auto_queue(2, shuffle=True)
	box.prefs.stop_end_queue = True
	box.toggle_auto_queue()
	for expected in (2, 1, 2):
		box.pctl.advance(end=True)
		assert box.pctl.playing_object().index == expected
		assert len(box.pctl.force_queue) == 1
		assert box.pctl.stop_mode == StopMode.OFF


def test_pause_queue_defers_rebuild_until_it_is_resumed() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	before = box.pctl.force_queue[:]
	box.pctl.pause_queue = True
	switch_track(box, 15)
	assert box.pctl.force_queue == before
	box.pctl.pause_queue = False
	box.update_auto_queue()
	assert queued_ids(box) == list(range(16, 26))


def test_radio_playback_does_not_fill_auto_queue() -> None:
	box = make_auto_queue()
	box.pctl.playing_state = PlayingState.URL_STREAM
	box.toggle_auto_queue()
	assert not box.pctl.force_queue


def test_restored_queue_keeps_generation_cursor_and_item_origin() -> None:
	box = make_auto_queue()
	box.toggle_auto_queue()
	box.remove_item(box.pctl.force_queue[-1].uuid_int)
	state = box.auto_queue_state()
	items = [asdict(item) for item in box.pctl.force_queue]
	restored = make_auto_queue()
	restored.restore_auto_queue(state)
	restored.pctl.force_queue = [TauonQueueItem(**item) for item in items]
	restored.update_auto_queue()
	assert queued_ids(restored) == [*range(2, 11), 12]
	assert all(item.auto_queued for item in restored.pctl.force_queue)


def test_legacy_saved_items_are_treated_as_manual() -> None:
	payload = asdict(queue_item_gen(5, 4, 100))
	del payload["auto_queued"]
	assert not TauonQueueItem(**payload).auto_queued


def test_queue_menu_exposes_auto_queue_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
	box = make_auto_queue()
	attach_ui(box, monkeypatch)
	tauon = box.tauon
	for name in ("prefs", "ddt", "gui", "inp", "coll", "colours", "window_size", "smooth_scroll", "fields"):
		setattr(tauon, name, getattr(box, name))
	tauon.queue_menu = Mock()
	tauon.queue_pause_deco = Mock()
	tauon.queue_deco = Mock()
	tauon.clear_queue = Mock()
	box.prefs.view_prefs = {}
	box.colours.menu_text = ColourRGBA(200, 200, 200, 255)
	queue = QueueBox(tauon, box.pctl)
	options = [call.args[0] for call in tauon.queue_menu.add.call_args_list]
	assert [item.title for item in options if item.show_test is None or item.show_test(None)] == ["Auto Queue", "Override Repeat"]
	box.pctl.pause_queue = True
	assert [item.title for item in options if item.show_test is None or item.show_test(None)] == ["Pause Queue", "Auto Queue", "Override Repeat"]
	box.pctl.pause_queue = False
	option = next(call.args[0] for call in tauon.queue_menu.add.call_args_list if call.args[0].title == "Auto Queue")
	assert not option.check_test()
	option.func()
	assert option.check_test()
	assert len(box.pctl.force_queue) == 10
	assert queue.auto_queue_mode is False
	assert [item.title for item in options if item.show_test is None or item.show_test(None)] == ["Pause Queue", "Auto Queue", "Override Repeat", "Clear Queue", "Queue to New Playlist"]


@pytest.mark.parametrize("position", [[100, 20], [100, 500]])
def test_empty_queue_right_click_opens_background_menu(monkeypatch: pytest.MonkeyPatch, position: list[int]) -> None:
	box = make_auto_queue()
	attach_ui(box, monkeypatch)
	box.right_click_id = 123
	box.inp.mouse_position = position
	box.inp.right_click = True
	box.draw(0, 0, 300, 600)
	box.queue_menu.activate.assert_called_once_with(position=position)
	assert box.right_click_id is None
	assert not box.inp.right_click
