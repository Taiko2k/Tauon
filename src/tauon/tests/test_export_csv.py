# Copyright © 2026, Tauon contributors
"""CSV exports of the database and a playlist's albums."""

import csv
from types import SimpleNamespace

import pytest

from tauon.t_modules.t_main import Tauon, TrackClass


def make_tauon(tmp_path, title, track):
	tauon = Tauon.__new__(Tauon)
	tauon.user_directory = tmp_path
	tauon.pctl = SimpleNamespace(
		master_library={0: track},
		multi_playlist=[SimpleNamespace(title=title, playlist_ids=[0], uuid_int=77)],
		get_track=lambda _index: track)
	tauon.star_store = SimpleNamespace(get=lambda _index: 0, get_by_object=lambda _track: 0)
	tauon.album_star_store = SimpleNamespace(get_rating=lambda _track: 0)
	tauon.show_message = lambda *_args, **_kwargs: None
	return tauon


@pytest.mark.parametrize(("title", "filename"), [
	("Jazz", "Jazz.csv"),
	("Artist: AC/DC", "Artist ACDC.csv"),
	("???", "77.csv"),
])
def test_albums_export_name_is_filename_safe(tmp_path, title, filename):
	track = TrackClass()
	track.album = "Back in Black"
	make_tauon(tmp_path, title, track).export_playlist_albums(0)
	assert [path.name for path in tmp_path.iterdir()] == [filename]
	with (tmp_path / filename).open(encoding="utf-8", newline="") as f:
		assert next(csv.DictReader(f))["Album name"] == "Back in Black"
