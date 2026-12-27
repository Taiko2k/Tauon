"""Scrobble count scan: paged fetch, library matching and activity progress (#1105)."""

# Copyright © 2026, Tauon contributors

from __future__ import annotations

import builtins
import threading
from types import SimpleNamespace
from unittest.mock import Mock
from xml.dom import minidom

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_activity import collect_activities
from tauon.t_modules.t_extra import apply_scrobble_counts, get_split_artists
from tauon.tests.test_activity import make_tauon


def track(artist: str, title: str, album_artist: str = "", artists: list[str] | None = None, plays: int = 0) -> SimpleNamespace:
	return SimpleNamespace(artist=artist, title=title, album_artist=album_artist, artists=artists, lfm_scrobbles=plays)


def lastfm_names(t: SimpleNamespace) -> list[str]:
	return [t.artist, t.album_artist, *get_split_artists(t)]


def test_matches_artist_split_artist_and_album_artist() -> None:
	solo = track("Ghost", "Song")
	feat = track("Ghost, Other", "song")
	compilation = track("Someone", "SONG", album_artist="Ghost")
	other = track("Ghost", "Different", plays=7)
	counts = {("ghost", "song"): 3, ("other", "song"): 2}

	assert apply_scrobble_counts([solo, feat, compilation, other], counts, lastfm_names) == 3
	assert solo.lfm_scrobbles == 3
	# Each distinct artist name adds once
	assert feat.lfm_scrobbles == 5
	assert compilation.lfm_scrobbles == 3
	# No match keeps the old count
	assert other.lfm_scrobbles == 7


def test_name_repeated_across_fields_counts_once() -> None:
	t = track("Ghost", "Song", album_artist="ghost", artists=["Ghost"])
	apply_scrobble_counts([t], {("ghost", "song"): 4}, lastfm_names)
	assert t.lfm_scrobbles == 4


def page_xml(page: int, pages: int, total: int, plays: list[tuple[str, str]], now_playing: bool = False) -> minidom.Document:
	nodes = "".join(f"<track><artist>{a}</artist><name>{n}</name></track>" for a, n in plays)
	if now_playing:
		nodes = '<track nowplaying="true"><artist>Live</artist><name>Now</name></track>' + nodes
	return minidom.parseString(  # noqa: S318
		f'<lfm status="ok"><recenttracks page="{page}" totalPages="{pages}" total="{total}">{nodes}</recenttracks></lfm>')


def make_api(monkeypatch: pytest.MonkeyPatch) -> t_main.LastFMapi:
	monkeypatch.setattr(t_main.LastFMapi, "SCROBBLE_REQUEST_GAP", 0)
	gui = SimpleNamespace(request_frame=Mock(), request_tracklist_redraw=Mock())
	tauon = SimpleNamespace(bag=SimpleNamespace(last_fm_enable=True), gui=gui, prefs=SimpleNamespace(scrobble_album_artist=False, scrobble_strip_remastered=False), show_message=Mock())
	return t_main.LastFMapi(tauon, SimpleNamespace(star_store=None))


def test_fetch_reads_every_page_with_pinned_end(monkeypatch: pytest.MonkeyPatch) -> None:
	api = make_api(monkeypatch)
	pages = {
		1: [("Ghost", "Song"), ("Ghost", "Song")],
		2: [("ghost", "SONG"), ("B", "x")],
		3: [("B", "x")],
	}
	seen: list[dict[str, str]] = []
	lock = threading.Lock()

	def request(method: str, _cacheable: bool, params: dict[str, str]) -> minidom.Document:
		assert method == "user.getRecentTracks"
		with lock:
			seen.append(params)
		page = int(params["page"])
		return page_xml(page, 3, 5, pages[page], now_playing=page == 1)

	user = SimpleNamespace(get_name=lambda: "me", _request=request)
	counts = api.fetch_scrobble_counts(user)

	assert counts == {("ghost", "song"): 3, ("b", "x"): 2}
	assert api.scrobble_scan_total == 5
	assert api.scrobble_scan_done == 5
	assert sorted(int(p["page"]) for p in seen) == [1, 2, 3]
	assert {p["limit"] for p in seen} == {"200"}
	assert len({p["to"] for p in seen}) == 1


def test_fetch_retries_then_cancel_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
	api = make_api(monkeypatch)
	monkeypatch.setattr(t_main.time, "sleep", lambda _s: None)
	calls = {"n": 0}

	def request(_method: str, _cacheable: bool, params: dict[str, str]) -> minidom.Document:
		calls["n"] += 1
		if calls["n"] == 1:
			raise t_main.pylast.NetworkError(None, "blip")
		api.cancel_scrobble_scan = True
		return page_xml(int(params["page"]), 50, 10000, [("a", "b")])

	user = SimpleNamespace(get_name=lambda: "me", _request=request)
	assert api.fetch_scrobble_counts(user) is None
	# Cancelling stops the remaining pages from being requested
	assert calls["n"] < 10


@pytest.fixture
def activity_tauon(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	monkeypatch.setattr(builtins, "_", lambda text: text, raising=False)
	tauon = make_tauon()
	tauon.lastfm = SimpleNamespace(
		scanning_friends=False, scanning_loves=False, scanning_scrobbles=True, scanning_username="",
		scrobble_scan_done=0, scrobble_scan_total=0, scrobble_scan_matching=False, cancel_scrobble_scan=False)
	return tauon


def test_activity_shows_scrobble_progress(activity_tauon: SimpleNamespace) -> None:
	lastfm = activity_tauon.lastfm
	row = next(r for r in collect_activities(activity_tauon) if r.key == "scrobbles")
	# Cancellable before the first page arrives
	assert (row.detail, row.progress, row.cancel) == ("", None, True)

	lastfm.scrobble_scan_total = 400
	lastfm.scrobble_scan_done = 100
	row = next(r for r in collect_activities(activity_tauon) if r.key == "scrobbles")
	assert (row.detail, row.progress, row.cancel) == ("100 / 400 scrobbles", 0.25, True)

	activity_tauon.top_panel.activity.cancel("scrobbles")
	assert lastfm.cancel_scrobble_scan
	row = next(r for r in collect_activities(activity_tauon) if r.key == "scrobbles")
	assert row.title == "Stopping scrobble scan…"
	assert not row.cancel

	lastfm.cancel_scrobble_scan = False
	lastfm.scrobble_scan_matching = True
	row = next(r for r in collect_activities(activity_tauon) if r.key == "scrobbles")
	assert (row.detail, row.progress, row.cancel) == ("Matching to library…", None, False)


def friends_xml(names: list[str]) -> minidom.Document:
	users = "".join(f"<user><name>{n}</name><realname>x</realname></user>" for n in names)
	return minidom.parseString(  # noqa: S318
		f'<lfm status="ok"><friends page="1" totalPages="1" total="{len(names)}">{users}</friends></lfm>')


def loved_xml(page: int, pages: int, loves: list[tuple[str, str]]) -> minidom.Document:
	tracks = "".join(
		f"<track><name>{t}</name><date>1</date><artist><name>{a}</name><mbid/></artist></track>" for a, t in loves)
	return minidom.parseString(  # noqa: S318
		f'<lfm status="ok"><lovedtracks page="{page}" totalPages="{pages}">{tracks}</lovedtracks></lfm>')


def test_friend_loves_pages_every_friend(monkeypatch: pytest.MonkeyPatch) -> None:
	api = make_api(monkeypatch)
	loved = {
		"amy": {1: [("Ghost", "Song")], 2: [("B", "X")]},
		"bob": {1: [("ghost", "SONG")]},
		"cat": {1: []},
	}
	seen: list[tuple[str, dict[str, str]]] = []
	lock = threading.Lock()

	def request(method: str, _cacheable: bool, params: dict[str, str]) -> minidom.Document:
		with lock:
			seen.append((method, params))
		if method == "user.getFriends":
			return friends_xml(list(loved))
		pages = loved[params["user"]]
		return loved_xml(int(params["page"]), len(pages), pages[int(params["page"])])

	result = api.fetch_friend_loves(SimpleNamespace(_request=request), "me")
	assert result == {"amy": [("ghost", "song"), ("b", "x")], "bob": [("ghost", "song")], "cat": []}
	assert (api.friend_scan_done, api.friend_scan_total) == (3, 3)
	assert {p["limit"] for m, p in seen if m == "user.getFriends"} == {"500"}
	assert {p["limit"] for m, p in seen if m == "user.getLovedTracks"} == {"1000"}


def test_friend_loves_cancel_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
	api = make_api(monkeypatch)
	calls = {"n": 0}

	def request(method: str, _cacheable: bool, _params: dict[str, str]) -> minidom.Document:
		calls["n"] += 1
		if method == "user.getFriends":
			return friends_xml([f"f{i}" for i in range(40)])
		api.cancel_friend_scan = True
		return loved_xml(1, 1, [("a", "b")])

	assert api.fetch_friend_loves(SimpleNamespace(_request=request), "me") is None
	assert calls["n"] < 10


def test_activity_shows_friend_progress(activity_tauon: SimpleNamespace) -> None:
	lastfm = activity_tauon.lastfm
	lastfm.scanning_scrobbles = False
	lastfm.scanning_friends = True
	lastfm.friend_scan_done = 0
	lastfm.friend_scan_total = 0
	lastfm.cancel_friend_scan = False
	row = next(r for r in collect_activities(activity_tauon) if r.key == "friends")
	assert (row.detail, row.progress, row.cancel) == ("", None, True)

	lastfm.friend_scan_total = 8
	lastfm.friend_scan_done = 2
	lastfm.scanning_username = "amy"
	row = next(r for r in collect_activities(activity_tauon) if r.key == "friends")
	assert (row.detail, row.progress) == ("2 / 8 friends  ·  amy", 0.25)

	activity_tauon.top_panel.activity.cancel("friends")
	assert lastfm.cancel_friend_scan
	row = next(r for r in collect_activities(activity_tauon) if r.key == "friends")
	assert (row.title, row.cancel) == ("Stopping friend loves scan…", False)


def test_own_loves_fetch_counts_progress(monkeypatch: pytest.MonkeyPatch) -> None:
	api = make_api(monkeypatch)
	pages = {1: [("Ghost", "Song")], 2: [("B", "X")], 3: [("C", "Y")]}

	def request(_method: str, _cacheable: bool, params: dict[str, str]) -> minidom.Document:
		page = int(params["page"])
		doc = loved_xml(page, 3, pages[page])
		doc.getElementsByTagName("lovedtracks")[0].setAttribute("total", "3")
		return doc

	result = api.fetch_loves(SimpleNamespace(_request=request), ["me"], lambda: False)
	assert sorted(result["me"]) == [("b", "x"), ("c", "y"), ("ghost", "song")]
	assert (api.love_scan_done, api.love_scan_total) == (3, 3)


def test_dl_love_marks_matches_and_cancel_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
	api = make_api(monkeypatch)
	monkeypatch.setattr(t_main.LastFMapi, "last_fm_enable", True, raising=False)
	monkeypatch.setattr(t_main.LastFMapi, "username", "me", raising=False)
	stars: dict[int, t_main.StarRecord] = {}
	api.star_store = SimpleNamespace(full_get=stars.get, insert=stars.__setitem__)
	api.pctl.master_library = {1: track("Ghost", "Song"), 2: track("Other", "Song")}
	api.network = SimpleNamespace(get_user=lambda _name: SimpleNamespace(
		_request=lambda _m, _c, _params: loved_xml(1, 1, [("GHOST", "song")])))

	api.dl_love()
	assert stars[1].loved
	assert 2 not in stars
	assert not api.scanning_loves

	stars.clear()
	api.network = SimpleNamespace(get_user=lambda _name: SimpleNamespace(
		_request=lambda _m, _c, _params: (setattr(api, "cancel_love_scan", True), loved_xml(1, 1, [("ghost", "song")]))[1]))
	api.dl_love()
	assert stars == {}
	api.tauon.show_message.assert_called_with("Loved tracks scan cancelled")


def test_activity_shows_own_love_progress(activity_tauon: SimpleNamespace) -> None:
	lastfm = activity_tauon.lastfm
	lastfm.scanning_scrobbles = False
	lastfm.scanning_loves = True
	lastfm.love_scan_done = 500
	lastfm.love_scan_total = 2000
	lastfm.cancel_love_scan = False
	row = next(r for r in collect_activities(activity_tauon) if r.key == "lastfm")
	assert (row.detail, row.progress, row.cancel) == ("500 / 2000 loved tracks", 0.25, True)
	activity_tauon.top_panel.activity.cancel("lastfm")
	assert lastfm.cancel_love_scan


def test_plays_scrobbled_without_remastered_count_when_stripping() -> None:
	counts = {("ghost", "song"): 3, ("ghost", "song (remastered)"): 2}
	t = track("Ghost", "Song (Remastered)")
	apply_scrobble_counts([t], counts, lastfm_names)
	assert t.lfm_scrobbles == 2
	apply_scrobble_counts([t], counts, lastfm_names, strip=True)
	assert t.lfm_scrobbles == 5
