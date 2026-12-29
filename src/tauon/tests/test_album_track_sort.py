# Copyright © 2026, Tauon contributors

from __future__ import annotations

from types import SimpleNamespace

from tauon.t_modules.t_main import PlayerCtl, Tauon, TrackClass

# Multi-disc CUE rips in CD1, CD2... folders interleaved when every disc
# carried the same disc number. https://github.com/Taiko2k/Tauon/issues/1063


def _track(index: int, folder: str, number: int, disc: str, filename: str = "cd_rip.flac") -> TrackClass:
	track = TrackClass()
	track.index = index
	track.parent_folder_path = folder
	track.parent_folder_name = folder.rsplit("/", 1)[-1]
	track.filename = filename
	track.album = "Album"
	track.album_artist = "Band"
	track.date = "2020"
	track.disc_number = disc
	track.track_number = number
	track.is_cue = True
	return track


def _sort(tracks: list[TrackClass], order: list[int]) -> list[tuple[str, int]]:
	library = {track.index: track for track in tracks}
	pctl = SimpleNamespace(master_library=library)
	pctl.index_key = lambda index: PlayerCtl.index_key(pctl, index)
	sortable = SimpleNamespace(pctl=pctl)
	playlist = list(order)
	Tauon.sort_album_tracks(sortable, playlist)
	return [(library[i].parent_folder_path.rsplit("/", 1)[-1], library[i].track_number) for i in playlist]


def _rips(disc_for: dict[str, str]) -> list[TrackClass]:
	tracks = []
	for folder, disc in disc_for.items():
		for number in (1, 2):
			tracks.append(_track(len(tracks), f"m/Album/{folder}", number, disc))
	return tracks


IN_ORDER = [("CD1", 1), ("CD1", 2), ("CD2", 1), ("CD2", 2), ("CD3", 1), ("CD3", 2)]


def test_discs_tagged_alike_stay_together() -> None:
	tracks = _rips({"CD1": "1", "CD2": "1", "CD3": "1"})
	assert _sort(tracks, range(6)) == IN_ORDER
	# Already interleaved
	assert _sort(tracks, [0, 2, 4, 1, 3, 5]) == IN_ORDER


def test_untagged_discs_follow_folder_names() -> None:
	assert _sort(_rips({"CD1": "", "CD2": "", "CD3": ""}), [0, 2, 4, 1, 3, 5]) == IN_ORDER


def test_disc_tags_order_folders() -> None:
	# Folder names say one thing, tags another: tags win
	tracks = _rips({"CD1": "2", "CD2": "1"})
	assert _sort(tracks, range(4)) == [("CD2", 1), ("CD2", 2), ("CD1", 1), ("CD1", 2)]


def test_different_albums_keep_their_order() -> None:
	tracks = _rips({"CD1": "1"})
	other = _track(2, "m/Other", 1, "1")
	other.album = "Other"
	tracks.append(other)
	assert _sort(tracks, [2, 1, 0]) == [("Other", 1), ("CD1", 1), ("CD1", 2)]


def _one_folder(discs: list[str]) -> list[TrackClass]:
	return [
		_track(i * 2 + number - 1, "m/Album", number, disc, f"{disc}{number}.flac")
		for i, disc in enumerate(discs) for number in (1, 2)]


def _sorted_names(discs: list[str], order: list[int]) -> tuple[list[str], list[str]]:
	"""Filenames after the album sort, and after sorting by track number alone."""
	tracks = _one_folder(discs)
	library = {track.index: track for track in tracks}
	pctl = SimpleNamespace(master_library=library)
	pctl.index_key = lambda index: PlayerCtl.index_key(pctl, index)
	by_album = list(order)
	Tauon.sort_album_tracks(SimpleNamespace(pctl=pctl), by_album)
	by_track = sorted(order, key=pctl.index_key)
	return [library[i].filename for i in by_album], [library[i].filename for i in by_track]


def test_lettered_sides_stay_together() -> None:
	expected = ["A1.flac", "A2.flac", "B1.flac", "B2.flac"]
	assert _sorted_names(["A", "B"], [2, 0, 3, 1]) == (expected, expected)
	# Case doesn't split a side
	tracks = _one_folder(["a", "B"])
	tracks[1].disc_number = "A"
	assert [t for _folder, t in _sort(tracks, [2, 0, 3, 1])] == [1, 2, 1, 2]


def test_lettered_sides_follow_numbered_discs() -> None:
	expected = ["21.flac", "22.flac", "101.flac", "102.flac", "A1.flac", "A2.flac"]
	assert _sorted_names(["A", "10", "2"], range(6)) == (expected, expected)


def test_numbers_inside_disc_names_sort_naturally() -> None:
	expected = ["Side 21.flac", "Side 22.flac", "Side 101.flac", "Side 102.flac"]
	assert _sorted_names(["Side 10", "Side 2"], range(4)) == (expected, expected)
