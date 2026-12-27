"""Last.fm loves for tracks with multi-value artist tags (#1780)."""

# Copyright © 2026, Tauon contributors

from __future__ import annotations

from types import MethodType, SimpleNamespace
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
	api = SimpleNamespace(
		prefs=SimpleNamespace(lastfm_pull_love=True, scrobble_album_artist=False, scrobble_strip_remastered=False), libre=False, last_fm_enable=True,
		enabled=False, connected=True, username="me", tauon=tauon,
		network=Mock(get_track=Mock(return_value=remote)))
	api.loved_under_other_name = MethodType(t_main.LastFMapi.loved_under_other_name, api)
	return api


def test_pull_love_looks_up_scrobble_artist() -> None:
	api = pull_love_api(SPLIT[0], remote_loved=True, local_loved=False)
	t_main.LastFMapi.sync_pull_love(api, track(JOINED, "Song", SPLIT, index=4))

	api.network.get_track.assert_called_once_with(SPLIT[0], "Song")
	api.tauon.love.assert_called_with(set=True, track_id=4, notify=False, sync=False)


def test_pull_love_skips_when_already_in_sync() -> None:
	api = pull_love_api(SPLIT[0], remote_loved=True, local_loved=True)
	t_main.LastFMapi.sync_pull_love(api, track(JOINED, "Song", SPLIT, index=4))

	api.tauon.love.assert_called_once_with(set=False, track_id=4, notify=False, sync=False)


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
		prefs=SimpleNamespace(scrobble_album_artist=False, scrobble_strip_remastered=False),
		last_fm_enable=True, username="me", network=network, star_store=star_store,
		pctl=SimpleNamespace(master_library=library), show_message=Mock(),
		scanning_username="", scanning_loves=False, cancel_love_scan=False,
		gui=SimpleNamespace(request_tracklist_redraw=Mock()),
		fetch_loves=lambda _user, names, _cancelled: {names[0]: loved})

	t_main.LastFMapi.dl_love(api)

	assert {index for index, star in stars.items() if star.loved} == {1, 2}
	assert api.scanning_loves is False


def remote_loves(
	api: SimpleNamespace, loved: set[tuple[str, str]], missing: tuple[str, str] | None = None, status: str = "6") -> None:
	"""Answer lookups from a set of loved (artist, title)."""
	def get_track(artist: str, title: str) -> Mock:
		remote = Mock()
		remote.get_userloved.return_value = (artist, title) in loved
		if (artist, title) == missing:
			remote.get_userloved.side_effect = FakeWSError(status)
		remote.get_correction.return_value = title
		remote.get_artist.return_value.get_correction.return_value = artist
		return remote
	api.network.get_track.side_effect = get_track


class FakeWSError(Exception):
	def __init__(self, status: str) -> None:
		self.status = status


def pull(api: SimpleNamespace, title: str = "Song") -> bool:
	"""Pull a loved "A & B" track on an album by "A"; whether its heart was flipped."""
	tr = track("A & B", title, index=4)
	tr.album_artist = "A"
	t_main.LastFMapi.sync_pull_love(api, tr)
	return any(call.kwargs["set"] for call in api.tauon.love.call_args_list)


def test_a_love_under_the_old_scrobble_name_keeps_the_heart() -> None:
	api = pull_love_api("A & B", remote_loved=False, local_loved=True)
	remote_loves(api, {("A", "Song")})
	assert not pull(api)


def test_a_love_under_the_full_title_keeps_the_heart() -> None:
	api = pull_love_api("A & B", remote_loved=False, local_loved=True)
	api.prefs.scrobble_strip_remastered = True
	remote_loves(api, {("A & B", "Song (Remastered)")})
	assert not pull(api, "Song (Remastered)")


def test_a_track_loved_under_no_name_loses_the_heart(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_main.pylast, "WSError", FakeWSError)
	api = pull_love_api("A & B", remote_loved=False, local_loved=True)
	remote_loves(api, set(), missing=("A", "Song"))
	assert pull(api)


def test_a_failed_lookup_keeps_the_heart(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_main.pylast, "WSError", FakeWSError)
	api = pull_love_api("A & B", remote_loved=False, local_loved=True)
	remote_loves(api, set(), missing=("A", "Song"), status="11")
	assert not pull(api)


def test_an_old_name_never_adds_a_heart() -> None:
	api = pull_love_api("A & B", remote_loved=False, local_loved=False)
	remote_loves(api, {("A", "Song")})
	assert not pull(api)
	api.network.get_track.assert_called_once_with("A & B", "Song")
