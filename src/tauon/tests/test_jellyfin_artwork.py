# Copyright © 2026, Tauon contributors

from __future__ import annotations

import builtins
import io
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import requests

from tauon.t_modules.t_jellyfin import LOGIN_RETRY_S, Jellyfin
from tauon.t_modules.t_main import AlbumArt
from tauon.t_modules.t_net_art import NetArtFetcher

if TYPE_CHECKING:
	from collections.abc import Callable
	from pathlib import Path
	from typing import Any

builtins.__dict__.setdefault("_", lambda text: text)


class FakeResponse:
	def __init__(self, status_code: int = 200, content: bytes = b"", text: str = "", payload: object = None) -> None:
		self.status_code = status_code
		self.content = content
		self.text = text
		self.payload = payload
		self.closed = False

	def iter_content(self, chunk_size: int = 1) -> Any:
		for i in range(0, len(self.content), chunk_size):
			yield self.content[i:i + chunk_size]

	def json(self) -> object:
		return self.payload

	def close(self) -> None:
		self.closed = True


class FakeTrack:
	def __init__(self) -> None:
		self.art_url_key = ""
		self.fullpath = ""


def _item(item_id: str, **metadata: object) -> dict[str, Any]:
	return {
		"Id": item_id,
		"Type": "Audio",
		"Name": item_id,
		"Album": "Album",
		"AlbumId": "album",
		"AlbumPrimaryImageTag": "album-image",
		"DateCreated": "2026-01-01T00:00:00.000Z",
		"MediaSources": [{"Path": f"/music/Album/{item_id}.flac", "Size": 100, "MediaStreams": []}],
		**metadata,
	}


def _service(monkeypatch: pytest.MonkeyPatch, items: list[dict[str, Any]]) -> Jellyfin:
	library: dict[int, FakeTrack] = {}
	tauon = SimpleNamespace(
		gui=SimpleNamespace(request_frame=lambda: None),
		pctl=SimpleNamespace(master_library=library, master_count=1, get_track=library.__getitem__),
		prefs=SimpleNamespace(jelly_server_url="https://jellyfin.example/"),
		show_message=lambda *_args, **_kwargs: None,
		wake=lambda: None,
		sort_track_2=lambda *_args: None,
		TrackClass=FakeTrack,
		star_store=SimpleNamespace(key=lambda i: i, full_get=lambda _index: None),
		album_art_gen=SimpleNamespace(source_cache={}),
		server_sync=SimpleNamespace(known_loves={}, note_loves=lambda *_args: None, pending=lambda *_args: set()),
		t_title="Tauon",
		device="Test",
		t_version="test",
	)
	service = Jellyfin(tauon)
	service.connected = True
	service.accessToken = "test-token"
	service.userId = "user"

	def get(url: str, *, params: dict[str, Any], **_kwargs: object) -> SimpleNamespace:
		assert url == "https://jellyfin.example/Items"
		# Model Jellyfin's suppression of item image tags when images are disabled.
		page = [dict(item) for item in items]
		if not params.get("enableImages", True):
			for item in page:
				item.pop("ImageTags", None)
		return SimpleNamespace(status_code=200, json=lambda: {"Items": page, "TotalRecordCount": len(page)})

	monkeypatch.setattr("tauon.t_modules.t_jellyfin.requests.get", get)
	return service


@pytest.mark.parametrize(
	("metadata", "expected_key"),
	[
		({"ImageTags": {"Primary": "song-image"}}, "song"),
		({"ImageTags": {"Primary": "song-image"}, "AlbumPrimaryImageTag": None}, "song"),
		(
			{
				"MediaSources": [
					{"Path": "/music/Album/song.flac", "Size": 100, "MediaStreams": [{"Type": "EmbeddedImage"}]}
				]
			},
			"song",
		),
		({}, "album"),
		({"ImageTags": {"Backdrop": "backdrop-image"}}, "album"),
		({"ImageTags": None}, "album"),
		({"AlbumPrimaryImageTag": None}, None),
	],
)
def test_import_prefers_song_art_with_album_fallback(
	monkeypatch: pytest.MonkeyPatch,
	metadata: dict[str, Any],
	expected_key: str | None,
) -> None:
	service = _service(monkeypatch, [_item("song", **metadata)])
	playlist = service.ingest_library(return_list=True)
	assert len(playlist) == 1
	assert service.pctl.master_library[playlist[0]].art_url_key == expected_key


def test_songs_in_one_album_fetch_their_own_covers(monkeypatch: pytest.MonkeyPatch) -> None:
	service = _service(
		monkeypatch,
		[
			_item("one", ImageTags={"Primary": "one-image"}),
			_item("two", ImageTags={"Primary": "two-image"}),
		],
	)
	playlist = service.ingest_library(return_list=True)
	tracks = [service.pctl.master_library[index] for index in playlist]
	assert [track.album for track in tracks] == ["Album", "Album"]
	assert [track.art_url_key for track in tracks] == ["one", "two"]

	def get(url: str, *, headers: dict[str, str], timeout: int, **_kwargs: object) -> FakeResponse:
		assert timeout == 10
		assert headers["Authorization"].endswith("Token=test-token")
		assert url in {
			"https://jellyfin.example/Items/one/Images/Primary",
			"https://jellyfin.example/Items/two/Images/Primary",
		}
		return FakeResponse(200, content=url.encode())

	monkeypatch.setattr("tauon.t_modules.t_jellyfin.requests.get", get)
	covers = [service.get_cover(track) for track in tracks]
	assert covers[0].getvalue() != covers[1].getvalue()
	for cover in covers:
		cover.close()


def test_reimport_updates_existing_track_and_cached_source(monkeypatch: pytest.MonkeyPatch) -> None:
	items = [_item("song")]
	service = _service(monkeypatch, items)
	playlist = service.ingest_library(return_list=True)
	track = service.pctl.master_library[playlist[0]]
	cache = service.tauon.album_art_gen.source_cache
	cache[track.index] = [(2, "album")]
	cache[99] = [(2, "unrelated")]

	items[0]["ImageTags"] = {"Primary": "song-image"}
	assert service.ingest_library(return_list=True) == playlist
	assert len(service.pctl.master_library) == 1
	assert service.pctl.master_library[track.index] is track
	assert track.art_url_key == "song"
	assert cache == {99: [(2, "unrelated")]}

	cache[track.index] = [(2, "song")]
	del items[0]["ImageTags"]
	service.ingest_library(return_list=True)
	assert track.art_url_key == "album"
	assert track.index not in cache


def _cover_server(monkeypatch: pytest.MonkeyPatch, images: set[str], album_tag: str | None) -> list[str]:
	"""Serve covers for the item ids in images, and an album lookup for the song."""
	requested: list[str] = []

	def get(url: str, *, params: dict[str, Any] | None = None, **_kwargs: object) -> SimpleNamespace:
		requested.append(url)
		if url == "https://jellyfin.example/Items":
			assert params is not None
			assert params["ids"] == "song"
			item = {"Id": "song", "AlbumId": "album", "AlbumPrimaryImageTag": album_tag}
			return SimpleNamespace(status_code=200, json=lambda: {"Items": [item]})
		item_id = url.removeprefix("https://jellyfin.example/Items/").removesuffix("/Images/Primary")
		if item_id in images:
			return FakeResponse(200, content=item_id.encode())
		return FakeResponse(404, text="Not found")

	monkeypatch.setattr("tauon.t_modules.t_jellyfin.requests.get", get)
	return requested


def _embedded_only_track(monkeypatch: pytest.MonkeyPatch) -> tuple[Jellyfin, FakeTrack]:
	streams = [{"Type": "EmbeddedImage"}]
	service = _service(
		monkeypatch,
		[_item("song", MediaSources=[{"Path": "/music/Album/song.flac", "Size": 100, "MediaStreams": streams}])],
	)
	playlist = service.ingest_library(return_list=True)
	track = service.pctl.master_library[playlist[0]]
	assert track.art_url_key == "song"
	return service, track


def test_unextracted_embedded_art_falls_back_to_album_cover(monkeypatch: pytest.MonkeyPatch) -> None:
	service, track = _embedded_only_track(monkeypatch)
	_cover_server(monkeypatch, {"album"}, "album-image")
	cover = service.get_cover(track)
	assert cover is not None
	assert cover.getvalue() == b"album"


def test_no_fallback_when_album_has_no_cover(monkeypatch: pytest.MonkeyPatch) -> None:
	service, track = _embedded_only_track(monkeypatch)
	requested = _cover_server(monkeypatch, {"album"}, None)
	assert service.get_cover(track) is None
	assert "https://jellyfin.example/Items/album/Images/Primary" not in requested


def test_failed_album_cover_is_not_looked_up_again(monkeypatch: pytest.MonkeyPatch) -> None:
	service = _service(monkeypatch, [_item("song")])
	track = service.pctl.master_library[service.ingest_library(return_list=True)[0]]
	assert track.art_url_key == "album"
	requested = _cover_server(monkeypatch, set(), "album-image")
	assert service.get_cover(track) is None
	assert requested == ["https://jellyfin.example/Items/album/Images/Primary"]


def make_offline_jellyfin(monkeypatch: pytest.MonkeyPatch) -> tuple[Jellyfin, list[tuple[object, ...]], list[tuple[object, ...]]]:
	service = Jellyfin.__new__(Jellyfin)
	service.connected, service.accessToken, service.userId, service.cancel_scan = False, None, None, False
	service.login_failed_at = 0.0
	service.prefs = SimpleNamespace(jelly_server_url="http://jf.example:8096", jelly_username="a", jelly_password="b")  # noqa: S106
	service.tauon = SimpleNamespace(t_title="Tauon", device="Test", t_version="test", t_agent="T", wake=lambda: None)
	messages: list[tuple[object, ...]] = []
	service.show_message = lambda *args, **_kwargs: messages.append(args)
	posts: list[tuple[object, ...]] = []

	def post(*args: object, **_kwargs: object) -> None:
		posts.append(args)
		raise requests.ConnectionError("unreachable")

	def get(*_args: object, **_kwargs: object) -> None:
		raise AssertionError

	monkeypatch.setattr("tauon.t_modules.t_jellyfin.requests.post", post)
	monkeypatch.setattr("tauon.t_modules.t_jellyfin.requests.get", get)
	return service, posts, messages


def jelly_track(key: str = "x") -> SimpleNamespace:
	return SimpleNamespace(art_url_key=key, url_key=key, file_ext="JELY")


def test_jellyfin_cover_of_an_unreachable_server_shows_no_message(monkeypatch: pytest.MonkeyPatch) -> None:
	service, _posts, messages = make_offline_jellyfin(monkeypatch)
	assert service.get_cover(jelly_track("x")) is None
	assert messages == []


def test_jellyfin_covers_of_an_unreachable_server_log_in_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
	service, posts, _messages = make_offline_jellyfin(monkeypatch)
	for i in range(5):
		assert service.get_cover(jelly_track(f"k{i}")) is None
	assert len(posts) == 1


def test_jellyfin_lyrics_of_an_unreachable_server_show_no_message(monkeypatch: pytest.MonkeyPatch) -> None:
	service, _posts, messages = make_offline_jellyfin(monkeypatch)
	assert service.get_lyrics(jelly_track("x")) == ("", "")
	assert messages == []


def test_jellyfin_tries_to_log_in_again_once_the_hold_off_has_passed(monkeypatch: pytest.MonkeyPatch) -> None:
	service, posts, _messages = make_offline_jellyfin(monkeypatch)
	service.get_cover(jelly_track("a"))
	service.get_cover(jelly_track("b"))
	assert len(posts) == 1
	service.login_failed_at -= LOGIN_RETRY_S + 1
	service.get_cover(jelly_track("c"))
	assert len(posts) == 2


def test_jellyfin_login_by_the_user_is_not_held_off(monkeypatch: pytest.MonkeyPatch) -> None:
	service, posts, messages = make_offline_jellyfin(monkeypatch)
	service.get_cover(jelly_track("a"))
	assert len(posts) == 1
	service.test()
	assert len(posts) == 2
	assert messages  # the user is told why


def make_art(tmp_path: Path, **covers: Callable[..., io.BytesIO | None]) -> AlbumArt:
	art = AlbumArt.__new__(AlbumArt)
	art.tauon = SimpleNamespace(
		n_cache_directory=str(tmp_path),
		subsonic=SimpleNamespace(get_cover=covers.get("subsonic")),
		jellyfin=SimpleNamespace(get_cover=covers.get("jellyfin")),
	)
	art.pctl = SimpleNamespace(radio_image_bin=None)
	art.net_art = NetArtFetcher(str(tmp_path), art.download_net_art)
	return art


def net_track(key: str, ext: str) -> SimpleNamespace:
	return SimpleNamespace(art_url_key=key, file_ext=ext)


def test_art_of_an_unreachable_server_is_tried_once_for_many_albums(tmp_path: Path) -> None:
	calls: list[str] = []

	def get_cover(track: SimpleNamespace, _cancelled: object = None) -> None:
		calls.append(track.art_url_key)
		raise requests.ConnectTimeout("timed out")  # noqa: TRY003

	art = make_art(tmp_path, subsonic=get_cover)
	for i in range(4):
		assert art.get_source_raw(0, 0, net_track(f"album{i}", "SUB"), subsource=(2, "x")) is None
	assert calls == ["album0"]


def test_art_missing_on_a_reachable_server_does_not_stop_the_next_album(tmp_path: Path) -> None:
	calls: list[str] = []

	def get_cover(track: SimpleNamespace, _cancelled: object = None) -> io.BytesIO | None:
		calls.append(track.art_url_key)
		return None if track.art_url_key == "bare" else io.BytesIO(b"image")

	art = make_art(tmp_path, subsonic=get_cover)
	assert art.get_source_raw(0, 0, net_track("bare", "SUB"), subsource=(2, "x")) is None
	assert art.get_source_raw(0, 0, net_track("next", "SUB"), subsource=(2, "x")).read() == b"image"
	assert calls == ["bare", "next"]


def test_art_of_one_server_is_not_held_off_by_another_being_unreachable(tmp_path: Path) -> None:
	def sub_cover(_track: SimpleNamespace, _cancelled: object = None) -> None:
		raise requests.ConnectionError("down")

	art = make_art(tmp_path, subsonic=sub_cover, jellyfin=lambda _track, _cancelled=None: io.BytesIO(b"image"))
	assert art.get_source_raw(0, 0, net_track("s", "SUB"), subsource=(2, "x")) is None
	assert art.get_source_raw(0, 0, net_track("j", "JELY"), subsource=(2, "x")).read() == b"image"
