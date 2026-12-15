# Copyright © 2026, Tauon contributors

from __future__ import annotations

from types import SimpleNamespace

from tauon.t_modules.t_extra import StarRecord
from tauon.t_modules.t_main import StarStore, Tauon


def make_track(index: int, filename: str) -> SimpleNamespace:
	return SimpleNamespace(
		index=index, artist="Artist", title="Song", filename=filename, parent_folder_name="Album", lfm_scrobbles=0)


def make_store(*tracks: SimpleNamespace) -> StarStore:
	library = {track.index: track for track in tracks}
	pctl = SimpleNamespace(master_library=library, get_track=library.__getitem__)
	return StarStore(SimpleNamespace(prefs=SimpleNamespace(), after_scan=[]), pctl)


def test_rescan_of_a_file_with_a_rating_keeps_its_love() -> None:
	store = make_store(make_track(1, "a.flac"))
	star = StarRecord(playtime=60, loved=True, loved_timestamp=5)
	# The scan took a rating from the file, making a record before the old one is put back
	store.db[store.key(1)] = StarRecord(rating=8)
	store.merge(1, star)
	assert store.db[store.key(1)] == StarRecord(playtime=60, rating=8, loved=True, loved_timestamp=5)


def test_vacuum_moves_only_the_playtime() -> None:
	store = make_store(make_track(1, "a.flac"), make_track(2, "b.flac"), make_track(3, "c.flac"))
	store.db = {
		store.key(1): StarRecord(playtime=10, rating=6, loved=True),
		store.key(2): StarRecord(playtime=20, loved=True, hated=True),
		store.key(3): StarRecord(playtime=30),
	}
	tauon = SimpleNamespace(pctl=store.pctl, star_store=store, ref_playlist=lambda _ref: [1])
	Tauon.vacuum_playtimes(tauon, SimpleNamespace(track_id=1))
	assert store.db == {
		store.key(1): StarRecord(playtime=60, rating=6, loved=True),
		store.key(2): StarRecord(loved=True, hated=True),
	}


def test_vacuum_leaves_a_track_without_tags_alone() -> None:
	track = make_track(1, "a.flac")
	track.artist = ""
	store = make_store(track)
	store.db[store.key(1)] = StarRecord(playtime=500, rating=4)
	tauon = SimpleNamespace(pctl=store.pctl, star_store=store, ref_playlist=lambda _ref: [1])
	Tauon.vacuum_playtimes(tauon, SimpleNamespace(track_id=1))
	assert store.db == {store.key(1): StarRecord(playtime=500, rating=4)}
