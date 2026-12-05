# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_main import AlbumStarStore, PlayerCtl, Tauon


def make_generator(code: str) -> Tauon:
	tauon = Tauon.__new__(Tauon)
	tauon.server_sync = SimpleNamespace(background=set())
	tauon.pctl = PlayerCtl.__new__(PlayerCtl)
	tauon.pctl.multi_playlist = [
		SimpleNamespace(uuid_int=100, title="My Library", playlist_ids=[3, 1, 7, 2, 4, 8, 5, 6]),
		SimpleNamespace(uuid_int=200, title="Filtered", playlist_ids=[]),
	]
	tauon.pctl.gen_codes = {200: code}
	tauon.pctl.master_library = {}
	for track_id, artist, album_artist, album in (
		(1, "Guest One", "Compilation", "Shared Title"),
		(2, "Guest Two", "Compilation", "Shared Title"),
		(3, "Artist", "", "Three Stars"),
		(4, "Artist", "", "Three Stars"),
		(5, "Artist", "", "Half Star"),
		(6, "Artist", "", "Half Star"),
		(7, "Other Artist", "", "Shared Title"),
		(8, "Artist", "", "Shared Title"),
	):
		tauon.pctl.master_library[track_id] = SimpleNamespace(
			index=track_id, artist=artist, album_artist=album_artist, album=album,
			parent_folder_path=album,
		)
	tauon.album_star_store = AlbumStarStore.__new__(AlbumStarStore)
	tauon.album_star_store.db = {
		"Compilation:Shared Title": 8, "Artist:Three Stars": 6, "Artist:Half Star": 7,
		"Artist:Shared Title": 0,
	}
	tauon.star_store = SimpleNamespace(get_rating=lambda track_id: {1: 0, 7: 10}.get(track_id, 6))
	tauon.gui = SimpleNamespace(request_tracklist_redraw=Mock())
	tauon.generator_box = SimpleNamespace(active=False)
	tauon.tree_view_box = SimpleNamespace(clear_target_pl=Mock())
	tauon.pctl.notify_database_changed = Mock()
	tauon.reload = Mock()
	return tauon


@pytest.mark.parametrize(("code", "expected"), [
	("rata>3", [1, 2, 5, 6]),
	("rata<3.5", [3, 7, 4, 8]),
	("rata=3.5", [5, 6]),
	("rata>3.5", [1, 2]),
	("rata=3", [3, 4]),
	("rata=0", [7, 8]),
	("rata>0", [3, 1, 2, 4, 5, 6]),
	("rata<5", [3, 1, 7, 2, 4, 8, 5, 6]),
	("rata>3 rata<4", [5, 6]),
	("rata>5", []),
])
def test_album_rating_filters(code: str, expected: list[int]) -> None:
	tauon = make_generator(f's"My Library" a {code}')
	tauon.regenerate_playlist(1)
	assert tauon.pctl.multi_playlist[1].playlist_ids == expected
	assert tauon.gui.gen_code_errors == (False if expected else "empty")
	assert not tauon.pctl.regen_in_progress
	assert tauon.pctl.multi_playlist[0].playlist_ids == [3, 1, 7, 2, 4, 8, 5, 6]


@pytest.mark.parametrize("code", ["rata>oops", "rata<", "rata="])
def test_invalid_album_rating_reports_generator_error(code: str) -> None:
	tauon = make_generator(f's"My Library" a {code}')
	tauon.regenerate_playlist(1)
	assert tauon.gui.gen_code_errors is True
	assert tauon.pctl.multi_playlist[1].playlist_ids == [3, 1, 7, 2, 4, 8, 5, 6]
	assert not tauon.pctl.regen_in_progress


def test_album_rating_sort_still_accepts_bare_operator() -> None:
	tauon = make_generator('s"My Library" a rata>')
	tauon.pctl.multi_playlist[0].playlist_ids = [3, 4, 1, 2, 5, 6, 7, 8]
	tauon.regenerate_playlist(1)
	assert tauon.pctl.multi_playlist[1].playlist_ids == [1, 2, 5, 6, 3, 4, 7, 8]
	assert tauon.gui.gen_code_errors is False


@pytest.mark.parametrize(("code", "expected"), [
	("rat>3", [7]),
	("rat<3", [1]),
	("rat=3", [3, 2, 4, 8, 5, 6]),
])
def test_track_rating_filters_still_use_track_ratings(code: str, expected: list[int]) -> None:
	tauon = make_generator(f's"My Library" a {code}')
	tauon.regenerate_playlist(1)
	assert tauon.pctl.multi_playlist[1].playlist_ids == expected
	assert tauon.gui.gen_code_errors is False
