# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import builtins
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from tauon.t_modules import t_subsonic
from tauon.t_modules.t_subsonic import SubsonicService

if TYPE_CHECKING:
	from collections.abc import Callable, Iterator

# Servers such as Funkwhale don't implement the folder browsing endpoints, as a folder hierarchy
# doesn't match how they store music, so the scan falls back to walking albums by tag. These cover
# that fallback against Funkwhale shaped responses. https://github.com/Taiko2k/Tauon/issues/2336

N_ALBUMS = 501 # More than one 500 item page, so offset paging actually runs
THROTTLED_ALBUM = 3


class FakeTrack:
	def __init__(self) -> None:
		self.index = 0
		self.title = self.artist = self.album = self.album_artist = ""
		self.track_number = self.disc_number = self.date = ""
		self.length = 0
		self.genre = ""
		self.genres: list[str] | None = None
		self.file_ext = ""
		self.fullpath = self.parent_folder_path = self.parent_folder_name = ""
		self.url_key: str | None = None
		self.art_url_key: str | None = None
		self.subsonic_folder_id: str | None = None
		self.is_network = False
		self.private = False


class FakeStarStore:
	def key(self, index: int) -> int:
		return index

	def __init__(self) -> None:
		self.ratings: dict[int, int] = {}
		self.records: dict[int, object] = {}

	def get_rating(self, index: int) -> int:
		return self.ratings.get(index, 0)

	def set_rating(self, index: int, value: int) -> None:
		self.ratings[index] = value

	def full_get(self, index: int) -> object:
		return self.records.get(index)

	def insert(self, index: int, record: object) -> None:
		self.records[index] = record


def _song(album_index: int, number: int) -> dict[str, Any]:
	"""One song as Funkwhale's getAlbum serializes it, synthetic path and all"""
	return {
		"id": f"t{album_index}-{number}", "isDir": "false", "title": f"Song {number}",
		"album": f"Album {album_index}", "artist": f"Track Artist {album_index}",
		"track": number, "discNumber": 2, "suffix": "ogg",
		"path": f"Artist_{album_index}/Album_{album_index}/{number} - Song {number}.ogg",
		"duration": 180 + number, "albumId": album_index, "coverArt": f"al-{album_index}",
		"year": 2001,
	}


def _make_server() -> tuple[Callable[..., Any], Callable[..., Any], dict[str, int]]:
	"""Stand in for a server that has no getMusicDirectory and throttles one album once"""
	calls = {"getAlbumList2": 0, "getAlbum": 0, "probe": 0}
	throttled: set[int] = set()

	def request_json(point: str, p: dict[str, Any] | None = None) -> tuple[int, dict[str, Any] | None]:
		p = p or {}
		if point == "getMusicDirectory":
			calls["probe"] += 1
			return 404, None # Funkwhale doesn't route this at all
		if point == "getAlbumList2":
			calls["getAlbumList2"] += 1
			offset, size = int(p["offset"]), int(p["size"])
			page = [{"id": i, "name": f"Album {i}"} for i in range(offset, min(offset + size, N_ALBUMS))]
			return 200, {"subsonic-response": {"status": "ok", "albumList2": {"album": page}}}
		if point == "getAlbum":
			calls["getAlbum"] += 1
			index = int(p["id"])
			if index == THROTTLED_ALBUM and index not in throttled:
				throttled.add(index)
				return 429, {"detail": "Request was throttled. Expected available in 1 second."}
			return 200, {"subsonic-response": {"status": "ok", "album": {
				"id": index, "name": f"Album {index}", "artist": f"Album Artist {index}",
				"genre": "Rock", "genres": [{"name": "Rock"}, {"name": "Pop"}],
				"song": [_song(index, 1), _song(index, 2)],
			}}}
		raise AssertionError(point)

	def r(point: str, _p: dict[str, Any] | None = None, **_kwargs: object) -> dict[str, Any]:
		if point == "getIndexes":
			return {"subsonic-response": {"status": "ok", "indexes": {"index": [
				{"name": "A", "artist": [{"id": 1, "name": "Artist One"}]}]}}}
		if point == "getStarred2":
			return {"subsonic-response": {"status": "ok", "starred2": {"song": [{"id": "t5-1"}]}}}
		raise AssertionError(point)

	return r, request_json, calls


@pytest.fixture(scope="module", autouse=True)
def fast_throttle_and_gettext() -> Iterator[None]:
	"""Install the translation builtin the launcher normally provides, and skip retry waits"""
	patch = pytest.MonkeyPatch()
	if not hasattr(builtins, "_"):
		patch.setattr(builtins, "_", lambda text: text, raising=False)
	patch.setattr(t_subsonic, "time", SimpleNamespace(**{**vars(time), "sleep": lambda _seconds: None}))
	yield
	patch.undo()


@pytest.fixture(scope="module")
def scan() -> SimpleNamespace:
	"""The scan is the expensive part, so run it once and share the result across the tests"""
	messages: list[object] = []
	star_store = FakeStarStore()
	r, request_json, calls = _make_server()

	tauon = SimpleNamespace(
		gui=SimpleNamespace(to_got=0, request_frame=lambda: None),
		pctl=SimpleNamespace(master_library={}, master_count=1),
		prefs=SimpleNamespace(subsonic_playlists=[]),
		t_title="Tauon",
		star_store=star_store,
		server_sync=SimpleNamespace(known_loves={}, note_loves=lambda *_args: None, pending=lambda *_args: set()),
		show_message=lambda *args, **_kwargs: messages.append(args),
		TrackClass=FakeTrack,
	)
	album_star_store = SimpleNamespace(
		get_rating_artist_title=lambda *_args: 0,
		set_rating_artist_title=lambda *_args: None,
	)

	service = SubsonicService(tauon, album_star_store)
	service.r = r
	service._request_json = request_json  # noqa: SLF001

	playlist = service.get_music3(return_list=True)
	library = tauon.pctl.master_library

	return SimpleNamespace(
		playlist=playlist,
		library=library,
		calls=calls,
		messages=messages,
		track=next(library[i] for i in playlist if library[i].url_key == "t0-1"),
		loved=[library[i].url_key for i, record in star_store.records.items() if record.loved],
	)


# --- falling back to the tag based scan ---

def test_falls_back_when_folder_browsing_is_missing(scan: SimpleNamespace) -> None:
	assert scan.calls["probe"] == 1
	assert len(scan.playlist) == N_ALBUMS * 2
	assert not scan.messages


def test_album_list_is_paged(scan: SimpleNamespace) -> None:
	# 501 albums over a 500 item page size, so one full page then a short one
	assert scan.calls["getAlbumList2"] == 2


def test_throttled_album_is_retried(scan: SimpleNamespace) -> None:
	assert scan.calls["getAlbum"] == N_ALBUMS + 1
	# The throttled album still made it in rather than being silently dropped
	keys = {scan.library[i].url_key for i in scan.playlist}
	assert {f"t{THROTTLED_ALBUM}-1", f"t{THROTTLED_ALBUM}-2"} <= keys


def test_no_duplicate_tracks(scan: SimpleNamespace) -> None:
	keys = [scan.library[i].url_key for i in scan.playlist]
	assert len(set(keys)) == len(keys)


# --- mapping a tag based album onto a track ---

def test_track_fields_are_mapped(scan: SimpleNamespace) -> None:
	track = scan.track
	assert track.title == "Song 1"
	assert track.artist == "Track Artist 0"
	assert track.album == "Album 0"
	assert track.album_artist == "Album Artist 0"
	assert track.track_number == 1
	assert track.disc_number == 2
	assert track.date == "2001"
	assert track.length == 181
	assert track.art_url_key == "al-0"
	assert track.file_ext == "SUB"
	assert track.is_network


def test_synthetic_path_groups_albums(scan: SimpleNamespace) -> None:
	"""Album grouping keys off parent_folder_path, so the server's synthetic path has to survive"""
	assert scan.track.fullpath == "Artist_0/Album_0/1 - Song 1.ogg"
	assert scan.track.parent_folder_path == "Artist_0/Album_0"
	assert scan.track.parent_folder_name == "Album_0"


def test_album_genres_apply_to_tracks(scan: SimpleNamespace) -> None:
	"""Only albums carry genres in tag mode, tracks don't"""
	assert scan.track.genre == "Rock / Pop"
	assert scan.track.genres == ["Rock", "Pop"]


def test_folder_id_is_left_unset(scan: SimpleNamespace) -> None:
	"""An album id isn't interchangeable with a folder id, so album star and rating should no-op"""
	assert all(scan.library[i].subsonic_folder_id is None for i in scan.playlist)


def test_starred_tracks_are_loved(scan: SimpleNamespace) -> None:
	assert scan.loved == ["t5-1"]


# --- failure handling ---

def _service(request_json: Callable[..., Any]) -> tuple[SubsonicService, SimpleNamespace]:
	"""A service whose server behaviour is supplied by the caller"""
	state = SimpleNamespace(messages=[], library={}, star_store=FakeStarStore())
	tauon = SimpleNamespace(
		gui=SimpleNamespace(to_got=0, request_frame=lambda: None),
		pctl=SimpleNamespace(master_library=state.library, master_count=1),
		prefs=SimpleNamespace(subsonic_playlists=[]),
		t_title="Tauon",
		star_store=state.star_store,
		server_sync=SimpleNamespace(known_loves={}, note_loves=lambda *_args: None, pending=lambda *_args: set()),
		show_message=lambda *args, **_kwargs: state.messages.append(args),
		TrackClass=FakeTrack,
	)
	album_star_store = SimpleNamespace(
		get_rating_artist_title=lambda *_args: 0,
		set_rating_artist_title=lambda *_args: None,
	)
	service = SubsonicService(tauon, album_star_store)
	service.r = _make_server()[0]
	service._request_json = request_json  # noqa: SLF001
	return service, state


def test_persistent_throttling_gives_up_rather_than_hanging() -> None:
	"""A server that never stops throttling must not wedge the scan in a retry loop"""
	def always_throttled(point: str, p: dict[str, Any] | None = None) -> tuple[int, dict[str, Any] | None]:  # noqa: ARG001
		if point == "getMusicDirectory":
			return 404, None
		return 429, {"detail": "Request was throttled. Expected available in 1800 seconds."}

	service, state = _service(always_throttled)
	playlist = service.get_music3(return_list=True)

	assert playlist == []
	assert service.scanning is False
	assert state.messages # the user is told, rather than getting a silent empty result


def test_throttled_album_is_reported_not_dropped_silently() -> None:
	"""One unreachable album shouldn't quietly shrink the library"""
	def one_album_throttled(point: str, p: dict[str, Any] | None = None) -> tuple[int, dict[str, Any] | None]:
		p = p or {}
		if point == "getMusicDirectory":
			return 404, None
		if point == "getAlbumList2":
			page = [{"id": i, "name": f"Album {i}"} for i in range(int(p["offset"]), 3)]
			return 200, {"subsonic-response": {"status": "ok", "albumList2": {"album": page}}}
		if int(p["id"]) == 1:
			return 429, {"detail": "Request was throttled. Expected available in 1800 seconds."}
		return 200, {"subsonic-response": {"status": "ok", "album": {
			"id": int(p["id"]), "name": "Album", "artist": "Artist",
			"song": [_song(int(p["id"]), 1)],
		}}}

	service, state = _service(one_album_throttled)
	playlist = service.get_music3(return_list=True)

	assert len(playlist) == 2 # albums 0 and 2 came through, 1 did not
	assert state.messages


def test_malformed_album_list_does_not_wedge_scanning() -> None:
	"""An unexpected shape must not escape and leave the scan flag stuck on"""
	def malformed(point: str, p: dict[str, Any] | None = None) -> tuple[int, dict[str, Any] | None]:  # noqa: ARG001
		if point == "getMusicDirectory":
			return 404, None
		# albumList2 as a list, and entries that aren't objects
		return 200, {"subsonic-response": {"status": "ok", "albumList2": ["nonsense", 42]}}

	service, state = _service(malformed)
	playlist = service.get_music3(return_list=True)

	assert playlist == []
	assert service.scanning is False # would stay True if the exception escaped get_music3
	# Proves we actually reached and handled the bad payload rather than bailing out earlier
	assert state.messages


def test_albums_repeated_across_pages_are_imported_once() -> None:
	"""Paging by a non unique sort key can repeat an album, which would double its tracks"""
	def repeating(point: str, p: dict[str, Any] | None = None) -> tuple[int, dict[str, Any] | None]:
		p = p or {}
		if point == "getMusicDirectory":
			return 404, None
		if point == "getAlbumList2":
			offset, size = int(p["offset"]), int(p["size"])
			if offset == 0:
				page = [{"id": i, "name": f"Album {i}"} for i in range(size)]
			else:
				# Album 499 slipped across the boundary and comes back a second time
				page = [{"id": 499, "name": "Album 499"}, {"id": 500, "name": "Album 500"}]
			return 200, {"subsonic-response": {"status": "ok", "albumList2": {"album": page}}}
		return 200, {"subsonic-response": {"status": "ok", "album": {
			"id": int(p["id"]), "name": "Album", "artist": "Artist",
			"song": [_song(int(p["id"]), 1)],
		}}}

	service, state = _service(repeating)
	playlist = service.get_music3(return_list=True)

	keys = [state.library[i].url_key for i in playlist]
	assert len(keys) == 501 # not 502
	assert len(set(keys)) == len(keys)


def test_a_folder_that_cannot_be_read_is_skipped_and_the_import_carries_on() -> None:
	def song(sid: str, **extra: object) -> dict[str, Any]:
		return {"id": sid, "isDir": False, "title": sid, "album": "Al", "artist": "Ar", "suffix": "mp3", **extra}

	directories = {
		"f1": [song("good")],
		"f2": [song("bad", genres={"name": "Rock"})],
	}

	def request_json(point: str, _params: dict[str, Any] | None = None) -> tuple[int, dict[str, Any] | None]:
		assert point == "getMusicDirectory"
		return 200, {}

	def r(point: str, p: dict[str, Any] | None = None, **_kwargs: object) -> dict[str, Any]:
		if point == "getIndexes":
			return {"subsonic-response": {"status": "ok", "indexes": {"index": [
				{"name": "A", "artist": [{"id": "f1", "name": "One"}, {"id": "f2", "name": "Two"}]}]}}}
		if point == "getMusicDirectory":
			return {"subsonic-response": {"status": "ok", "directory": {"child": directories[p["id"]]}}}
		if point == "getStarred2":
			return {"subsonic-response": {"status": "ok", "starred2": {}}}
		raise AssertionError(point)

	tauon = SimpleNamespace(
		gui=SimpleNamespace(to_got=0, request_frame=lambda: None),
		pctl=SimpleNamespace(master_library={}, master_count=1),
		prefs=SimpleNamespace(subsonic_playlists=[]),
		t_title="Tauon", star_store=FakeStarStore(),
		server_sync=SimpleNamespace(known_loves={}, note_loves=lambda *_args: None, pending=lambda *_args: set()),
		show_message=lambda *_args, **_kwargs: None, TrackClass=FakeTrack)
	album_star_store = SimpleNamespace(get_rating_artist_title=lambda *_a: 0, set_rating_artist_title=lambda *_a: None)
	service = SubsonicService(tauon, album_star_store)
	service.r = r
	service._request_json = request_json  # noqa: SLF001

	result: dict[str, Any] = {}

	def work() -> None:
		result["playlist"] = service.get_music3(return_list=True)

	thread = threading.Thread(target=work, daemon=True)
	thread.start()
	thread.join(timeout=10)
	if thread.is_alive():
		# Release the waiting loop so a stray thread does not spin on
		service.cancel_scan = True
	assert not thread.is_alive(), "the import hung after a folder raised"
	keys = [tauon.pctl.master_library[i].url_key for i in result["playlist"]]
	assert "good" in keys
	assert not service.import_complete


def test_import_keeps_ratings_on_a_server_without_any() -> None:
	star_store = FakeStarStore()
	r, request_json, _calls = _make_server()
	tauon = SimpleNamespace(
		gui=SimpleNamespace(to_got=0, request_frame=lambda: None),
		pctl=SimpleNamespace(master_library={}, master_count=1),
		prefs=SimpleNamespace(subsonic_playlists=[]), t_title="Tauon", star_store=star_store,
		server_sync=SimpleNamespace(known_loves={}, note_loves=lambda *_args: None, pending=lambda *_args: set()),
		show_message=lambda *_args, **_kwargs: None, TrackClass=FakeTrack)
	service = SubsonicService(tauon, SimpleNamespace())
	service.r = r
	service._request_json = request_json  # noqa: SLF001
	track_id = service.get_music3(return_list=True)[0]
	star_store.ratings[track_id] = 8
	service.get_music3(return_list=True)
	assert star_store.ratings[track_id] == 8


@pytest.mark.parametrize(
	("ratings", "pending", "clear", "expected"),
	[
		# Removed on the server
		({1: 0, 2: 3}, set(), True, {"one": 0, "two": 6}),
		# Rated here, not sent yet
		({1: 0, 2: 3}, {"a"}, True, {"one": 8, "two": 6}),
		# Another release of the song still has one, whichever comes first
		({1: 4, 3: 0}, set(), True, {"one": 8, "two": 2}),
		({3: 0, 1: 4}, set(), True, {"one": 8, "two": 2}),
		# The other release wasn't in the import
		({3: 0}, set(), True, {"one": 8, "two": 2}),
		# Both releases lost theirs
		({1: 0, 3: 0}, set(), True, {"one": 0, "two": 2}),
		# The server may not store ratings
		({1: 0, 2: 0, 3: 0}, set(), False, {"one": 8, "two": 2}),
	],
)
def test_ratings_removed_on_the_server(
	ratings: dict[int, int], pending: set[str], clear: bool, expected: dict[str, int],
) -> None:
	keys = {1: "one", 2: "two", 3: "one"}
	# Track 3 is another release of track 1, there when the import or the case has it
	there = {1, 2} | set(ratings)
	held = {"one": 8, "two": 2}
	service = SubsonicService.__new__(SubsonicService)
	service.pctl = SimpleNamespace(master_library={
		i: SimpleNamespace(url_key=url, is_network=True) for i, url in ((1, "a"), (2, "b"), (3, "c")) if i in there})
	service.star_store = SimpleNamespace(
		key=keys.get, get_rating=lambda i: held[keys[i]], set_rating=lambda i, value: held.update({keys[i]: value}))
	service._apply_ratings(ratings, pending, clear)  # noqa: SLF001
	assert held == expected
