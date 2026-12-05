# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

from tauon.t_modules.t_main import StandardPlaylist


def make_view(folders: list[str], playing: int = -1, selected: int = 0, album_only: bool = True) -> StandardPlaylist:
	tracks = {i: SimpleNamespace(index=i, parent_folder_path=f, album=f, artist="", album_artist="", disc_number="") for i, f in enumerate(folders)}
	view = object.__new__(StandardPlaylist)
	view.pctl = SimpleNamespace(
		default_playlist=list(tracks),
		multi_playlist=[SimpleNamespace(uuid_int=1, hide_title=False)],
		active_playlist_viewing=0,
		active_playlist_playing=0 if playing >= 0 else 1,
		playlist_playing_position=playing,
		selected_in_playlist=selected,
		playlist_view_position=0,
		get_track=tracks.__getitem__,
		playing_object=lambda: tracks.get(playing),
	)
	view.prefs = SimpleNamespace(
		tracklist_album_only=album_only, column_album_art_full_height=False, tracklist_title_style="compact", break_enable=True)
	view.gui = SimpleNamespace(
		custom_mode=False, set_mode=False, pl_st=[], scale=1, playlist_row_height=20, playlist_scroll_pixels=0)
	view.smooth_scroll = Mock()
	view.album_only_owner = None
	view._tracklist_layout_key = None
	view._tracklist_layout_gen = 0
	view._album_bounds_key = None
	view._album_bounds = None
	view._album_start_seen = None
	view._visible_rows = 0
	return view


FOLDERS = ["a"] * 3 + ["b"] * 4 + ["c"] * 2


def test_bounds_follow_playing_track() -> None:
	view = make_view(FOLDERS, playing=4)
	assert view._current_album_bounds() == (3, 7)


def test_bounds_fall_back_to_selection() -> None:
	view = make_view(FOLDERS, selected=8)
	assert view._current_album_bounds() == (7, 9)


def test_off_means_whole_playlist() -> None:
	view = make_view(FOLDERS, playing=4, album_only=False)
	assert view._current_album_bounds() is None
	view._ensure_tracklist_layout()
	assert view._tracklist_row_bounds() == (0, view._tracklist_prefix_rows[-1])


def test_widget_owner_overrides_pref_in_custom_mode() -> None:
	view = make_view(FOLDERS, playing=4, album_only=False)
	view.album_only_owner = SimpleNamespace(album_only=True)
	assert view._current_album_bounds() is None
	view.gui.custom_mode = True
	assert view._current_album_bounds() == (3, 7)


def test_scroll_is_clamped_to_album_starting_at_its_title() -> None:
	view = make_view(FOLDERS, playing=4)
	view._clamp_to_album()
	# Rows: a-title + 3, b-title + 4 -> b's title is row 4
	assert view.pctl.playlist_view_position == 3
	assert view.gui.playlist_scroll_pixels == 0
	view._set_tracklist_scroll_row(100)
	assert view._tracklist_scroll_row() == view._tracklist_prefix_rows[7] + 0.5
	view.set_tracklist_scroll_fraction(0)
	assert view._tracklist_scroll_row() == 4
	view._visible_rows = 10
	assert view._tracklist_row_bounds() == (4, 4)
	# Album ends at row 9; half a row of padding below it
	view._visible_rows = 3
	assert view._tracklist_row_bounds() == (4, 6.5)
