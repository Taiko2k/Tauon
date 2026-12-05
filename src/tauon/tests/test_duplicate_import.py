# Copyright © 2026, Tauon contributors
"""Duplicate choices apply to entire playlist drops before playlist mutation."""

import os

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

import pytest

from tauon.t_modules.t_draw import TDraw
from tauon.t_modules.t_main import (
	ColoursClass,
	Drawing,
	DropImportAction,
	DuplicateImportBox,
	Input,
	LoadClass,
	PlayerCtl,
	Tauon,
)


def make_tauon(destination: list[int]) -> Tauon:
	tauon = Tauon.__new__(Tauon)
	tauon.gui = SimpleNamespace(
		request_frame=Mock(), request_tracklist_redraw=Mock(), playlist_hold=False,
		shift_selection=[], keymaps=SimpleNamespace(hits=[]), scale=1,
	)
	tauon.inp = Input(tauon.gui)
	tauon.pctl = PlayerCtl.__new__(PlayerCtl)
	tauon.pctl.multi_playlist = [SimpleNamespace(uuid_int=100, playlist_ids=destination[:])]
	tauon.pctl.default_playlist = [1, 2, 3, 4]
	tauon.pctl.gen_codes = {}
	tauon.pctl.notify_database_changed = Mock()
	tauon.pctl.update_shuffle_pool = Mock()
	tauon.tree_view_box = SimpleNamespace(clear_target_pl=Mock(), dragging_name="")
	tauon.thread_manager = SimpleNamespace(ready=Mock())
	tauon.sort_track_2 = Mock()
	tauon.clear_gen_ask = Mock()
	tauon.load_orders = []
	tauon.duplicate_import_box = DuplicateImportBox(tauon)
	return tauon


@pytest.mark.parametrize(("skip", "expected"), [(False, [1, 1, 2, 2, 3]), (True, [1, 2, 3])])
def test_playlist_drop_waits_for_choice_and_preserves_order(skip: bool, expected: list[int]) -> None:
	tauon = make_tauon([1])
	tracks = [1, 2, 2, 3]
	tauon.add_playlist_tracks(100, tracks)
	tracks.clear()
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1]
	assert tauon.duplicate_import_box.requests[0][0] == 2
	tauon.duplicate_import_box.choose(skip)
	assert tauon.pctl.multi_playlist[0].playlist_ids == expected
	tauon.pctl.update_shuffle_pool.assert_called_once_with(100)
	assert not tauon.duplicate_import_box.active


def test_no_duplicates_continue_without_a_dialog() -> None:
	tauon = make_tauon([1])
	tauon.add_playlist_tracks(100, [3, 2])
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1, 3, 2]
	assert not tauon.duplicate_import_box.active


def test_skip_keeps_existing_duplicates_and_can_skip_every_incoming_track() -> None:
	tauon = make_tauon([1, 1])
	added = Mock()
	tauon.add_playlist_tracks(100, [1, 1], added)
	tauon.duplicate_import_box.choose(True)
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1, 1]
	added.assert_called_once_with(0)
	tauon.pctl.notify_database_changed.assert_not_called()


def test_drop_snapshots_selection_and_updates_actual_added_count() -> None:
	tauon = make_tauon([1])
	tauon.gui.shift_selection = [0, 1, 2]
	tauon.inp.quick_drag = True
	tauon.gui.playlist_hold = True
	tauon.pctl.gen_codes[100] = 's"Source"'
	adds = []
	tauon.drop_selected_tracks(0, adds)
	tauon.gui.shift_selection.clear()
	tauon.pctl.default_playlist = [4]
	assert not tauon.inp.quick_drag
	assert not tauon.gui.playlist_hold
	tauon.clear_gen_ask.assert_not_called()
	tauon.duplicate_import_box.choose(True)
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1, 2, 3]
	assert adds[0][:2] == [100, 2]
	tauon.clear_gen_ask.assert_called_once_with(100)


def test_choice_targets_playlist_id_after_reordering() -> None:
	tauon = make_tauon([1])
	tauon.add_playlist_tracks(100, [1, 2])
	tauon.pctl.multi_playlist.insert(0, SimpleNamespace(uuid_int=200, playlist_ids=[]))
	tauon.duplicate_import_box.choose(True)
	assert tauon.pctl.multi_playlist[0].playlist_ids == []
	assert tauon.pctl.multi_playlist[1].playlist_ids == [1, 2]


def test_deleted_destination_does_not_receive_tracks_or_run_completion() -> None:
	tauon = make_tauon([1])
	added = Mock()
	tauon.add_playlist_tracks(100, [1, 2], added)
	tauon.pctl.multi_playlist.clear()
	tauon.duplicate_import_box.choose(False)
	added.assert_not_called()


@pytest.mark.parametrize(("skip", "expected"), [(False, [1, 1, 2, 2]), (True, [1, 2])])
def test_merge_preserves_source_until_choice(skip: bool, expected: list[int]) -> None:
	tauon = make_tauon([1])
	tauon.pctl.multi_playlist.insert(0, SimpleNamespace(uuid_int=200, playlist_ids=[1, 2, 2]))
	tauon.pctl.delete_playlist_by_id = Mock(side_effect=lambda *_args, **_kwargs: tauon.pctl.multi_playlist.pop(0))
	tauon.combine_playlists(0, 1, check_lock=True)
	assert len(tauon.pctl.multi_playlist) == 2
	tauon.pctl.delete_playlist_by_id.assert_not_called()
	tauon.duplicate_import_box.choose(skip)
	assert tauon.pctl.multi_playlist[0].playlist_ids == expected
	assert tauon.dropped_playlist == 0
	tauon.pctl.delete_playlist_by_id.assert_called_once_with(200, force=True, check_lock=True)


def make_order(action: DropImportAction, tracks: list[int], stage: int = 2) -> LoadClass:
	order = LoadClass()
	order.drop_action = action
	order.playlist = 100
	order.tracks = tracks[:]
	order.stage = stage
	return order


@pytest.mark.parametrize(("skip", "expected"), [(False, [[1, 2], [2, 3, 3]]), (True, [[2], [3]])])
def test_external_drop_waits_for_all_files_and_asks_once(skip: bool, expected: list[list[int]]) -> None:
	tauon = make_tauon([1])
	action = DropImportAction(complete=False)
	first = make_order(action, [1, 2])
	second = make_order(action, [2, 3, 3], stage=1)
	tauon.load_orders = [first, second]
	assert not tauon.prepare_drop_import(first)
	action.complete = True
	assert not tauon.prepare_drop_import(first)
	assert not tauon.duplicate_import_box.active
	second.stage = 2
	assert not tauon.prepare_drop_import(first)
	assert not tauon.prepare_drop_import(second)
	assert len(tauon.duplicate_import_box.requests) == 1
	assert tauon.duplicate_import_box.requests[0][0] == 3
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1]
	tauon.duplicate_import_box.choose(skip)
	assert [first.tracks, second.tracks] == expected
	assert tauon.prepare_drop_import(first)
	assert tauon.prepare_drop_import(second)
	assert not tauon.duplicate_import_box.active


def test_external_drop_without_duplicates_and_rescans_do_not_prompt() -> None:
	tauon = make_tauon([1])
	action = DropImportAction()
	first = make_order(action, [2])
	second = make_order(action, [3])
	tauon.load_orders = [first, second]
	assert tauon.prepare_drop_import(first)
	assert action.checked
	rescan = LoadClass()
	rescan.replace_stem = True
	rescan.tracks = [1]
	assert tauon.prepare_drop_import(rescan)
	assert not tauon.duplicate_import_box.active


def test_separate_drops_get_independent_choices() -> None:
	tauon = make_tauon([1])
	first = make_order(DropImportAction(), [1, 2])
	second = make_order(DropImportAction(), [1, 3])
	tauon.load_orders = [first, second]
	assert not tauon.prepare_drop_import(first)
	assert not tauon.prepare_drop_import(second)
	tauon.duplicate_import_box.choose(True)
	assert first.tracks == [2]
	assert not tauon.prepare_drop_import(second)
	tauon.duplicate_import_box.choose(False)
	assert second.tracks == [1, 3]


@pytest.mark.parametrize("extension", ["m3u", "xspf"])
def test_dropped_playlist_files_join_the_action_and_keep_their_order(tmp_path: Path, extension: str) -> None:
	tauon = make_tauon([1])
	path = tmp_path / f"Imported.{extension}"
	path.write_text("")
	action = DropImportAction()
	parent = make_order(action, [])
	tauon.load_orders = [parent]
	tauon.parse_m3u = Mock(return_value=([3, 2, 3, 1], []))
	tauon.parse_xspf = Mock(return_value=([3, 2, 3, 1], [], "Imported"))
	getattr(tauon, f"load_{extension}")(str(path), drop_action=action)
	playlist = tauon.pctl.multi_playlist[-1]
	assert playlist.playlist_ids == []
	assert not tauon.prepare_drop_import(parent)
	assert tauon.duplicate_import_box.requests[0][0] == 1
	tauon.duplicate_import_box.choose(True)
	assert tauon.load_orders[-1].tracks == [3, 2, 1]
	assert tauon.load_orders[-1].preserve_order
	assert tauon.load_orders[-1].drop_action is action
	tauon.sort_track_2.assert_not_called()


@pytest.mark.parametrize("extension", ["m3u", "xspf"])
def test_repeated_fresh_playlist_file_entries_reuse_track_ids(tmp_path: Path, extension: str) -> None:
	tauon = make_tauon([])
	tauon.pctl.master_library = {}
	tauon.pctl.master_count = 1
	tauon.tag_scan = lambda track: track
	audio = tmp_path / "song.mp3"
	audio.write_bytes(b"")
	path = tmp_path / f"Imported.{extension}"
	if extension == "m3u":
		path.write_text(f"{audio}\n{audio}\n")
		tracks, stations = tauon.parse_m3u(str(path))
	else:
		path.write_text(
			'<playlist xmlns="http://xspf.org/ns/0/"><trackList>'
			f'<track><location>{audio.as_uri()}</location></track>'
			f'<track><location>{audio.as_uri()}</location></track>'
			'</trackList></playlist>',
		)
		tracks, stations, _name = tauon.parse_xspf(str(path))
	assert tracks == [1, 1]
	assert stations == []
	assert len(tauon.pctl.master_library) == 1


def test_new_playlist_drop_checks_repeats_within_the_selection() -> None:
	tauon = make_tauon([])
	tauon.pctl.default_playlist = [1, 2, 1]
	tauon.pctl.get_track = Mock(return_value=SimpleNamespace(album="Album", artist="Artist", album_artist=""))

	def new_playlist(switch: bool) -> int:
		assert not switch
		tauon.pctl.multi_playlist.append(tauon.pl_gen(title="New Playlist"))
		return len(tauon.pctl.multi_playlist) - 1

	tauon.new_playlist = new_playlist
	tauon.drop_tracks_to_new_playlist([0, 1, 2])
	assert tauon.pctl.multi_playlist[-1].playlist_ids == []
	tauon.duplicate_import_box.choose(True)
	assert tauon.pctl.multi_playlist[-1].playlist_ids == [1, 2]
	assert tauon.pctl.multi_playlist[-1].title == "Artist - Album"


def prepare_renderer(tauon: Tauon) -> None:
	tauon.window_size = [800, 600]
	tauon.aero = SimpleNamespace(active=False)
	tauon.colours = ColoursClass()
	tauon.ddt = create_autospec(TDraw, instance=True)
	tauon.ddt.get_text_w.return_value = 100
	tauon.ddt.get_text_wh.return_value = (200, 20)
	tauon.draw = SimpleNamespace(
		gui=tauon.gui, inp=tauon.inp, ddt=tauon.ddt, colours=tauon.colours, tauon=tauon,
		fields=SimpleNamespace(add=Mock()), coll=lambda _rect: False,
	)
	tauon.draw.button = lambda *args, **kwargs: Drawing.button(tauon.draw, *args, **kwargs)


def test_dialog_blocks_background_input_and_requires_a_choice() -> None:
	tauon = make_tauon([1])
	prepare_renderer(tauon)
	tauon.add_playlist_tracks(100, [1, 2])
	tauon.inp.mouse_click = True
	tauon.inp.key_esc_press = True
	tauon.inp.mouse_position[:] = [40, 50]
	tauon.gui.keymaps.hits = ["delete-playlist"]
	tauon.duplicate_import_box.handle_input()
	assert not tauon.inp.mouse_click
	assert not tauon.inp.key_esc_press
	assert tauon.gui.keymaps.hits == []
	tauon.duplicate_import_box.render()
	assert tauon.duplicate_import_box.active
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1]
	tauon.inp.key_return_press = True
	tauon.duplicate_import_box.handle_input()
	tauon.duplicate_import_box.render()
	assert not tauon.duplicate_import_box.active
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1, 2]


def test_dialog_keyboard_can_select_add_duplicates() -> None:
	tauon = make_tauon([1])
	prepare_renderer(tauon)
	tauon.add_playlist_tracks(100, [1, 2])
	tauon.inp.key_tab_press = True
	tauon.inp.key_return_press = True
	tauon.duplicate_import_box.handle_input()
	tauon.duplicate_import_box.render()
	assert tauon.pctl.multi_playlist[0].playlist_ids == [1, 1, 2]


@pytest.mark.parametrize(("mouse_x", "expected"), [(330, [1, 1, 2]), (460, [1, 2])])
def test_dialog_buttons_resume_the_import(mouse_x: int, expected: list[int]) -> None:
	tauon = make_tauon([1])
	prepare_renderer(tauon)
	tauon.draw.coll = lambda rect: (
		rect[0] <= tauon.inp.mouse_position[0] < rect[0] + rect[2]
		and rect[1] <= tauon.inp.mouse_position[1] < rect[1] + rect[3]
	)
	tauon.add_playlist_tracks(100, [1, 2])
	tauon.inp.mouse_position[:] = [mouse_x, 325]
	tauon.inp.mouse_click = True
	tauon.duplicate_import_box.handle_input()
	tauon.duplicate_import_box.render()
	assert tauon.pctl.multi_playlist[0].playlist_ids == expected
	assert not tauon.duplicate_import_box.active
