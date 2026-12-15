"""Concurrent activity, progress and popover input regression coverage."""

# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import builtins
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_activity import ActivityPopover, collect_activities
from tauon.t_modules.t_extra import ColourRGBA
from tauon.t_modules.t_main import Tauon


def make_tauon() -> SimpleNamespace:
	gui = SimpleNamespace(
		scale=1, to_got=0, to_get=0, im_cancel=False, tc_cancel=False, stop_sync=False,
		sync_progress="", buffering=False, buffering_text="", transcoding_batch_total=0,
		sync_folders_total=0, sync_folders_done=0, sync_files_total=0, sync_files_done=0,
		sync_transcode_folder=None, sync_transcode_failed=False, sync_speed=0,
		transcoding_batch_done=0, transcoding_batch_active=0, transcoding_overall_total=0, transcoding_overall_done=0,
		request_frame=Mock(), delay_frame=Mock(),
	)
	inp = SimpleNamespace(
		mouse_position=[0, 0], view_offset=(0, 0), mouse_click=False, mouse_down=False,
		right_click=False, right_down=False, middle_click=False, mouse_up=False,
		d_mouse_click=False, mouse_wheel=0, key_esc_press=False,
	)
	tauon = SimpleNamespace(
		gui=gui, inp=inp, pctl=SimpleNamespace(loading_in_progress=False),
		after_scan=[], cancel_tag_scan=False, playlist_autoscan=False, move_in_progress=False, cm_clean_db=False,
		to_scan=[], plex=SimpleNamespace(scanning=False, cancel_scan=False, scan_total=0), subsonic=SimpleNamespace(scanning=False, cancel_scan=False, scan_total=0),
		jellyfin=SimpleNamespace(scanning=False, cancel_scan=False, scan_total=0),
		tidal=SimpleNamespace(scanning=False, cancel_scan=False, scan_total=0), chrome_mode=False, transcode_list=[],
		transcode_state="", core_use=0, lrclib_uploads=[], rating_job=None,
		lastfm=SimpleNamespace(scanning_friends=False, scanning_loves=False, scanning_scrobbles=False, scanning_username=""),
		lfm_scrobbler=SimpleNamespace(queue=[]), scrobble_warning_timer=SimpleNamespace(get=lambda: 300),
		listen_alongers={}, server_sync=SimpleNamespace(stalled=lambda: []), regen_background=False,
		window_size=[800, 600], fields=SimpleNamespace(add=Mock()),
		thread_manager=SimpleNamespace(ready=Mock()),
		frame_pace=Mock(return_value=0.85 / 60),
		tool_tip=SimpleNamespace(test=Mock()),
		colours=SimpleNamespace(status_info_text=ColourRGBA(140, 190, 220, 255),
			top_panel_background=ColourRGBA(20, 20, 20, 255),
			menu_background=ColourRGBA(30, 30, 30, 255), menu_text=ColourRGBA(220, 220, 220, 255)),
		ddt=SimpleNamespace(rect=Mock(), line=Mock(), text=Mock(), bordered_rect=Mock(), get_text_w=lambda text, _font: len(text) * 6),
	)
	tauon.coll = lambda rect: rect[0] < inp.mouse_position[0] <= rect[0] + rect[2] and rect[1] <= inp.mouse_position[1] <= rect[1] + rect[3]
	tauon.is_level_zero = lambda include_menus=True: not (include_menus and tauon.top_panel.activity.open)
	tauon.top_panel = SimpleNamespace(activity=ActivityPopover(tauon, lambda colour, _bg, _contrast=4.5: colour))
	tauon.top_panel.activity.draw_spinner = Mock()  # a GPU texture, needs a renderer
	return tauon


@pytest.fixture
def tauon(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	monkeypatch.setattr(builtins, "_", lambda text: text, raising=False)
	return make_tauon()


def test_idle_and_download_monitor_do_not_create_activity(tauon: SimpleNamespace) -> None:
	tauon.dl_mon = SimpleNamespace(ready=["album.zip"], watching=["download"])
	activity = tauon.top_panel.activity
	assert activity.render_button(100, 7) == 0
	assert not activity.open
	tauon.fields.add.assert_not_called()
	tauon.ddt.line.assert_not_called()
	tauon.gui.delay_frame.assert_not_called()


def test_all_concurrent_jobs_are_visible_in_priority_order(tauon: SimpleNamespace) -> None:
	tauon.pctl.loading_in_progress = True
	tauon.after_scan = [1, 2]
	tauon.jellyfin.scanning = True
	tauon.transcode_list = [[1, 2, 3]]
	tauon.gui.transcoding_overall_total = 3
	# The tag scan row waits until the import is done
	assert [row.key for row in collect_activities(tauon)] == ["import", "jellyfin", "transcode"]
	tauon.pctl.loading_in_progress = False
	assert [row.key for row in collect_activities(tauon)] == ["scan", "jellyfin", "transcode"]


def test_shared_counters_are_not_presented_as_another_jobs_progress(tauon: SimpleNamespace) -> None:
	tauon.cm_clean_db = True
	tauon.gui.to_get = 100
	tauon.gui.to_got = 25
	assert collect_activities(tauon)[0].progress == 0.25
	tauon.pctl.loading_in_progress = True
	rows = collect_activities(tauon)
	assert rows[0].detail == ""
	assert rows[1].progress is None


def test_transcode_overall_and_current_album_are_distinct(tauon: SimpleNamespace) -> None:
	tauon.transcode_list = [[1] * 16, [2] * 8]
	tauon.gui.transcoding_overall_total = 40
	tauon.gui.transcoding_overall_done = 16
	tauon.gui.transcoding_batch_total = 16
	tauon.gui.transcoding_batch_done = 8
	tauon.gui.transcoding_batch_active = 4
	row = collect_activities(tauon)[0]
	assert row.progress == 0.6
	assert row.album_progress == 0.5
	assert row.album_active == 0.25
	# Concurrent completion can temporarily leave an outdated active count.
	tauon.gui.transcoding_batch_done = 15
	assert collect_activities(tauon)[0].album_active == 1 / 16


def test_cancel_is_scoped_to_the_chosen_job(tauon: SimpleNamespace) -> None:
	tauon.pctl.loading_in_progress = True
	tauon.transcode_list = [[1, 2], [3, 4]]
	activity = tauon.top_panel.activity
	activity.cancel("import")
	assert tauon.gui.im_cancel
	assert not tauon.gui.tc_cancel
	assert len(tauon.transcode_list) == 2
	tauon.gui.im_cancel = False
	activity.cancel("transcode")
	assert not tauon.gui.im_cancel
	assert tauon.gui.tc_cancel
	assert tauon.transcode_list == [[1, 2]]


def test_cancel_transcode_stops_its_parent_sync(tauon: SimpleNamespace) -> None:
	tauon.gui.sync_progress = "2 Folders Remaining"
	tauon.transcode_list = [[1, 2], [3]]
	tauon.top_panel.activity.cancel("transcode")
	assert tauon.gui.stop_sync
	assert tauon.gui.sync_progress == "Aborting Sync"


def test_sync_tracks_folders_and_files_independently(tauon: SimpleNamespace) -> None:
	tauon.gui.sync_progress = "Copying files to device"
	tauon.gui.sync_folders_total = 3
	tauon.gui.sync_folders_done = 1
	tauon.gui.sync_files_total = 4
	tauon.gui.sync_files_done = 2
	row = collect_activities(tauon)[0]
	assert row.progress == 1 / 3
	assert row.folder_progress == 0.5
	assert row.overall_count == "1 / 3 folders"
	assert row.folder_count == "2 / 4 files"


def test_sync_remains_visible_while_transcoding(tauon: SimpleNamespace) -> None:
	tauon.gui.sync_progress = "2 Folders Remaining"
	tauon.gui.sync_folders_total = 3
	tauon.gui.sync_folders_done = 1
	tauon.gui.sync_transcode_folder = [1, 2]
	tauon.transcode_list = [[1, 2]]
	tauon.gui.transcoding_batch_total = tauon.gui.transcoding_overall_total = 2
	tauon.gui.transcoding_batch_done = 1
	sync, transcode = collect_activities(tauon)
	assert sync.key == "sync"
	assert sync.progress == 1 / 3
	assert sync.folder_progress is None
	assert sync.folder_count == "Transcoding…"
	assert transcode.album_progress == 0.5
	tauon.top_panel.activity.cancel("sync")
	assert tauon.gui.stop_sync
	assert tauon.gui.tc_cancel
	assert not collect_activities(tauon)[0].cancel


def test_sync_preparation_has_indeterminate_progress(tauon: SimpleNamespace) -> None:
	tauon.gui.sync_progress = "Starting Sync..."
	row = collect_activities(tauon)[0]
	assert row.progress is None
	assert row.folder_progress is None
	assert row.folder_count == "Preparing…"


@pytest.mark.parametrize("sync_owned", [False, True])
def test_incomplete_transcode_only_fails_its_own_sync(tauon: SimpleNamespace, sync_owned: bool) -> None:
	batch = [1, 2]
	tauon.transcode_list = [batch]
	tauon.gui.sync_transcode_folder = batch if sync_owned else [3, 4]
	tauon.gui.transcoding_batch_total = 2
	tauon.gui.transcoding_batch_done = 1
	Tauon.finish_transcode(tauon)
	assert tauon.gui.sync_transcode_failed == sync_owned


def test_button_tracks_top_row_colour_and_disappears_when_done(tauon: SimpleNamespace) -> None:
	tauon.pctl.loading_in_progress = True
	tauon.jellyfin.scanning = True
	activity = tauon.top_panel.activity
	seen = []
	activity.readable_colour = lambda colour, _bg, _contrast=4.5: seen.append(colour) or colour
	activity.render_button(100, 7)
	assert seen[-1] == ColourRGBA(245, 170, 50, 255)
	tauon.pctl.loading_in_progress = False
	activity.render_button(100, 7)
	assert seen[-1] == ColourRGBA(90, 170, 240, 255)
	activity.open = True
	tauon.jellyfin.scanning = False
	assert activity.render_button(100, 7) == 0
	assert not activity.open
	assert activity.button_rect == (0, 0, 0, 0)


def test_popover_blocks_pointer_input_and_closes_without_click_through(tauon: SimpleNamespace) -> None:
	tauon.pctl.loading_in_progress = True
	activity = tauon.top_panel.activity
	activity.render_button(100, 7)
	activity.open = True
	activity.render()
	x, y, width, height = activity.panel_rect
	tauon.inp.mouse_position = [x + width / 2, y + height / 2]
	tauon.inp.mouse_click = tauon.inp.mouse_down = True
	tauon.inp.mouse_wheel = 2
	activity.handle_input(allowed=True)
	assert activity.open
	assert not tauon.inp.mouse_click
	assert not tauon.inp.mouse_down
	assert tauon.inp.mouse_wheel == 0
	tauon.inp.mouse_position = [700, 500]
	tauon.inp.mouse_click = True
	activity.handle_input(allowed=True)
	assert not activity.open
	assert not tauon.inp.mouse_click


def test_cancel_hit_does_not_cancel_other_rows(tauon: SimpleNamespace) -> None:
	tauon.pctl.loading_in_progress = True
	tauon.transcode_list = [[1, 2]]
	activity = tauon.top_panel.activity
	activity.render_button(100, 7)
	activity.open = True
	activity.render()
	key, rect = activity.cancel_rects[0]
	assert key == "import"
	tauon.inp.mouse_position = [rect[0] + 5, rect[1] + 5]
	tauon.inp.mouse_click = True
	activity.handle_input(allowed=True)
	assert tauon.gui.im_cancel
	assert not tauon.gui.tc_cancel


def test_escape_and_hidden_header_close_the_popover(tauon: SimpleNamespace) -> None:
	activity = tauon.top_panel.activity
	activity.open = True
	tauon.inp.key_esc_press = True
	activity.handle_input(allowed=True)
	assert not activity.open
	assert not tauon.inp.key_esc_press
	activity.open = True
	activity.button_drawn = False
	activity.render()
	assert not activity.open


@pytest.mark.parametrize("scale", [1, 1.25, 2])
@pytest.mark.parametrize("syncing", [False, True])
def test_custom_header_anchor_and_bars_stay_inside_panel(tauon: SimpleNamespace, scale: float, syncing: bool) -> None:
	tauon.gui.scale = scale
	tauon.window_size = [round(800 * scale), round(600 * scale)]
	tauon.inp.view_offset = (round(200 * scale), round(90 * scale))
	tauon.transcode_list = [[1] * 16]
	tauon.gui.transcoding_batch_total = 16
	tauon.gui.transcoding_batch_done = 8
	tauon.gui.transcoding_overall_total = 40
	tauon.gui.transcoding_batch_active = 4
	if syncing:
		tauon.gui.sync_progress = "Copying files to device"
		tauon.gui.sync_folders_total = 3
		tauon.gui.sync_folders_done = 1
		tauon.gui.sync_files_total = 4
		tauon.gui.sync_files_done = 2
	activity = tauon.top_panel.activity
	activity.render_button(100 * scale, 7 * scale)
	assert activity.button_rect[0] == round(300 * scale)
	tauon.inp.view_offset = (0, 0)
	activity.open = True
	tauon.ddt.rect.reset_mock()
	activity.render()
	x, y, width, height = activity.panel_rect
	assert y > activity.button_rect[1]
	for call in tauon.ddt.rect.call_args_list:
		rx, ry, rw, rh = call.args[0]
		assert x <= rx <= rx + rw <= x + width
		assert y <= ry <= ry + rh <= y + height
	texts = [call.args[1] for call in tauon.ddt.text.call_args_list]
	assert "Overall" in texts
	assert "Current album" in texts
	if syncing:
		assert "Current folder" in texts
		assert "1 / 3 folders" in texts
		assert "2 / 4 files" in texts
	assert "Recently finished" not in texts
	assert "4 active" not in texts


def test_expired_listeners_do_not_keep_the_button_visible(tauon: SimpleNamespace) -> None:
	tauon.listen_alongers = {"expired": SimpleNamespace(get=lambda: 7)}
	assert collect_activities(tauon) == []


def test_transcode_totals_follow_queue_additions_and_reset_for_new_job(tauon: SimpleNamespace) -> None:
	Tauon.queue_transcode(tauon, [[1, 2], [3, 4, 5]])
	tauon.thread_manager.ready.assert_called_once_with("worker")
	tauon.gui.transcoding_batch_total = 2
	tauon.gui.transcoding_batch_done = 1
	assert collect_activities(tauon)[0].progress == 1 / 5
	Tauon.queue_transcode(tauon, [[6]])
	assert collect_activities(tauon)[0].progress == 1 / 6
	Tauon.finish_transcode(tauon)
	assert collect_activities(tauon)[0].progress == 2 / 6
	assert tauon.gui.transcoding_batch_total == 0
	Tauon.finish_transcode(tauon)
	Tauon.finish_transcode(tauon)
	assert collect_activities(tauon) == []
	Tauon.queue_transcode(tauon, [[7, 8]])
	assert tauon.gui.transcoding_overall_total == 2
	assert tauon.gui.transcoding_overall_done == 0
	assert collect_activities(tauon)[0].progress == 0


def test_transcode_all_starts_worker_and_get_list_only_previews(tauon: SimpleNamespace) -> None:
	tauon.test_ffmpeg = lambda: True
	tauon.prefs = SimpleNamespace(transcode_codec="opus")
	tauon.pctl.multi_playlist = [SimpleNamespace(playlist_ids=[1, 2, 3])]
	tauon.pctl.master_library = {
		1: SimpleNamespace(parent_folder_path="first", file_ext="flac"),
		2: SimpleNamespace(parent_folder_path="first", file_ext="flac"),
		3: SimpleNamespace(parent_folder_path="second", file_ext="flac"),
	}
	tauon.queue_transcode = lambda folders: Tauon.queue_transcode(tauon, folders)
	assert Tauon.convert_playlist(tauon, 0, get_list=True) == [[1, 2], [3]]
	tauon.thread_manager.ready.assert_not_called()
	assert tauon.transcode_list == []
	Tauon.convert_playlist(tauon, 0)
	assert tauon.transcode_list == [[1, 2], [3]]
	tauon.thread_manager.ready.assert_called_once_with("worker")


def test_unrelated_encoder_work_does_not_fill_current_album_bar(tauon: SimpleNamespace) -> None:
	tauon.transcode_list = [[1] * 16]
	tauon.gui.transcoding_batch_total = 16
	tauon.gui.transcoding_batch_active = 2
	tauon.core_use = 8
	assert collect_activities(tauon)[0].album_active == 2 / 16


def test_unavailable_popover_does_not_intercept_modal_clicks(tauon: SimpleNamespace) -> None:
	activity = tauon.top_panel.activity
	activity.open = True
	tauon.inp.mouse_click = True
	activity.handle_input(allowed=False)
	assert not activity.open
	assert tauon.inp.mouse_click


@pytest.mark.parametrize("refresh_rate", [60, 144])
def test_activity_uses_display_pacing_each_frame(tauon: SimpleNamespace, refresh_rate: int) -> None:
	tauon.pctl.loading_in_progress = True
	tauon.frame_pace.return_value = 0.85 / refresh_rate
	activity = tauon.top_panel.activity
	for opened in (False, True):
		activity.open = opened
		tauon.gui.delay_frame.reset_mock()
		activity.render_button(100, 7)
		activity.render()
		tauon.gui.delay_frame.assert_called_once_with(0.85 / refresh_rate)


@pytest.mark.parametrize("scale", [1, 2])
def test_spinner_is_drawn_inside_the_button_at_scale(tauon: SimpleNamespace, scale: int) -> None:
	tauon.pctl.loading_in_progress = True
	tauon.gui.scale = scale
	activity = tauon.top_panel.activity
	width = activity.render_button(100, 7)
	activity.draw_spinner.assert_called_once()
	cx, cy = activity.draw_spinner.call_args.args[:2]
	assert 100 <= cx <= 100 + width
	assert cy >= 7


def test_rating_job_row_shows_progress_and_cancels() -> None:
	from tauon.t_modules.t_ratings import RatingJob

	tauon = make_tauon()
	job = RatingJob(total=4, done=1)
	tauon.rating_job = job
	[row] = [row for row in collect_activities(tauon) if row.key == "ratings"]
	assert row.progress == 0.25
	assert row.cancel
	ActivityPopover(tauon, lambda colour: colour).cancel("ratings")
	assert job.cancel


def test_tidal_favourite_albums_show_progress(tauon: SimpleNamespace) -> None:
	tauon.tidal = SimpleNamespace(scanning=True, cancel_scan=False, can_cancel_scan=True, scan_total=40, scan_albums=True)
	tauon.gui.to_got = 10
	(row,) = collect_activities(tauon)
	assert (row.key, row.detail, row.progress, row.cancel) == ("tidal", "10 of 40 albums", 0.25, True)
	tauon.top_panel.activity.cancel("tidal")
	assert tauon.tidal.cancel_scan
