# Copyright © 2026, Tauon contributors

from __future__ import annotations

import builtins
import random
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import requests

from tauon.t_modules.t_extra import StarRecord
from tauon.t_modules.t_scrobble_queue import Outcome
from tauon.t_modules.t_server_sync import LOVE, RATING, TIDAL, ServerEdit, ServerSync, parse_link, uses_server
from tauon.t_modules.t_tidal import Tidal, is_manifest, plan_playlist_write

tidalapi = pytest.importorskip("tidalapi")
from tidalapi.album import Album  # noqa: E402
from tidalapi.exceptions import ObjectNotFound  # noqa: E402
from tidalapi.media import Quality, Track, Video  # noqa: E402
from tidalapi.playlist import UserPlaylist  # noqa: E402

if TYPE_CHECKING:
	from pathlib import Path

builtins.__dict__.setdefault("_", lambda text: text)


def apply_plan(current: list[str | None], plan: tuple[list[int], list[tuple[int, list[str]]]]) -> list[str | None]:
	removals, inserts = plan
	result = [x for i, x in enumerate(current) if i not in set(removals)]
	for position, ids in inserts:
		result[position:position] = ids
	return result


@pytest.mark.parametrize(
	("current", "target"),
	[
		(["a", "b", "c"], ["a", "b", "c"]),
		(["a", "b", "c"], ["a", "c"]),
		(["a", "b"], ["a", "x", "b", "y"]),
		(["a", "b"], ["z", "a", "b"]),
		([], ["a", "b"]),
		(["a", "a", "b"], ["a", "b"]),
		# A video stays where it is
		(["a", None, "b"], ["a", "n", "b"]),
		([None, "a"], ["a"]),
	],
)
def test_plan_playlist_write(current: list[str | None], target: list[str]) -> None:
	plan = plan_playlist_write(current, target)
	assert plan is not None
	result = apply_plan(current, plan)
	assert [x for x in result if x is not None] == target
	assert result.count(None) == current.count(None)


def test_plan_playlist_write_wants_a_rewrite_for_a_reorder() -> None:
	assert plan_playlist_write(["a", "b", "c"], ["c", "a", "b"]) is None


def test_plan_playlist_write_fuzz() -> None:
	rng = random.Random(4)
	for _i in range(500):
		pool = [str(i) for i in range(12)]
		current = [rng.choice([*pool, None]) for _j in range(rng.randint(0, 10))]
		kept = [x for x in dict.fromkeys(x for x in current if x is not None) if rng.random() < 0.7]
		target = list(kept)
		for x in pool:
			if x not in current and rng.random() < 0.2:
				target.insert(rng.randint(0, len(target)), x)
		plan = plan_playlist_write(current, target)
		assert plan is not None
		assert [x for x in apply_plan(current, plan) if x is not None] == target


def test_is_manifest() -> None:
	assert is_manifest("/cache/tidal-manifests/1.mpd")
	assert not is_manifest("https://example.com/a.mpd")
	assert not is_manifest("https://example.com/a.flac")
	assert not is_manifest(None)
	assert not is_manifest(["/a.mpd"])


def test_sync_knows_tidal() -> None:
	assert parse_link('tpl"0b1c-aa"') == (TIDAL, "0b1c-aa")
	assert parse_link('tar"5"') is None
	assert uses_server('tpl"x"')
	assert uses_server("tft")
	assert uses_server('tmix"x"')
	# Request heavy, left to the user
	assert not uses_server("tfa")
	assert not uses_server('tar"5"')


# A TIDAL stand-in


def make_track(track_id: int, name: str = "Song", album: Album | None = None) -> Track:
	track = Track.__new__(Track)
	track.id = track_id
	track.name = name
	track.track_num = 1
	track.volume_num = 2
	track.duration = 200
	track.replay_gain = -7.5
	track.peak = 0.9
	artist = SimpleNamespace(name="Artist")
	track.artist = artist
	track.artists = [artist, SimpleNamespace(name="Guest")]
	track.album = album or make_album(9)
	return track


def make_album(album_id: int, tracks: list[Track] | None = None) -> Album:
	album = Album.__new__(Album)
	album.id = album_id
	album.name = f"Album {album_id}"
	album.artist = SimpleNamespace(name="Artist")
	album.cover = None
	album.release_date = datetime(1999, 4, 1)
	album.num_tracks = 12
	album.num_volumes = 2
	album.tracks = lambda: tracks or []
	return album


def make_video(video_id: int) -> Video:
	video = Video.__new__(Video)
	video.id = video_id
	return video


class FakePlaylist(UserPlaylist):
	"""A user's playlist, editing in place as TIDAL does, counting requests."""

	def __init__(self, items: list[Track | Video]) -> None:
		self.id = "P"
		self.name = "Mix"
		self.held = list(items)
		self.calls: list[str] = []
		self._etag = "e1"

	@property
	def num_tracks(self) -> int:
		return len(self.held)

	def items(self, limit: int = 100, offset: int = 0, **_kwargs: object) -> list[Track | Video]:
		return self.held[offset:offset + limit]

	def remove_by_indices(self, indices: list[int]) -> bool:
		self.calls.append(f"remove {list(indices)}")
		drop = set(indices)
		self.held = [x for i, x in enumerate(self.held) if i not in drop]
		return True

	def add(self, media_ids: list[str], allow_duplicates: bool = False, position: int = -1, limit: int = 100) -> list[int]:
		self.calls.append(f"add {position} {list(media_ids)}")
		if position < 0 or position > len(self.held):
			position = len(self.held)
		self.held[position:position] = [make_track(int(x)) for x in media_ids]
		return [int(x) for x in media_ids]

	def edit(self, title: str | None = None, description: str | None = None) -> bool:
		self.name = title
		return True

	def ids(self) -> list[str | None]:
		return [str(x.id) if isinstance(x, Track) else None for x in self.held]


def make_tidal(tmp_path: Path, playlist: FakePlaylist | None = None) -> tuple[Tidal, SimpleNamespace]:
	library: dict[int, object] = {}
	stars: dict[int, StarRecord] = {}
	pctl = SimpleNamespace(master_library=library, multi_playlist=[], gen_codes={}, master_count=1)
	favourites = SimpleNamespace(added=[], removed=[])
	session = SimpleNamespace(
		playlist=lambda _id: playlist, user=SimpleNamespace(id=1), audio_quality=None)
	tauon = SimpleNamespace(
		cache_directory=tmp_path, pctl=pctl, prefs=SimpleNamespace(tidal_quality=2),
		TrackClass=lambda: SimpleNamespace(
			index=0, artists=None, date="", track_total="", disc_total="", disc_number="",
			replaygain_track_gain=None, replaygain_track_peak=None),
		star_store=SimpleNamespace(full_get=stars.get, insert=stars.__setitem__),
		gui=SimpleNamespace(request_tracklist_redraw=lambda: None),
		show_message=lambda *_args, **_kwargs: None, stars=stars, favourites=favourites)
	tidal = Tidal(tauon)
	tidal.session = session
	tidal.available = lambda: True
	tidal.try_load = lambda: None
	return tidal, tauon


def test_write_adds_and_removes_in_place(tmp_path: Path) -> None:
	playlist = FakePlaylist([make_track(1), make_video(50), make_track(2), make_track(3)])
	tidal, _tauon = make_tidal(tmp_path, playlist)
	assert tidal.write_remote_playlist("P", None, ["1", "4", "3"], None)
	assert playlist.ids() == ["1", "4", None, "3"]
	# One removal, one insert, no rewrite
	assert playlist.calls == ["remove [2]", "add 1 ['4']"]


def test_write_rewrites_a_reorder_and_keeps_videos(tmp_path: Path) -> None:
	playlist = FakePlaylist([make_track(1), make_video(50), make_track(2)])
	tidal, _tauon = make_tidal(tmp_path, playlist)
	assert tidal.write_remote_playlist("P", None, ["2", "1"], "New name")
	assert playlist.ids() == [None, "2", "1"]
	assert playlist.name == "New name"


def test_write_refuses_a_followed_playlist(tmp_path: Path) -> None:
	tidal, _tauon = make_tidal(tmp_path)
	tidal.session.playlist = lambda _id: SimpleNamespace(name="Theirs")
	assert not tidal.write_remote_playlist("P", None, ["1"], None)


def test_fetch_reads_tracks_and_keeps_videos(tmp_path: Path) -> None:
	playlist = FakePlaylist([make_track(1), make_video(50), make_track(2)])
	tidal, tauon = make_tidal(tmp_path, playlist)
	state = tidal.fetch_remote_playlist("P")
	assert state.server_ids == ["1", "2"]
	assert state.kept == ["50"]
	assert not state.readonly
	assert [tauon.pctl.master_library[i].url_key for i in state.track_ids] == ["1", "2"]


def test_fetch_of_a_deleted_playlist(tmp_path: Path) -> None:
	from tauon.t_modules.t_server_sync import PlaylistGoneError

	tidal, _tauon = make_tidal(tmp_path)

	def gone(_id: str) -> None:
		raise ObjectNotFound

	tidal.session.playlist = gone
	with pytest.raises(PlaylistGoneError):
		tidal.fetch_remote_playlist("P")


def test_new_track_fills_in_metadata(tmp_path: Path) -> None:
	tidal, _tauon = make_tidal(tmp_path)
	nt = tidal.new_track(make_track(7))
	assert nt.url_key == "7"
	assert nt.date == "1999-04-01"
	assert nt.disc_number == "2"
	assert nt.disc_total == "2"
	assert nt.track_total == "12"
	assert nt.replaygain_track_gain == -7.5
	assert nt.artists == ["Artist", "Guest"]
	# The same track again is the same library entry
	assert tidal.new_track(make_track(7)) is nt


def test_artist_includes_eps_and_singles(tmp_path: Path) -> None:
	tidal, _tauon = make_tidal(tmp_path)
	shared = make_album(1, [make_track(11)])
	artist = SimpleNamespace(
		get_albums=lambda: [shared], get_ep_singles=lambda: [make_album(2, [make_track(21)]), shared])
	assert [a.id for a in tidal.artist_albums(artist)] == [1, 2]


def test_quality_falls_back_one_step_at_a_time(tmp_path: Path) -> None:
	tidal, _tauon = make_tidal(tmp_path)
	tried = []

	def resolve(_tr: object) -> str | None:
		tried.append(tidal.session.audio_quality)
		if tidal.session.audio_quality == Quality.hi_res_lossless:
			raise RuntimeError("not on this plan")
		return "https://example.com/16bit.flac"

	tidal.resolve_stream2 = resolve
	track = SimpleNamespace(url_key="5")
	assert tidal.resolve_stream(track) == "https://example.com/16bit.flac"
	assert tried == [Quality.hi_res_lossless, Quality.high_lossless]
	# Reused for a while rather than asked again
	assert tidal.resolve_stream(track) == "https://example.com/16bit.flac"
	assert len(tried) == 2


def test_push_edit_outcomes(tmp_path: Path) -> None:
	tidal, _tauon = make_tidal(tmp_path)
	assert tidal._outcome(lambda: True) is Outcome.SENT

	def missing() -> bool:
		raise ObjectNotFound

	def offline() -> bool:
		raise requests.ConnectionError

	assert tidal._outcome(missing) is Outcome.DROP
	assert tidal._outcome(offline) is Outcome.RETRY
	assert tidal.push_edit(ServerEdit(TIDAL, "1", RATING, 5)) is Outcome.DROP


def test_favourites_set_loves_and_first_run_sends_old_ones(tmp_path: Path) -> None:
	tidal, tauon = make_tidal(tmp_path)
	sent = []
	tauon.server_sync = SimpleNamespace(pending=lambda *_args: set(), queue_edits=sent.extend)
	favourite = tidal.new_track(make_track(1))
	old_love = tidal.new_track(make_track(2))
	tauon.stars[old_love.index] = StarRecord(loved=True)

	tidal._set_loves([favourite.index])
	assert tauon.stars[favourite.index].loved
	# Loved here before syncing: sent rather than dropped
	assert tauon.stars[old_love.index].loved
	assert sent == [(old_love, LOVE, 1)]

	# From then on TIDAL's list wins
	tidal._set_loves([favourite.index])
	assert not tauon.stars[old_love.index].loved


def test_ratings_are_not_queued_for_tidal(tmp_path: Path) -> None:
	tauon = SimpleNamespace(tidal=None)
	sync = ServerSync(tauon, tmp_path / "server_sync.json")
	sync.start = lambda: None
	track = SimpleNamespace(file_ext=TIDAL, is_network=True, url_key="3")
	sync.queue_edits([(track, RATING, 8), (track, LOVE, 1)])
	assert [(e.kind, e.value) for e in sync.edits] == [(LOVE, 1)]


def test_search_results(tmp_path: Path) -> None:
	from tidalapi.artist import Artist

	from tauon.t_modules.t_tidal import SEARCH_ALBUM, SEARCH_ARTIST, SEARCH_TRACK

	tidal, tauon = make_tidal(tmp_path)
	tauon.quickthumbnail = SimpleNamespace(items=[], queue=[])
	artist = Artist.__new__(Artist)
	artist.id = 3
	artist.name = "Band"
	album = make_album(9)
	track = make_track(1, "Hit", album)
	tidal.session.search = lambda _text, **_kwargs: {
		"top_hit": artist, "artists": [artist], "albums": [album], "tracks": [track], "playlists": [], "videos": []}
	results = tidal.search("band")
	# The top hit isn't repeated
	assert [(r[0], r[1], r[2]) for r in results] == [
		(SEARCH_ARTIST, "Band", "3"), (SEARCH_TRACK, ("Hit", "Artist"), "1"), (SEARCH_ALBUM, ("Album 9", "Artist"), "9")]
