"""Which artist a track is scrobbled under (#2503)."""

# Copyright © 2026, Tauon contributors

from __future__ import annotations

from pathlib import Path

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_extra import get_scrobble_artist
from tauon.t_modules.t_scrobble_queue import LASTFM, LISTENBRAINZ, MALOJA
from tauon.tests.test_scrobble_queue import make_prefs, make_scrobbler
from tauon.tests.test_scrobble_radios import make_bag


def make_track(artist: str, album_artist: str = "", artists: list[str] | None = None) -> t_main.TrackClass:
	track = t_main.TrackClass()
	track.title = "Song"
	track.artist = artist
	track.album_artist = album_artist
	if artists:
		track.artists = artists
	return track


@pytest.mark.parametrize(("artist", "album_artist", "artists", "default", "preferred"), [
	("A & B", "A", None, "A & B", "A"),
	("A feat. B", "A", None, "A feat. B", "A"),
	("A & B", "Various Artists", None, "A & B", "A & B"),
	("B", "A", None, "B", "B"),
	("A & B", "", None, "A & B", "A & B"),
	("", "A", None, "A", "A"),
	("A; B", "C", ["A", "B"], "A", "A"),
])
def test_scrobble_artist(
	artist: str, album_artist: str, artists: list[str] | None, default: str, preferred: str) -> None:
	track = make_track(artist, album_artist, artists)
	assert get_scrobble_artist(track, prefer_album_artist=False) == default
	assert get_scrobble_artist(track, prefer_album_artist=True) == preferred


@pytest.mark.parametrize(("prefer", "expected"), [(False, "A & B"), (True, "A")])
def test_queued_scrobbles_follow_the_setting(tmp_path: Path, prefer: bool, expected: str) -> None:
	prefs = make_prefs(tmp_path)
	prefs.scrobble_album_artist = prefer
	scrobbler = make_scrobbler(tmp_path, prefs)
	for service in (LASTFM, LISTENBRAINZ, MALOJA):
		scrobbler.enqueue(make_track("A & B", "A"), service, 1000)
	# Maloja splits artists itself, so it always gets the full credit
	assert {item.service: item.artist for item in scrobbler.queue} == {
		LASTFM: expected, LISTENBRAINZ: expected, MALOJA: "A & B"}


def test_setting_is_off_by_default_and_survives_restart(tmp_path: Path) -> None:
	bag = make_bag(tmp_path)
	t_main.load_prefs(bag)
	assert bag.prefs.scrobble_album_artist is False
	bag.prefs.scrobble_album_artist = True
	t_main.save_prefs(bag)

	restarted = make_bag(tmp_path)
	t_main.load_prefs(restarted)
	assert restarted.prefs.scrobble_album_artist is True
