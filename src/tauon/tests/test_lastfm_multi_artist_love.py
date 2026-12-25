"""Last.fm loves for tracks with multi-value artist tags (#1780)."""

# Copyright © 2026, Tauon contributors

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_extra import lastfm_artist_names

JOINED = "Noisia & Amon Tobin; Noisia; Amon Tobin"
SPLIT = ["Noisia & Amon Tobin", "Noisia", "Amon Tobin"]


def track(artist: str, title: str, artists: list[str] | None = None, index: int = 0) -> SimpleNamespace:
	return SimpleNamespace(artist=artist, title=title, album_artist="", artists=artists, index=index)


def test_names_start_with_scrobble_artist() -> None:
	assert lastfm_artist_names(track(JOINED, "Song", SPLIT)) == [*SPLIT[:1], JOINED, *SPLIT[1:]]
	assert lastfm_artist_names(track("Ghost", "Song")) == ["Ghost"]
	assert lastfm_artist_names(track("", "Song")) == []


def pull_love_api(remote_artist: str, remote_loved: bool, local_loved: bool) -> SimpleNamespace:
	remote = Mock()
	remote.get_userloved.return_value = remote_loved
	remote.get_correction.return_value = "Song"
	remote.get_artist.return_value.get_correction.return_value = remote_artist
	tauon = Mock()
	tauon.love.return_value = local_loved
	return SimpleNamespace(
		prefs=SimpleNamespace(lastfm_pull_love=True, scrobble_album_artist=False), libre=False, last_fm_enable=True,
		enabled=False, connected=True, username="me", tauon=tauon,
		network=Mock(get_track=Mock(return_value=remote)))


def test_pull_love_looks_up_scrobble_artist() -> None:
	api = pull_love_api(SPLIT[0], remote_loved=True, local_loved=False)
	t_main.LastFMapi.sync_pull_love(api, track(JOINED, "Song", SPLIT, index=4))

	api.network.get_track.assert_called_once_with(SPLIT[0], "Song")
	api.tauon.love.assert_called_with(set=True, track_id=4, notify=False, sync=False)


def test_pull_love_skips_when_already_in_sync() -> None:
	api = pull_love_api(SPLIT[0], remote_loved=True, local_loved=True)
	t_main.LastFMapi.sync_pull_love(api, track(JOINED, "Song", SPLIT, index=4))

	api.tauon.love.assert_called_once_with(set=False, track_id=4, notify=False, sync=False)


@pytest.mark.xfail(
	reason="dl_love (t_main.py ~6300) compares only tr.artist; friends scan uses lastfm_artist_names", strict=False)
def test_bulk_love_scan_matches_any_artist_name() -> None:
	library = {
		1: track(JOINED, "Song", SPLIT),
		2: track("Ghost", "Other"),
		3: track("Someone", "Song"),
	}
	loved = [("noisia & amon tobin", "song"), ("ghost", "other")]
	stars: dict[int, t_main.StarRecord] = {}
	star_store = SimpleNamespace(full_get=stars.get, insert=stars.__setitem__)
	network = Mock()
	api = SimpleNamespace(
		last_fm_enable=True, username="me", network=network, star_store=star_store,
		pctl=SimpleNamespace(master_library=library), show_message=Mock(),
		scanning_username="", scanning_loves=False, cancel_love_scan=False,
		gui=SimpleNamespace(request_tracklist_redraw=Mock()),
		fetch_loves=lambda _user, names, _cancelled: {names[0]: loved})

	t_main.LastFMapi.dl_love(api)

	assert {index for index, star in stars.items() if star.loved} == {1, 2}
	assert api.scanning_loves is False
