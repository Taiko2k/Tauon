# Copyright © 2026, Tauon contributors

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_enums import PlayingState, QueueType, StopMode
from tauon.t_modules.t_extra import ColourRGBA, TauonQueueItem
from tauon.t_modules.t_main import PlayerCtl, QueueBox, queue_item_gen


def make_queue() -> tuple[QueueBox, TauonQueueItem]:
	pctl = PlayerCtl.__new__(PlayerCtl)
	pctl.multi_playlist = [SimpleNamespace(uuid_int=100, playlist_ids=[1, 2, 3, 4, 5])]
	pctl.master_library = {
		track_id: SimpleNamespace(index=track_id, parent_folder_path="album" if track_id < 5 else "other", length=60, skips=0)
		for track_id in range(1, 6)
	}
	pctl.active_playlist_playing = 0
	pctl.active_playlist_viewing = 0
	pctl.playlist_playing_position = 0
	pctl.track_queue = []
	pctl.queue_step = -1
	pctl.playing_state = PlayingState.STOPPED
	pctl.playing_time = 0
	pctl.pause_queue = False
	pctl.stop_mode = StopMode.OFF
	pctl.prefs = SimpleNamespace(stop_end_queue=False, resume_on_jump=True, auto_goto_playing=False, auto_queue=False, ban_skip_shuffle=False, ban_skip_normal=False, banned_folders=set())
	pctl.gui = SimpleNamespace(request_tracklist_redraw=Mock())
	pctl.tauon = SimpleNamespace(quick_d_timer=SimpleNamespace(set=Mock()), notify_song=Mock())
	pctl.show_current = Mock()
	pctl.render_playlist = Mock()
	pctl.refresh_now_playing = Mock()
	pctl.lfm_scrobbler = SimpleNamespace(start_queue=Mock())
	pctl.play_target = Mock()
	pctl.radiobox = SimpleNamespace(is_source=lambda: False)
	album = queue_item_gen(1, 0, 100, QueueType.ALBUM)
	pctl.force_queue = [album]
	box = QueueBox.__new__(QueueBox)
	box.pctl = pctl
	box.prefs = pctl.prefs
	box.gui = pctl.gui
	box.gui.request_frame = Mock()
	box.dragging = None
	box.drag_start_rect = None
	box.drag_start_position = None
	box.drag_moved = False
	box.scroll_position = 0
	box.restore_auto_queue({})
	pctl.queue_box = box
	return box, album


def track_ids(album: TauonQueueItem) -> list[int]:
	return [track.track_id for track in album.tracks or []]


def test_expand_stops_at_album_boundary_and_retains_parent_identity() -> None:
	box, album = make_queue()
	album.auto_stop = True
	box.toggle_album(album.uuid_int)
	assert track_ids(album) == [1, 2, 3, 4]
	assert all(track.type == QueueType.TRACK for track in album.tracks)
	assert box.queue_rows() == [album, *album.tracks]
	assert album.auto_stop


def test_expanding_active_album_queues_only_remaining_tracks() -> None:
	box, album = make_queue()
	album.album_stage = 1
	box.pctl.track_queue = [2]
	box.pctl.queue_step = 0
	box.pctl.playlist_playing_position = 1
	box.toggle_album(album.uuid_int)
	assert track_ids(album) == [3, 4]
	assert box.pctl.track_queue == [2]


def test_reorder_and_remove_tracks_without_changing_source_playlist() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	box.move_item(album.tracks[3].uuid_int, album.tracks[0].uuid_int)
	box.remove_item(album.tracks[2].uuid_int)
	assert track_ids(album) == [4, 1, 3]
	assert box.pctl.playing_playlist() == [1, 2, 3, 4, 5]
	assert box.pctl.advance(dry=True) == 4
	box.pctl.advance()
	assert box.pctl.track_queue == [4]
	assert box.pctl.playlist_playing_position == 3
	assert track_ids(album) == [1, 3]


def test_collapse_restores_standard_album_playback() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	box.remove_item(album.tracks[1].uuid_int)
	box.toggle_album(album.uuid_int)
	assert album.tracks is None
	assert album.type == QueueType.ALBUM
	assert box.queue_rows() == [album]
	box.pctl.advance()
	assert box.pctl.track_queue == [1]
	assert box.pctl.force_queue == [album]
	assert album.album_stage == 1
	box.pctl.advance()
	assert box.pctl.track_queue == [1, 2]


def test_collapse_after_expanded_playback_continues_current_album() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	box.pctl.advance()
	box.toggle_album(album.uuid_int)
	assert album.album_stage == 1
	box.pctl.advance()
	assert box.pctl.track_queue == [1, 2]


def test_dry_advance_does_not_consume_or_change_expanded_album() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	before = asdict(album)
	assert box.pctl.advance(dry=True) == 1
	assert asdict(album) == before
	assert box.pctl.track_queue == []


def test_expanded_album_auto_stop_applies_to_last_remaining_track() -> None:
	box, album = make_queue()
	album.auto_stop = True
	box.toggle_album(album.uuid_int)
	for track_id in range(1, 5):
		box.pctl.advance()
		assert box.pctl.track_queue[-1] == track_id
		assert box.pctl.stop_mode == (StopMode.TRACK if track_id == 4 else StopMode.OFF)
	assert not box.pctl.force_queue


def test_removing_last_child_removes_album() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	for child in list(album.tracks):
		box.remove_item(child.uuid_int)
	assert not box.pctl.force_queue


def test_parent_drag_moves_entire_group() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	following = queue_item_gen(5, 4, 100)
	box.pctl.force_queue.append(following)
	box.move_item(album.uuid_int, None)
	assert box.pctl.force_queue == [following, album]
	assert track_ids(album) == [1, 2, 3, 4]
	box.move_item(album.uuid_int, album.tracks[2].uuid_int)
	assert box.pctl.force_queue == [following, album]


def test_child_drag_out_creates_standalone_track_with_same_identity() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	following = queue_item_gen(5, 4, 100)
	box.pctl.force_queue.append(following)
	child = album.tracks[0]
	child.auto_stop = True
	box.move_item(child.uuid_int, following.uuid_int)
	assert track_ids(album) == [2, 3, 4]
	assert box.pctl.force_queue == [album, child, following]
	assert child.type == QueueType.TRACK
	assert child.auto_stop
	assert box.find_item(child.uuid_int) == (child, None)


def test_standalone_track_can_join_unrelated_album_and_play_in_edited_order() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	track = queue_item_gen(5, 4, 100)
	box.pctl.force_queue.append(track)
	box.move_item(track.uuid_int, album.tracks[0].uuid_int)
	assert track_ids(album) == [5, 1, 2, 3, 4]
	assert box.pctl.force_queue == [album]
	assert box.pctl.advance(dry=True) == 5
	box.pctl.advance()
	box.pctl.advance()
	assert box.pctl.track_queue == [5, 1]


def test_track_can_move_between_album_groups() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	other = queue_item_gen(5, 4, 100, QueueType.ALBUM)
	other.tracks = [queue_item_gen(5, 4, 100)]
	box.pctl.force_queue.append(other)
	child = album.tracks[1]
	box.move_item(child.uuid_int, None, album_id=other.uuid_int)
	assert track_ids(album) == [1, 3, 4]
	assert track_ids(other) == [5, 2]
	assert box.find_item(child.uuid_int) == (child, other)


def test_last_child_drag_out_removes_empty_group() -> None:
	box, album = make_queue()
	album.tracks = [queue_item_gen(1, 0, 100)]
	child = album.tracks[0]
	box.move_item(child.uuid_int, None)
	assert box.pctl.force_queue == [child]


def test_inside_and_outside_group_drop_targets_are_distinct() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	child = album.tracks[-1]
	assert box.drop_destination(child.uuid_int, after=True, inside=True) == (None, album.uuid_int)
	assert box.drop_destination(child.uuid_int, after=True, inside=False) == (None, None)
	assert box.drop_destination(album.uuid_int, after=True, inside=True) == (album.tracks[0].uuid_int, album.uuid_int)


def test_saved_queue_round_trip_retains_edits_and_child_auto_stop() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	box.move_item(album.tracks[-1].uuid_int, album.tracks[0].uuid_int)
	album.tracks[0].auto_stop = True
	box.remove_item(album.tracks[1].uuid_int)
	loaded = TauonQueueItem(**asdict(album))
	assert loaded == album
	assert track_ids(loaded) == [4, 2, 3]
	assert loaded.tracks[0].auto_stop
	legacy = asdict(queue_item_gen(1, 0, 100))
	del legacy["tracks"]
	assert TauonQueueItem(**legacy).tracks is None


def test_changed_source_positions_and_different_playlist_lookahead() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	box.pctl.multi_playlist.append(SimpleNamespace(uuid_int=200, playlist_ids=[5]))
	box.pctl.active_playlist_playing = 1
	box.pctl.multi_playlist[0].playlist_ids = [5, 2, 1, 3, 4]
	assert box.pctl.advance(dry=True) == 1
	assert box.pctl.active_playlist_playing == 1
	box.pctl.advance()
	assert box.pctl.active_playlist_playing == 0
	assert box.pctl.playlist_playing_position == 2


def test_missing_child_is_skipped_without_discarding_remaining_album() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	box.pctl.multi_playlist[0].playlist_ids.remove(1)
	box.pctl.advance(end=True, play=False)
	assert box.pctl.track_queue == [2]
	assert track_ids(album) == [3, 4]
	box.pctl.play_target.assert_called_once_with(jump=False, play=False)


def test_child_auto_stop_does_not_discard_remaining_tracks() -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	box.right_click_id = album.tracks[0].uuid_int
	box.toggle_auto_stop()
	box.pctl.advance()
	assert box.pctl.stop_mode == StopMode.TRACK
	assert track_ids(album) == [2, 3, 4]


def test_empty_expanded_album_advances_to_next_queue_item() -> None:
	box, album = make_queue()
	album.tracks = []
	box.pctl.force_queue.append(queue_item_gen(5, 4, 100))
	assert box.pctl.advance(dry=True) is None
	box.pctl.advance(end=True, play=False)
	assert box.pctl.track_queue == [5]
	assert not box.pctl.force_queue
	box.pctl.play_target.assert_called_once_with(jump=False, play=False)


def attach_ui(box: QueueBox, monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr("builtins._", lambda text: text, raising=False)
	box.gui.scale = 1
	box.gui.panelY = 0
	box.gui.panelBY = 0
	box.gui.shift_selection = []
	box.recalc()
	box.inp = SimpleNamespace(
		mouse_position=[0, 0], mouse_click=False, mouse_down=False, mouse_up=False,
		middle_click=False, right_click=False, quick_drag=False,
		mouse_wheel=0, touch_scroll_y=0, touch_position=(0, 0), touch_released=False,
		to_screen=lambda x, y: (x, y),
	)
	box.coll = lambda rect: rect[0] <= box.inp.mouse_position[0] < rect[0] + rect[2] and rect[1] <= box.inp.mouse_position[1] < rect[1] + rect[3]
	box.ddt = Mock()
	box.fields = Mock()
	box.colours = SimpleNamespace(
		queue_background=ColourRGBA(30, 30, 30, 255), queue_card_background=ColourRGBA(40, 40, 40, 255),
		index_text=ColourRGBA(200, 200, 200, 255), queue_drag_indicator_colour=ColourRGBA(80, 180, 220, 255),
	)
	box.smooth_scroll = SimpleNamespace(
		scroll=lambda _name, coeff=1: box.inp.mouse_wheel * coeff, enabled=lambda: False, active=lambda _name: False,
	)
	box.window_size = [300, 600]
	box.queue_menu = SimpleNamespace(active=False, activate=Mock())
	box.right_click_id = None
	box.d_click_ref = None
	box.tauon = SimpleNamespace(
		renderer=None,
		gall_ren=SimpleNamespace(render=Mock()), tool_tip=SimpleNamespace(test=Mock()),
		d_click_timer=SimpleNamespace(get=lambda: 2, set=Mock()),
		track_number_process=lambda number: str(number),
	)
	for track in box.pctl.master_library.values():
		track.album = "Album"
		track.album_artist = "Artist"
		track.title = f"Track {track.index}"
		track.artist = "Artist"
		track.filename = f"{track.index}.flac"
		track.track_number = str(track.index)


def test_clicking_chevron_expands_without_starting_a_drag(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [260, 46]
	box.inp.mouse_click = True
	box.draw(0, 0, 300, 600)
	assert track_ids(album) == [1, 2, 3, 4]
	assert box.dragging is None
	assert not box.inp.mouse_click
	assert box.inp.global_clicked


def test_child_remove_button_and_right_click_target_child(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [260, 84]
	box.inp.mouse_click = True
	box.draw(0, 0, 300, 600)
	assert track_ids(album) == [2, 3, 4]
	assert box.dragging is None
	box.inp.mouse_position = [100, 84]
	box.inp.right_click = True
	box.draw(0, 0, 300, 600)
	assert box.right_click_id == album.tracks[0].uuid_int
	box.right_remove_item()
	assert track_ids(album) == [3, 4]


def test_expanded_single_album_can_scroll(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.scroll_position = 20
	box.draw(0, 0, 300, 180)
	assert box.scroll_position == 20


def test_scroll_is_pixel_based_and_stops_with_last_row_at_footer(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [100, 100]
	box.inp.mouse_wheel = -1
	box.draw(0, 0, 300, 180)
	assert box.scroll_position == box.track_h + box.gap
	box.scroll_position = 1000
	box.inp.mouse_wheel = 0
	box.draw(0, 0, 300, 180)
	top, bottom = box.list_bounds(0, 180)
	rows, end_y, extends = box.visible_rows(0, 180)
	content_h = box.tab_h + 4 * box.track_h + 5 * box.gap
	assert box.scroll_position == content_h - (bottom - top)
	assert end_y == bottom
	assert not extends
	assert rows[-1][0] == album.tracks[-1]


def test_partially_visible_rows_fill_the_viewport(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.scroll_position = 10
	top, bottom = box.list_bounds(0, 180)
	rows, end_y, extends = box.visible_rows(0, 180)
	assert rows[0][2] == top - 10
	assert rows[-1][2] < bottom < rows[-1][2] + rows[-1][3]
	assert end_y == bottom
	assert extends


def test_short_queue_cannot_scroll(monkeypatch: pytest.MonkeyPatch) -> None:
	box, _album = make_queue()
	attach_ui(box, monkeypatch)
	box.scroll_position = 50
	box.draw(0, 0, 300, 600)
	assert box.scroll_position == 0


def test_rows_ignore_clicks_in_footer(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	_top, bottom = box.list_bounds(0, 180)
	box.inp.mouse_position = [100, bottom + 5]
	box.inp.mouse_click = True
	box.draw(0, 0, 300, 180)
	assert box.dragging is None


def test_drag_release_reorders_nested_tracks(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.draw(0, 0, 300, 600)
	box.dragging = album.tracks[3].uuid_int
	box.drag_moved = True
	box.inp.mouse_position = [100, 76]
	box.inp.mouse_up = True
	box.draw(0, 0, 300, 600)
	assert track_ids(album) == [4, 1, 2, 3]
	assert box.dragging is None


@pytest.mark.parametrize(("source", "click_y"), [("album", 40), ("child", 76), ("track", 204)])
def test_drag_preview_follows_cursor_in_both_axes_outside_panel(monkeypatch: pytest.MonkeyPatch, source: str, click_y: int) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	track = queue_item_gen(5, 4, 100)
	box.pctl.force_queue.append(track)
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [100, click_y]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	expected = album if source == "album" else album.tracks[0] if source == "child" else track
	assert box.dragging == expected.uuid_int
	assert box.gui.update_on_drag
	box.gui.request_frame.assert_called_once()
	box.draw_card = Mock()
	box.draw_child_card = Mock()
	box.draw_dragged_item()
	box.draw_card.assert_not_called()
	box.draw_child_card.assert_not_called()
	box.inp.mouse_position = [400, 350]
	box.draw_dragged_item()
	if source == "child":
		box.draw_child_card.assert_called_once()
		assert box.draw_child_card.call_args.args[:2] == (300, 342)
	else:
		box.draw_card.assert_called_once()
		assert box.draw_card.call_args.args[0] == 300
		assert box.draw_card.call_args.args[4] == 350 - (click_y - (30 if source == "album" else 196))
	box.inp.mouse_position = [-100, 450]
	box.draw_dragged_item()
	preview = box.draw_child_card if source == "child" else box.draw_card
	assert preview.call_args.args[0] == -200
	assert box.dragging == expected.uuid_int


@pytest.mark.parametrize(("source", "click_y"), [("album", 40), ("child", 76), ("track", 204)])
@pytest.mark.parametrize("scale", [1, 2])
def test_preview_detaches_at_five_logical_pixels_and_stays_detached_until_release(
	monkeypatch: pytest.MonkeyPatch, source: str, click_y: int, scale: int,
) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	track = queue_item_gen(5, 4, 100)
	box.pctl.force_queue.append(track)
	attach_ui(box, monkeypatch)
	box.gui.scale = scale
	box.recalc()
	start = [100, click_y * scale]
	box.inp.mouse_position = start.copy()
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	item = album if source == "album" else album.tracks[0] if source == "child" else track
	box.draw_card = Mock()
	box.draw_child_card = Mock()
	preview = box.draw_child_card if source == "child" else box.draw_card
	item_arg = 4 if source == "child" else 6
	box.inp.mouse_position = [start[0] + 4 * scale, start[1]]
	box.draw_dragged_item()
	assert not box.drag_moved
	preview.assert_not_called()
	for dx, dy in ((3, 4), (0, 0), (1, 0)):
		box.inp.mouse_position = [start[0] + dx * scale, start[1] + dy * scale]
		preview.reset_mock()
		box.draw(0, 0, 300, 600)
		assert box.drag_moved
		assert not any(call.args[item_arg] == item for call in preview.call_args_list)
		preview.reset_mock()
		box.draw_dragged_item()
		preview.assert_called_once()
		assert preview.call_args.args[item_arg] == item
		assert preview.call_args.kwargs["draw_back"]
	box.inp.mouse_down = False
	box.inp.mouse_up = True
	preview.reset_mock()
	box.draw(0, 0, 300, 600)
	assert box.dragging is None
	assert any(call.args[item_arg] == item for call in preview.call_args_list)
	preview.reset_mock()
	box.draw_dragged_item()
	preview.assert_not_called()
	assert box.pctl.force_queue == [album, track]
	assert track_ids(album) == [1, 2, 3, 4]


def test_playlist_tracks_drop_into_expanded_album_as_individual_tracks(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.pctl.default_playlist = box.pctl.playing_playlist()
	box.gui.shift_selection = [4]
	box.inp.quick_drag = True
	box.inp.mouse_up = True
	box.inp.mouse_position = [100, 56]
	box.draw(0, 0, 300, 600)
	assert track_ids(album) == [5, 1, 2, 3, 4]
	assert all(track.type == QueueType.TRACK for track in album.tracks)
	assert not box.inp.quick_drag


def test_ui_outdent_promotes_child_to_standalone_track(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	child = album.tracks[0]
	box.dragging = child.uuid_int
	box.drag_moved = True
	box.inp.mouse_up = True
	box.inp.mouse_position = [20, 92]
	box.draw(0, 0, 300, 600)
	assert box.pctl.force_queue == [album, child]
	assert track_ids(album) == [2, 3, 4]


def test_rapid_second_click_does_not_cancel_drag_preview(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.d_click_ref = album.tracks[0].uuid_int
	box.tauon.d_click_timer.get = lambda: 0.2
	box.pctl.switch_playlist = Mock()
	box.inp.mouse_position = [100, 76]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	assert box.dragging == album.tracks[0].uuid_int
	box.draw_child_card = Mock()
	box.inp.mouse_position = [100, 120]
	box.draw_dragged_item()
	box.draw_child_card.assert_called_once()


def test_preview_ends_cleanly_if_playback_consumes_dragged_track(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [100, 76]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	box.remove_item(box.dragging)
	box.draw_child_card = Mock()
	box.draw_dragged_item()
	assert box.dragging is None
	box.draw_child_card.assert_not_called()


@pytest.mark.parametrize(("click_y", "target_y"), [(40, 212), (76, 120), (204, 40)])
def test_insertion_marker_never_shows_at_original_location(monkeypatch: pytest.MonkeyPatch, click_y: int, target_y: int) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	box.pctl.force_queue.append(queue_item_gen(5, 4, 100))
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [100, click_y]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	marker_colour = box.colours.queue_drag_indicator_colour
	assert not any(call.args[1] == marker_colour for call in box.ddt.rect.call_args_list)
	assert not box.drag_moved

	box.ddt.reset_mock()
	box.inp.mouse_position = [120, click_y + 2]
	box.draw(0, 0, 300, 600)
	assert not any(call.args[1] == marker_colour for call in box.ddt.rect.call_args_list)
	assert box.drag_moved

	box.ddt.reset_mock()
	box.inp.mouse_position = [100, target_y]
	box.draw(0, 0, 300, 600)
	assert box.drag_moved
	assert any(call.args[1] == marker_colour for call in box.ddt.rect.call_args_list)

	box.ddt.reset_mock()
	box.inp.mouse_position = [100, click_y]
	box.draw(0, 0, 300, 600)
	assert box.drag_moved
	assert not any(call.args[1] == marker_colour for call in box.ddt.rect.call_args_list)

	box.ddt.reset_mock()
	box.inp.mouse_position = [100, target_y]
	box.draw(0, 0, 300, 600)
	assert any(call.args[1] == marker_colour for call in box.ddt.rect.call_args_list)


def test_release_inside_original_row_keeps_queue_order(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [100, 76]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	box.inp.mouse_position = [100, 92]
	box.inp.mouse_down = False
	box.inp.mouse_up = True
	box.draw(0, 0, 300, 600)
	assert track_ids(album) == [1, 2, 3, 4]
	assert box.dragging is None
	assert not any(call.args[1] == box.colours.queue_drag_indicator_colour for call in box.ddt.rect.call_args_list)


def test_drag_marker_resets_on_next_click(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [100, 76]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	box.inp.mouse_position = [100, 120]
	box.draw(0, 0, 300, 600)
	assert box.drag_moved
	box.inp.mouse_down = False
	box.draw_dragged_item()
	box.ddt.reset_mock()
	box.inp.mouse_position = [100, 76]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	assert not box.drag_moved
	assert not any(call.args[1] == box.colours.queue_drag_indicator_colour for call in box.ddt.rect.call_args_list)


def test_drag_motion_uses_screen_coordinates_for_custom_queue_panel(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.inp.to_screen = lambda x, y: (x + 500, y + 300)
	box.inp.mouse_position = [100, 76]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	assert not box.drag_moved
	box.inp.to_screen = lambda x, y: (x, y)
	box.inp.mouse_position = [600, 376]
	box.draw_child_card = Mock()
	box.draw_dragged_item()
	assert not box.drag_moved
	box.inp.mouse_position = [600, 450]
	box.draw_dragged_item()
	assert box.drag_moved
	assert box.draw_child_card.call_args.args[:2] == (500, 442)
	box.inp.mouse_position = [900, 500]
	box.draw_dragged_item()
	assert box.draw_child_card.call_args.args[:2] == (800, 492)


@pytest.mark.parametrize("source", ["album", "first_child", "last_child", "track"])
def test_no_marker_at_either_side_of_unchanged_drop(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	track = queue_item_gen(5, 4, 100)
	box.pctl.force_queue.append(track)
	attach_ui(box, monkeypatch)
	item = {"album": album, "first_child": album.tracks[0], "last_child": album.tracks[-1], "track": track}[source]
	rows = box.visible_rows(0, 600)[0]
	row_y = next(row[2] for row in rows if row[0] == item)
	box.inp.mouse_position = [100, row_y + 8]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	assert box.dragging == item.uuid_int
	box.inp.mouse_position = [100, 300]
	box.draw(0, 0, 300, 600)
	assert box.drag_moved
	for mouse_y in (row_y + 1, row_y + box.row_height(item) - 1):
		box.ddt.reset_mock()
		box.inp.mouse_position = [100, mouse_y]
		box.draw(0, 0, 300, 600)
		assert not any(call.args[1] == box.colours.queue_drag_indicator_colour for call in box.ddt.rect.call_args_list)
	box.gui.request_tracklist_redraw.reset_mock()
	box.inp.mouse_down = False
	box.inp.mouse_up = True
	box.draw(0, 0, 300, 600)
	assert box.pctl.force_queue == [album, track]
	assert track_ids(album) == [1, 2, 3, 4]
	box.gui.request_tracklist_redraw.assert_not_called()


def test_child_conversion_still_shows_marker_at_same_vertical_position(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.dragging = album.tracks[0].uuid_int
	box.drag_moved = True
	box.inp.mouse_down = True
	box.inp.mouse_position = [20, 76]
	box.draw(0, 0, 300, 600)
	assert any(call.args[1] == box.colours.queue_drag_indicator_colour for call in box.ddt.rect.call_args_list)


@pytest.mark.parametrize("source", ["track", "child", "album", "expanded_album"])
@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("release_immediately", [False, True])
def test_leaving_row_snaps_to_a_change_without_crossing_next_midpoint(
	monkeypatch: pytest.MonkeyPatch, source: str, direction: int, release_immediately: bool,
) -> None:
	box, album = make_queue()
	if source == "child":
		box.toggle_album(album.uuid_int)
		item = album.tracks[1]
		items = album.tracks
	else:
		queue_type = QueueType.TRACK if source == "track" else QueueType.ALBUM
		items = [queue_item_gen(track_id, position, 100, queue_type) for position, track_id in enumerate((1, 2, 5))]
		box.pctl.force_queue = items
		item = items[1]
		if source == "expanded_album":
			item.tracks = [queue_item_gen(2, 1, 100), queue_item_gen(3, 2, 100)]
	before = list(items)
	attach_ui(box, monkeypatch)
	row_y = next(row[2] for row in box.visible_rows(0, 600)[0] if row[0] == item)
	box.inp.mouse_position = [100, row_y + 8]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	box.inp.mouse_position = [100, row_y - 1 if direction < 0 else row_y + box.row_height(item) + 1]
	if not release_immediately:
		box.ddt.reset_mock()
		box.draw(0, 0, 300, 600)
		markers = [call.args[0] for call in box.ddt.rect.call_args_list if call.args[1] == box.colours.queue_drag_indicator_colour]
		assert len(markers) == 1
		assert markers[0][1] < row_y if direction < 0 else markers[0][1] > row_y + box.row_height(item)
	box.inp.mouse_down = False
	box.inp.mouse_up = True
	box.draw(0, 0, 300, 600)
	expected = [before[1], before[0], *before[2:]] if direction < 0 else [before[0], before[2], before[1], *before[3:]]
	assert items == expected
	assert box.dragging is None
	if source == "expanded_album":
		assert track_ids(item) == [2, 3]


def test_leaving_row_horizontally_also_offers_a_changed_drop(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	items = [queue_item_gen(track_id, position, 100) for position, track_id in enumerate((1, 2, 5))]
	box.pctl.force_queue = items
	attach_ui(box, monkeypatch)
	box.inp.mouse_position = [100, 70]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	box.inp.mouse_position = [10, 70]
	box.ddt.reset_mock()
	box.draw(0, 0, 300, 600)
	assert any(call.args[1] == box.colours.queue_drag_indicator_colour for call in box.ddt.rect.call_args_list)
	box.inp.mouse_down = False
	box.inp.mouse_up = True
	box.draw(0, 0, 300, 600)
	assert [item.track_id for item in items] == [2, 1, 5]
	assert album not in items


def test_returning_to_custom_panel_start_region_cancels_drop(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	attach_ui(box, monkeypatch)
	box.inp.to_screen = lambda x, y: (x + 500, y + 300)
	box.inp.mouse_position = [100, 108]
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.draw(0, 0, 300, 600)
	box.inp.mouse_position = [100, 129]
	box.draw(0, 0, 300, 600)
	assert box.drag_moved
	box.inp.mouse_position = [100, 108]
	box.inp.mouse_down = False
	box.inp.mouse_up = True
	box.ddt.reset_mock()
	box.draw(0, 0, 300, 600)
	assert track_ids(album) == [1, 2, 3, 4]
	assert box.dragging is None
	assert not any(call.args[1] == box.colours.queue_drag_indicator_colour for call in box.ddt.rect.call_args_list)


def test_album_marker_stays_after_expanded_group_and_drop_matches(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	dragged = queue_item_gen(5, 4, 100, QueueType.ALBUM)
	following = queue_item_gen(5, 4, 100)
	box.pctl.force_queue = [dragged, album, following]
	attach_ui(box, monkeypatch)
	box.dragging = dragged.uuid_int
	box.drag_moved = True
	box.inp.mouse_down = True
	rows, end_y, list_extends = box.visible_rows(0, 600)
	group_rows = [row for row in rows if row[0] == album or row[1] == album]
	expected_y = group_rows[-1][2] + group_rows[-1][3] + 2
	for mouse_y in range(group_rows[0][2], int(expected_y)):
		box.inp.mouse_position = [100, mouse_y]
		assert box.drop_target(rows, 0, end_y, list_extends) == (following.uuid_int, None, expected_y)
		box.ddt.reset_mock()
		box.draw(0, 0, 300, 600)
		markers = [call.args[0] for call in box.ddt.rect.call_args_list if call.args[1] == box.colours.queue_drag_indicator_colour]
		assert markers == [(13, expected_y, 272, 2)]
	box.inp.mouse_down = False
	box.inp.mouse_up = True
	box.draw(0, 0, 300, 600)
	assert box.pctl.force_queue == [album, dragged, following]
	assert track_ids(album) == [1, 2, 3, 4]


def test_album_can_still_drop_before_group_from_above(monkeypatch: pytest.MonkeyPatch) -> None:
	box, album = make_queue()
	box.toggle_album(album.uuid_int)
	dragged = queue_item_gen(5, 4, 100, QueueType.ALBUM)
	box.pctl.force_queue.append(dragged)
	attach_ui(box, monkeypatch)
	box.dragging = dragged.uuid_int
	box.drag_moved = True
	box.inp.mouse_up = True
	box.inp.mouse_position = [100, 29]
	box.draw(0, 0, 300, 600)
	assert box.pctl.force_queue == [dragged, album]



def test_skipping_a_stale_queue_entry_keeps_end_for_the_notification() -> None:
	box, _album = make_queue()
	pctl = box.pctl
	pctl.random_mode = pctl.repeat_mode = pctl.album_repeat_mode = pctl.album_shuffle_mode = False
	pctl.prefs.playback_follow_cursor = pctl.prefs.true_shuffle = pctl.prefs.album_shuffle_lock_mode = False
	pctl.selected_in_playlist = 0
	pctl.shuffle_pools = {}
	pctl.track_queue = [1]
	pctl.queue_step = 0
	# Queued album whose track has since left the playlist: it's dropped and advance runs again
	pctl.force_queue = [queue_item_gen(9, 0, 100, QueueType.ALBUM)]
	pctl.master_library[9] = SimpleNamespace(index=9, parent_folder_path="gone", length=60, skips=0)
	pctl.advance(quiet=True, end=True)
	assert pctl.force_queue == []
	assert pctl.track_queue[-1] == 2
	pctl.tauon.notify_song.assert_called_once()
