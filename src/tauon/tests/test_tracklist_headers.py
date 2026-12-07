# Copyright © 2026, Tauon contributors

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_main import (
	StandardPlaylist,
	Tauon,
	album_disc_split,
	album_folder_label,
	colliding_album_starts,
	disc_folder_split,
)

ROW = 20


def make_library(tracks: list[tuple]) -> dict[int, SimpleNamespace]:
	"""tracks: (folder, disc_number) or (folder, disc_number, {field: value}) per playlist entry."""
	library = {}
	for i, (folder, disc, *extra) in enumerate(tracks):
		fields = {
			"index": i, "parent_folder_path": folder, "parent_folder_name": folder.rsplit("/", 1)[-1],
			"album": folder, "album_artist": "", "artist": "", "date": "", "disc_number": disc, "length": 60}
		if extra:
			fields.update(extra[0])
		library[i] = SimpleNamespace(**fields)
	return library


def make_view(tracks: list[tuple], style: str = "compact") -> StandardPlaylist:
	library = make_library(tracks)
	view = object.__new__(StandardPlaylist)
	view.pctl = SimpleNamespace(
		default_playlist=list(library),
		multi_playlist=[SimpleNamespace(uuid_int=1, hide_title=False)],
		active_playlist_viewing=0,
		active_playlist_playing=1,
		playlist_playing_position=-1,
		selected_in_playlist=0,
		playlist_view_position=0,
		get_track=library.__getitem__,
		playing_object=lambda: None,
	)
	view.prefs = SimpleNamespace(
		tracklist_album_only=False, column_album_art_full_height=False, break_enable=True,
		tracklist_title_style=style)
	view.gui = SimpleNamespace(
		custom_mode=False, set_mode=False, pl_st=[], scale=1, playlist_row_height=ROW, playlist_scroll_pixels=0,
		request_tracklist_redraw=Mock(), star_row_icon=SimpleNamespace(w=14, h=13))
	view.smooth_scroll = Mock()
	view._settle_pending = False
	view.album_only_owner = None
	view._tracklist_layout_key = None
	view._tracklist_layout_snapshot = []
	view._tracklist_layout_gen = 0
	view._album_start_seen = None
	view._visible_rows = 0
	view._ensure_tracklist_layout()
	return view


TWO_DISCS = [("a", "1"), ("a", "1"), ("a", "2"), ("a", "2"), ("b", ""), ("b", "")]


def test_disc_rows_label_every_disc_of_multi_disc_albums() -> None:
	view = make_view(TWO_DISCS)
	sub = view.disc_row_height() / ROW
	assert view._tracklist_sub_rows == [sub, 0, sub, 0, 0, 0]
	assert view._tracklist_title_rows == [1, 0, 0, 0, 1, 0]
	# Title + disc row + track for the first entry
	assert view._tracklist_prefix_rows[1] == pytest.approx(2 + sub)
	assert view._tracklist_prefix_rows[-1] == pytest.approx(8 + 2 * sub)


def test_single_disc_album_has_no_disc_row() -> None:
	view = make_view([("a", "1"), ("a", "1"), ("b", "1")])
	assert view._tracklist_sub_rows == [0, 0, 0]


def test_full_titles_use_fixed_height() -> None:
	view = make_view(TWO_DISCS, style="full")
	assert view._tracklist_title_rows[0] == pytest.approx(view.title_row_height() / ROW)
	view.gui.playlist_row_height = 30
	view._ensure_tracklist_layout()
	# Same pixel height whatever the row height
	assert view._tracklist_title_rows[0] * 30 == pytest.approx(view.title_row_height())


def test_hidden_titles_drop_all_headers() -> None:
	view = make_view(TWO_DISCS)
	view.pctl.multi_playlist[0].hide_title = True
	view._ensure_tracklist_layout()
	assert view._tracklist_prefix_rows[-1] == len(TWO_DISCS)


def test_layout_rebuilds_after_middle_playlist_reorder() -> None:
	view = make_view([("a", "1"), ("b", "1"), ("a", "1"), ("b", "1"), ("c", "1")])
	view.pctl.default_playlist[1], view.pctl.default_playlist[2] = (
		view.pctl.default_playlist[2], view.pctl.default_playlist[1])

	view._ensure_tracklist_layout(verify=True)

	assert view._tracklist_title_rows == [1, 0, 1, 0, 1]


def test_scroll_entry_points_pick_up_reorder() -> None:
	view = make_view([("a", "1"), ("a", "1"), ("b", "1"), ("b", "1"), ("c", "1")])
	playlist = view.pctl.default_playlist
	playlist[1], playlist[2] = playlist[2], playlist[1]

	view.scroll_tracklist_rows(0)

	assert view._tracklist_title_rows == [1, 1, 1, 1, 1]


def test_album_only_bounds_follow_reorder() -> None:
	view = make_view([("x", "1"), ("a", "1"), ("a", "1"), ("a", "1"), ("a", "1"), ("y", "1"), ("z", "1"), ("w", "1")])
	view.prefs.tracklist_album_only = True
	view.pctl.selected_in_playlist = 1
	assert view._current_album_bounds() == (1, 5)
	# Swap an inner track out; the group's edges still look the same
	playlist = view.pctl.default_playlist
	playlist[2], playlist[6] = playlist[6], playlist[2]

	view._ensure_tracklist_layout(verify=True)

	assert view._current_album_bounds() == (1, 2)


def test_smooth_pixel_scroll_crosses_fractional_rows() -> None:
	view = make_view(TWO_DISCS, style="full")
	first_step = view._tracklist_step_height(0)
	view.gui.playlist_scroll_pixels = first_step + 5
	view._apply_tracklist_pixel_scroll()
	assert view.pctl.playlist_view_position == 1
	assert view.gui.playlist_scroll_pixels == pytest.approx(5)


def test_line_scroll_snaps_to_full_titles_only() -> None:
	view = make_view(TWO_DISCS, style="full")
	title = view._tracklist_title_rows[4]
	b_top = view._tracklist_prefix_rows[4]
	# Snapping hides 5 px of the title's top padding
	snap = b_top + 5 / ROW
	assert view.title_snap_trim() == pytest.approx(5 / ROW)
	# Down into b's title: stop at its top
	assert view.snap_line_scroll(b_top - 1, b_top + title / 2) == pytest.approx(snap)
	# Already snapped to it: skip past it rather than stick
	assert view.snap_line_scroll(snap, b_top + title / 2) == pytest.approx(b_top + title)
	# Up into it: land on its top
	assert view.snap_line_scroll(b_top + title + 2, b_top + title / 2) == pytest.approx(snap)
	# Disc rows don't snap
	disc_row_top = view._tracklist_prefix_rows[2]
	assert view.snap_line_scroll(0, disc_row_top + 0.1) == disc_row_top + 0.1


def test_compact_titles_never_snap() -> None:
	view = make_view(TWO_DISCS)
	assert view.snap_line_scroll(0, 4.5) == 4.5


def test_disc_label_prefers_subtitle() -> None:
	track = SimpleNamespace(disc_number="02", disc_subtitle="Twilight to Starlight")
	assert StandardPlaylist.disc_label(track) == "Twilight to Starlight"
	track.disc_subtitle = ""
	assert StandardPlaylist.disc_label(track) == "Disc 2"
	# Tracks saved before the field existed
	assert StandardPlaylist.disc_label(SimpleNamespace(disc_number="1")) == "Disc 1"


def test_integer_disc_numbers() -> None:
	# Subsonic and the M4A reader store disc numbers as ints
	view = make_view([("a", 1), ("a", 2), ("b", 0)])
	sub = view.disc_row_height() / ROW
	assert view._tracklist_sub_rows == [sub, sub, 0]
	assert StandardPlaylist.disc_label(SimpleNamespace(disc_number=2, disc_subtitle="")) == "Disc 2"


def test_settle_moves_partway_title_to_snap_position() -> None:
	view = make_view(TWO_DISCS, style="full")
	b_top = view._tracklist_prefix_rows[4]
	# Top edge left partway through b's title, as after a jump with leftover pixels
	view.pctl.playlist_view_position = 4
	view.gui.playlist_scroll_pixels = 12
	view.settle_on_full_title()
	assert view._tracklist_scroll_row() == pytest.approx(b_top + 5 / ROW)
	# Inside a track row: left alone
	view.pctl.playlist_view_position = 5
	view.gui.playlist_scroll_pixels = 5
	view.settle_on_full_title()
	assert view.pctl.playlist_view_position == 5
	assert view.gui.playlist_scroll_pixels == 5


def test_settle_off_main_thread_waits_for_render() -> None:
	view = make_view(TWO_DISCS, style="full")
	view.pctl.playlist_view_position = 4
	view.gui.playlist_scroll_pixels = 12
	thread = threading.Thread(target=view.settle_on_full_title)
	thread.start()
	thread.join()
	# Left for the main thread's next render
	assert view.gui.playlist_scroll_pixels == 12
	assert view._settle_pending
	view.gui.request_tracklist_redraw.assert_called()


def test_disc_number_formats_do_not_split_a_disc() -> None:
	view = make_view([("a", "1"), ("a", "01"), ("a", "1/2"), ("a", "2/2"), ("a", "02")])
	sub = view.disc_row_height() / ROW
	assert view._tracklist_sub_rows == [sub, 0, 0, sub, 0]


YEAR = ("1999", 316, 22, False)
DURATION = ("[ 45:00 ]", 12, 17, False)
GENRE = ("Progressive Electronic", 13, 15, True)


def full_layout(meta: list, album: str = "Album", width: int = 600, ratings: bool = True):
	"""Lay out a full title at x=0 with text measured as 7 px per character."""
	view = make_view(TWO_DISCS, style="full")
	view.gui.show_album_ratings = ratings
	view.gui.rsp_on_left = False
	view.ddt = SimpleNamespace(get_text_w=lambda text, _font: 7 * len(text))
	view._full_title_meta = lambda _tr, _pos: list(meta)
	tr = SimpleNamespace(album=album, album_artist="Artist", artist="Artist", parent_folder_path="zz", parent_folder_name="zz")
	return view, view._full_title_layout(tr, 0, 100, 0, width)


def test_full_title_rating_ignores_genre_width_and_sits_above_it() -> None:
	view, with_genre = full_layout([YEAR, DURATION, GENRE])
	_view, without = full_layout([YEAR, DURATION])
	# Only the year and duration push the stars left
	assert with_genre.rating[0] == without.rating[0]
	right = 600 - 12
	assert with_genre.rating[0] == right - (7 * len(DURATION[0]) + 2) - 80
	# Year and genre only: lifted clear of the genre line
	view, layout = full_layout([YEAR, GENRE])
	genre_top = layout.meta_y + YEAR[2]
	assert layout.rating[1] + view.gui.star_row_icon.h < genre_top
	top_pad, art_size = view._full_title_art_box()
	centred = round(100 + top_pad + art_size / 2 - view.gui.star_row_icon.h / 2)
	assert layout.rating[1] < centred


def test_full_title_rating_tucks_under_a_long_year_with_all_three_lines() -> None:
	long_year = ("14 March 1999", 316, 22, False)
	_view, three = full_layout([long_year, DURATION, GENRE])
	# Only the duration beside it counts
	assert three.rating[0] == 588 - (7 * len(DURATION[0]) + 2) - 80
	# Without the genre the stars are level with the year too, so it pushes them
	_view, two = full_layout([long_year, DURATION])
	assert two.rating[0] == 588 - (7 * len(long_year[0]) + 2) - 80


def test_full_title_genre_stops_at_the_middle() -> None:
	long_genre = ("Experimental Electronic, Ambient, Drone, Field Recordings, Musique Concrète", 13, 15, True)
	_view, layout = full_layout([YEAR, long_genre], album="A", width=900)
	genre_w = layout.meta[1][3]
	# Right-aligned at 900 - 12 - 2; its left edge stays right of the middle
	assert 886 - genre_w >= 450
	assert genre_w < 7 * len(long_genre[0])


def test_full_title_rating_beside_a_lone_genre_and_with_no_metadata() -> None:
	view, layout = full_layout([GENRE])
	top_pad, art_size = view._full_title_art_box()
	assert layout.rating[1] == round(100 + top_pad + art_size / 2 - view.gui.star_row_icon.h / 2)
	assert layout.rating[0] == 588 - (7 * len(GENRE[0]) + 2) - 80
	# Nothing on the right: 3 px further left than the old spot
	_view, empty = full_layout([])
	assert empty.rating[0] == 588 - 69
	# A lone year: 1 px tighter than the usual gap
	_view, year = full_layout([YEAR])
	assert year.rating[0] == 588 - (7 * len(YEAR[0]) + 2) - 80 + 1


def test_full_title_genre_truncates_before_the_album() -> None:
	album = "Album Title That Fills Most Of Its Line"  # 39 chars
	_view, layout = full_layout([YEAR, DURATION, GENRE], album=album, width=520)
	assert layout.text_max_w >= 7 * len(album)
	genre_w = layout.meta[2][3]
	assert genre_w < 7 * len(GENRE[0])
	# Far too little room: the genre is dropped rather than cut to a sliver
	_view, tight = full_layout([GENRE], album=album * 2, width=520)
	assert tight.meta[0][3] == 0


@pytest.mark.parametrize(
	("folder", "expected"),
	[
		("/m/Album/CD1", ("/m/Album", "1")),
		("/m/Album/cd02", ("/m/Album", "02")),
		("/m/Album/Disc 3", ("/m/Album", "3")),
		("/m/Album/disk2/", ("/m/Album", "2")),
		("/m/Album/CD1 - Bonus", ("/m/Album/CD1 - Bonus", "")),
		("/m/Album CD1", ("/m/Album CD1", "")),
		("/m/Album/CD0", ("/m/Album/CD0", "")),
		("CD1", ("CD1", "")),
	],
)
def test_disc_folder_split(folder: str, expected: tuple[str, str]) -> None:
	assert disc_folder_split(folder) == expected


CD_FOLDERS = [("x/A/CD1", ""), ("x/A/CD1", ""), ("x/A/CD2", ""), ("x/A/CD2", ""), ("x/B", "")]


def test_sibling_cd_folders_merge_into_one_album() -> None:
	view = make_view(CD_FOLDERS)
	sub = view.disc_row_height() / ROW
	assert view._tracklist_title_rows == [1, 0, 0, 0, 1]
	assert view._tracklist_sub_rows == [sub, 0, sub, 0, 0]
	assert view._album_art_block_starts == [0, 4]
	track = view.pctl.get_track
	assert StandardPlaylist.disc_label(track(0)) == "Disc 1"
	assert StandardPlaylist.disc_label(track(2)) == "Disc 2"
	assert StandardPlaylist.album_folder_name(SimpleNamespace(
		parent_folder_path="x/A/CD2", parent_folder_name="CD2")) == "A"


def test_cd_folders_under_different_parents_stay_apart() -> None:
	view = make_view([("x/A/CD1", ""), ("x/B/CD2", "")])
	assert view._tracklist_title_rows == [1, 1]
	assert view._tracklist_sub_rows == [0, 0]


def test_disc_tag_wins_over_folder_name() -> None:
	view = make_view([("x/A/CD1", "3"), ("x/A/CD2", "4")])
	assert StandardPlaylist.disc_label(view.pctl.get_track(0)) == "Disc 3"
	assert StandardPlaylist.disc_label(view.pctl.get_track(1)) == "Disc 4"


def test_lone_cd_folder_has_no_disc_row() -> None:
	view = make_view([("x/A/CD1", ""), ("x/A/CD1", ""), ("x/B", "")])
	assert view._tracklist_title_rows == [1, 0, 1]
	assert view._tracklist_sub_rows == [0, 0, 0]


def test_album_only_bounds_span_cd_folders() -> None:
	view = make_view(CD_FOLDERS)
	view.prefs.tracklist_album_only = True
	view.pctl.selected_in_playlist = 3
	assert view._current_album_bounds() == (0, 4)


def gallery_starts(tracks: list[tuple], combine_discs: bool) -> list[int]:
	library = make_library(tracks)
	tauon = SimpleNamespace(
		cm_clean_db=False,
		prefs=SimpleNamespace(gallery_combine_disc=combine_discs),
		pctl=SimpleNamespace(master_library=library))
	return Tauon.reload_albums(tauon, custom_list=list(library))


@pytest.mark.parametrize(
	("album", "expected"),
	[
		("Album (Disc 2)", ("Album", "2")),
		("Album - CD02", ("Album", "02")),
		("Album [Disk 1]", ("Album", "1")),
		("Album CD3", ("Album", "3")),
		("AlbumCD3", ("AlbumCD3", "")),
		("Disc 2", ("Disc 2", "")),
		("Album (Disc 0)", ("Album (Disc 0)", "")),
		("7", ("7", "")),
	],
)
def test_album_disc_split(album: str, expected: tuple[str, str]) -> None:
	assert album_disc_split(album) == expected


# Same album name, different artists and folders (#1148)
SAME_NAME_ALBUMS = [
	("music/deadmau5/7", "", {"album": "7", "artist": "deadmau5"}),
	("music/deadmau5/7", "", {"album": "7", "artist": "deadmau5"}),
	("music/Paul Kalkbrenner/7", "", {"album": "7", "artist": "Paul Kalkbrenner"}),
	("music/Paul Kalkbrenner/7", "", {"album": "7", "artist": "Paul Kalkbrenner"}),
]


def test_same_named_albums_by_different_artists_stay_apart() -> None:
	assert make_view(SAME_NAME_ALBUMS)._tracklist_title_rows == [1, 0, 1, 0]
	assert gallery_starts(SAME_NAME_ALBUMS, combine_discs=True) == [0, 2]
	assert gallery_starts(SAME_NAME_ALBUMS, combine_discs=False) == [0, 2]


DISC_NAME_FOLDERS = [
	("m/X (Disc 1)", "", {"album": "X (Disc 1)", "album_artist": "A"}),
	("m/X (Disc 1)", "", {"album": "X (Disc 1)", "album_artist": "A"}),
	("m/X (Disc 2)", "", {"album": "X (Disc 2)", "album_artist": "A"}),
	("m/Y", "", {"album": "Y", "album_artist": "A"}),
]


def test_disc_set_in_separate_folders_shows_disc_rows() -> None:
	view = make_view(DISC_NAME_FOLDERS)
	sub = view.disc_row_height() / ROW
	assert view._tracklist_title_rows == [1, 0, 0, 1]
	assert view._tracklist_sub_rows == [sub, 0, sub, 0]
	assert StandardPlaylist.disc_label(view.pctl.get_track(2)) == "Disc 2"
	assert view.album_group_bounds(1) == (0, 3)


def test_gallery_setting_picks_one_tile_or_one_per_disc() -> None:
	assert gallery_starts(DISC_NAME_FOLDERS, combine_discs=True) == [0, 3]
	assert gallery_starts(DISC_NAME_FOLDERS, combine_discs=False) == [0, 2, 3]
	assert gallery_starts(CD_FOLDERS, combine_discs=True) == [0, 4]
	assert gallery_starts(CD_FOLDERS, combine_discs=False) == [0, 2, 4]


def test_disc_tags_make_a_set_of_same_named_folders() -> None:
	tracks = [
		("m/X a", "1", {"album": "X", "album_artist": "A"}),
		("m/X b", "2", {"album": "X", "album_artist": "A"}),
	]
	view = make_view(tracks)
	sub = view.disc_row_height() / ROW
	assert view._tracklist_title_rows == [1, 0]
	assert view._tracklist_sub_rows == [sub, sub]
	assert gallery_starts(tracks, combine_discs=False) == [0, 1]


def test_same_named_editions_in_other_folders_stay_apart() -> None:
	tracks = [
		("m/19", "1", {"album": "19", "album_artist": "Adele", "date": "2008"}),
		("m/19 (Deluxe)", "1", {"album": "19", "album_artist": "Adele", "date": "2008"}),
	]
	assert make_view(tracks)._tracklist_title_rows == [1, 1]
	assert gallery_starts(tracks, combine_discs=True) == [0, 1]


def test_different_date_or_untagged_album_splits_folders() -> None:
	dated = [
		("m/X a", "", {"album": "X", "date": "2001"}),
		("m/X b", "", {"album": "X", "date": "2002"}),
	]
	untagged = [("m/a", "", {"album": ""}), ("m/b", "", {"album": ""})]
	for tracks in (dated, untagged):
		assert make_view(tracks)._tracklist_title_rows == [1, 1]
		assert gallery_starts(tracks, combine_discs=True) == [0, 1]


def test_server_album_ids_keep_same_named_albums_apart() -> None:
	tracks = [
		("Adele/19", "1", {"album": "19", "album_artist": "Adele", "jellyfin_album_id": "al1"}),
		("Adele/19 (2)", "1", {"album": "19", "album_artist": "Adele", "jellyfin_album_id": "al2"}),
	]
	assert make_view(tracks)._tracklist_title_rows == [1, 1]
	assert gallery_starts(tracks, combine_discs=True) == [0, 1]


EDITIONS = [
	("m/Adele/19", "1", {"album": "19", "album_artist": "Adele"}),
	("m/Adele/19", "1", {"album": "19", "album_artist": "Adele"}),
	("m/Adele/Adele - 19 (Deluxe Edition)", "1", {"album": "19", "album_artist": "Adele"}),
	("m/Adele/21", "1", {"album": "21", "album_artist": "Adele"}),
]


def test_same_titled_albums_in_other_folders_are_marked() -> None:
	view = make_view(EDITIONS)
	assert view._colliding_titles == {0, 2}
	track = view.pctl.get_track
	assert album_folder_label(track(0)) == "19"
	assert album_folder_label(track(2)) == "19 (Deluxe Edition)"


def test_repeated_album_and_disc_sets_are_not_marked() -> None:
	library = make_library([
		("m/X", "1", {"album": "X", "album_artist": "A"}),
		("m/Y", "1", {"album": "Y", "album_artist": "A"}),
		("m/X", "1", {"album": "X", "album_artist": "A"}),
	])
	assert colliding_album_starts(list(library), [0, 1, 2], library.__getitem__) == set()
	# Discs of one set shown as separate gallery tiles
	library = make_library(DISC_NAME_FOLDERS)
	assert colliding_album_starts(list(library), [0, 2, 3], library.__getitem__) == {0, 2}
	library = make_library(CD_FOLDERS)
	assert colliding_album_starts(list(library), [0, 2, 4], library.__getitem__) == set()


def test_folder_label_keeps_names_that_are_only_the_artist() -> None:
	track = SimpleNamespace(
		parent_folder_path="m/Adele - ", parent_folder_name="Adele - ", album_artist="Adele", artist="")
	assert album_folder_label(track) == "Adele - "


def test_title_artist_falls_back_to_a_shared_track_artist() -> None:
	view = make_view([
		("m/Shared/CD1", "1", {"album": "Shared", "artist": "A"}),
		("m/Shared/CD2", "2", {"album": "Shared", "artist": "A"}),
		("m/Mixed", "1", {"album": "Mixed", "artist": "A"}),
		("m/Mixed", "1", {"album": "Mixed", "artist": "B"}),
		("m/Tagged", "1", {"album": "Tagged", "artist": "A", "album_artist": "Various"}),
	])
	assert view._album_group_starts == [0, 2, 4]
	assert view.title_artist(0) == "A"
	assert view.title_artist(2) == ""
	assert view.title_artist(4) == "Various"
