# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_main import PlayerCtl, SearchOverlay, Tauon, TrackClass


@pytest.fixture
def library() -> Tauon:
	owner = object.__new__(Tauon)
	owner.pctl = object.__new__(PlayerCtl)
	owner.pctl.multi_playlist = [
		SimpleNamespace(uuid_int=100, title="Library", playlist_ids=[1, 2, 3, 4, 5, 6, 7, 1]),
		SimpleNamespace(uuid_int=200, title="Scope", playlist_ids=[2, 3]),
		SimpleNamespace(uuid_int=300, title="Generated", playlist_ids=[8]),
	]
	owner.pctl.gen_codes = {300: 'lb"Warp"'}
	owner.pctl.master_library = {}
	for index, label in enumerate(
		("Warp Records", "Warp Records", "Sub-Pop", "Été Records", "", "Another Label", "Warp Future", "Warp Ghost"),
		start=1,
	):
		track = TrackClass()
		track.index, track.label = index, label
		track.title = f"Song {index}" if index != 5 else "Warp Records"
		track.artist, track.album, track.composer = "Artist", "Album", "Composer"
		track.filename = f"{index}.flac"
		owner.pctl.master_library[index] = track
	owner.search_string_cache = {}
	owner.search_dia_string_cache = {}
	owner.search_field_cache = {}
	owner.search_dia_field_cache = {}
	owner.search_lyrics_cache = {}
	owner.use_cc = False
	owner.prefs = SimpleNamespace(sep_genre_multi=False, search_lyrics=False)
	owner.gui = SimpleNamespace(rename_playlist_box=False, request_tracklist_redraw=Mock(), combo_mode=False)
	owner.tree_view_box = SimpleNamespace(clear_target_pl=Mock())
	owner.pctl.notify_database_changed = Mock()
	owner.reload = Mock()
	owner.generator_box = SimpleNamespace(active=False)
	owner.server_sync = SimpleNamespace(background=set(), is_linked=lambda _pl: False, upload_service=lambda _pl: None)
	owner.search_over = object.__new__(SearchOverlay)
	owner.search_over.pctl = owner.pctl
	owner.search_over.tauon = owner
	owner.search_over.gui = owner.gui
	owner.search_over.inp = SimpleNamespace(key_return_press=True)
	return owner


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize(
	("query", "expected"),
	[
		("warp", "Warp Records"),
		("label records warp", "Warp Records"),
		("label SubPop", "Sub-Pop"),
		("label Ete", "Été Records"),
		("label été", "Été Records"),
	],
)
def test_global_label_search_with_and_without_cached_fields(
	library: Tauon, warm: bool, query: str, expected: str
) -> None:
	if warm:
		library._build_search_results("unmatched")  # noqa: SLF001
		library._build_search_results("不存在")  # noqa: SLF001
	results = library._build_search_results(query)  # noqa: SLF001
	assert any(result[0] == 10 and result[1] == expected for result in results)
	if query.startswith("label "):
		assert all(result[0] == 10 for result in results)
	else:
		assert {result[2] for result in results if result[0] == 2} >= {1, 2, 5, 7}
	warp = [result for result in results if result[0] == 10 and result[1] == "Warp Records"]
	if warp:
		assert len(warp) == 1
		assert warp[0][4] == 4


def test_label_result_selects_all_tracks_and_creates_a_playlist(library: Tauon) -> None:
	result = next(result for result in library._build_search_results("label Warp Records") if result[0] == 10)  # noqa: SLF001
	assert library.search_over.tracks_for_result(result) == [1, 2]
	library.pl_gen = lambda **kwargs: SimpleNamespace(uuid_int=400, **kwargs)
	library.pctl.switch_playlist = Mock()
	library.search_over.click_label("Warp Records")
	playlist = library.pctl.multi_playlist[-1]
	assert playlist.title == "Label: Warp Records"
	assert playlist.playlist_ids == [1, 2]
	library.pctl.switch_playlist.assert_called_once_with(3)
	assert not library.search_over.inp.key_return_press


def test_global_search_combines_title_and_label_terms_and_ignores_empty_label_query(library: Tauon) -> None:
	results = library._build_search_results("Song Warp")  # noqa: SLF001
	assert {result[2] for result in results if result[0] == 2} == {1, 2, 7, 8}
	assert library._build_search_results("label ") == []  # noqa: SLF001
	assert library._build_search_results("label   ") == []  # noqa: SLF001


def test_older_persisted_search_strings_cannot_hide_label_matches(library: Tauon) -> None:
	for index, track in library.pctl.master_library.items():
		old_string = (track.title + track.artist + track.album).lower()
		library.search_string_cache[index] = old_string
		library.search_dia_string_cache[index] = old_string
	results = library._build_search_results("label Warp Records")  # noqa: SLF001
	assert {result[1] for result in results} == {"Warp Records"}
	for query in ("label été", "label Ete", "label été"):
		results = library._build_search_results(query)  # noqa: SLF001
		assert {result[1] for result in results} == {"Été Records"}


@pytest.mark.parametrize(
	("code", "expected"),
	[
		('lb"warp"', [1, 2, 7]),
		('lb="WARP RECORDS"', [1, 2]),
		('lb="Warp"', []),
		('lb"records warp"', [1, 2]),
		('lb"subpop"', [3]),
		('lb="sub-pop"', [3]),
		('lb"Ete"', [4]),
		('lb="Été Records"', [4]),
		('s"Scope" lb"warp"', [2]),
		('s"Scope" lb"ghost"', []),
		('lb"warp" lb"subpop"', [1, 2, 7, 3]),
		('lb"warp" n1', [1]),
	],
)
def test_label_generator_respects_scope_matches_and_existing_codes(
	library: Tauon, code: str, expected: list[int]
) -> None:
	library.pctl.gen_codes[300] = code
	library.regenerate_playlist(2)
	assert library.pctl.multi_playlist[2].playlist_ids == expected
	assert library.gui.gen_code_errors == (False if expected else "empty")
	assert not library.pctl.regen_in_progress
	assert library.pctl.multi_playlist[0].playlist_ids == [1, 2, 3, 4, 5, 6, 7, 1]
