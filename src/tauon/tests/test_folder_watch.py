"""Watched playlist import folders: change debouncing and the order-keeping rescan (#433)."""

from __future__ import annotations

import os
import threading
import time
import types
from unittest.mock import MagicMock

import pytest

from tauon.t_modules.t_extra import TauonPlaylist
from tauon.t_modules.t_folder_watch import FolderWatcher, natural_path_key, place_new_tracks, settled_folder
from tauon.t_modules.t_main import LoadClass, Tauon


def test_settled_folder_finds_deepest_existing_common_folder(tmp_path):
	root = tmp_path / "music"
	(root / "a" / "x").mkdir(parents=True)
	(root / "a" / "y").mkdir()
	(root / "b").mkdir()
	r = str(root)
	assert settled_folder(r, [str(root / "a" / "x"), str(root / "a" / "y")]) == str(root / "a")
	assert settled_folder(r, [str(root / "a" / "x")]) == str(root / "a" / "x")
	assert settled_folder(r, [str(root / "a"), str(root / "b")]) == r
	# A deleted folder falls back to its nearest surviving parent
	assert settled_folder(r, [str(root / "a" / "gone" / "deeper")]) == str(root / "a")
	# The root itself being removed reports the root's parent; stay inside root
	assert settled_folder(r, [str(tmp_path)]) == r
	assert settled_folder(r, []) == r


def test_settled_folder_skips_missing_or_empty_root(tmp_path):
	assert settled_folder(str(tmp_path / "missing"), []) is None
	(tmp_path / "empty").mkdir()
	# Looks like an unmounted drive; rescanning would drop every track
	assert settled_folder(str(tmp_path / "empty"), []) is None


def wait_for(predicate, timeout: float = 5.0) -> bool:
	end = time.monotonic() + timeout
	while time.monotonic() < end:
		if predicate():
			return True
		time.sleep(0.02)
	return predicate()


@pytest.fixture
def watcher():
	pytest.importorskip("watchdog")
	woke = threading.Event()
	w = FolderWatcher(lambda path: path.endswith(".flac"), woke.set, settle=0.4)
	w.woke = woke
	yield w
	w.stop()


def collect(w: FolderWatcher, timeout: float = 5.0) -> list[tuple[str, str]]:
	got = []
	wait_for(lambda: got.extend(w.take_ready()) or bool(got), timeout)
	return got


def wait_out_setup_events(w: FolderWatcher, timeout: float = 4.0) -> None:
	"""Drain events macOS FSEvents replays from just before the watch began, until quiet for a settle period."""
	deadline = time.monotonic() + timeout
	quiet_since = time.monotonic()
	while time.monotonic() < deadline:
		with w.cond:
			busy = bool(w.pending)
		if w.take_ready() or busy:
			quiet_since = time.monotonic()
		elif time.monotonic() - quiet_since > w.settle + 0.2:
			return
		time.sleep(0.05)


def test_watcher_reports_after_changes_settle(tmp_path, watcher):
	root = tmp_path / "music"
	album = root / "album"
	album.mkdir(parents=True)
	(root / "old.flac").write_bytes(b"x")
	watcher.set_roots([str(root)])
	assert wait_for(lambda: watcher.watching(str(root)))
	wait_out_setup_events(watcher)

	start = time.monotonic()
	(album / "one.flac").write_bytes(b"x")
	# Keep changing for a while; nothing should be reported until it stops
	for k in range(4):
		time.sleep(0.2)
		(album / f"{k}.flac").write_bytes(b"x")
	assert watcher.take_ready() == []
	got = collect(watcher)
	assert got == [(str(root), str(album))]
	assert time.monotonic() - start >= 0.8 + 0.4
	assert watcher.woke.is_set()


def test_watcher_ignores_reads_and_unrelated_files(tmp_path, watcher):
	root = tmp_path / "music"
	root.mkdir()
	track = root / "song.flac"
	track.write_bytes(b"x")
	(root / "other.flac").write_bytes(b"x")
	watcher.set_roots([str(root)])
	assert wait_for(lambda: watcher.watching(str(root)))
	wait_out_setup_events(watcher)

	track.read_bytes()  # Playback and tag scans open files
	(root / "cover.jpg").write_bytes(b"x")
	time.sleep(1.0)
	assert watcher.take_ready() == []

	track.unlink()
	assert collect(watcher) == [(str(root), str(root))]


def test_watcher_drops_removed_roots(tmp_path, watcher):
	a = tmp_path / "a"
	b = tmp_path / "b"
	a.mkdir()
	b.mkdir()
	watcher.set_roots([str(a), str(b)])
	assert wait_for(lambda: watcher.watching(str(a)) and watcher.watching(str(b)))
	watcher.set_roots([str(b)])
	assert wait_for(lambda: not watcher.watching(str(a)))
	(a / "x.flac").write_bytes(b"x")
	time.sleep(0.8)
	assert watcher.take_ready() == []


def make_playlist(ids: list[int], uid: int = 1) -> TauonPlaylist:
	return TauonPlaylist(
		title="P", playing=0, playlist_ids=ids, position=0, hide_title=False, selected=0, uuid_int=uid,
		last_folder=["/m"], hidden=False, locked=False, parent_playlist_id=0, persist_time_positioning=False)


@pytest.fixture
def stub():
	library = {}

	def track(track_id: int, folder: str, name: str = "") -> None:
		library[track_id] = types.SimpleNamespace(parent_folder_path=folder, filename=name or f"{track_id}.flac")

	pctl = types.SimpleNamespace(
		master_library=library, multi_playlist=[], active_playlist_viewing=0, active_playlist_playing=0,
		playlist_playing_position=-1, selected_in_playlist=0, update_shuffle_pool=MagicMock())
	pctl.playing_playlist = lambda: pctl.multi_playlist[pctl.active_playlist_playing].playlist_ids
	s = types.SimpleNamespace(
		pctl=pctl,
		gui=types.SimpleNamespace(shift_selection=[], request_tracklist_redraw=lambda: None, request_frame=lambda: None),
		prefs=types.SimpleNamespace(import_sort_tracks=True),
		to_scan=[], thread_manager=MagicMock(), queue_import_resort=MagicMock(), reload=MagicMock(),
		tree_view_box=MagicMock(), track=track, in_import_order=MagicMock(return_value=True))
	s.repair_playing_position_after_removals = Tauon.repair_playing_position_after_removals.__get__(s)
	s.queue_folder_resorts = Tauon.queue_folder_resorts.__get__(s)
	return s


def sync(stub, target: str, found: list[int], changed: list[int] | None = None) -> None:
	order = LoadClass()
	order.target = target
	order.sync = True
	order.tracks = found
	order.changed = changed or []
	Tauon.apply_folder_sync(stub, order, 0)


def test_sync_keeps_order_and_places_new_tracks_with_their_folder(stub):
	for track_id, folder in ((1, "/m/a"), (2, "/m/a"), (3, "/other"), (4, "/m/b"), (5, "/m/b"),
			(6, "/m/a"), (7, "/m/c"), (8, "/m/b")):
		stub.track(track_id, folder)
	# User ordering: b before a, with an unrelated track in between
	playlist = make_playlist([4, 5, 3, 2, 1])
	stub.pctl.multi_playlist.append(playlist)
	stub.pctl.playlist_playing_position = 3  # Track 2
	stub.pctl.selected_in_playlist = 4  # Track 1

	# 5 deleted; 6 new in a, 8 new in b, 7 in a new folder
	sync(stub, "/m", [1, 2, 4, 6, 7, 8])
	assert playlist.playlist_ids == [4, 8, 3, 2, 1, 6, 7]
	assert playlist.playlist_ids[stub.pctl.playlist_playing_position] == 2
	assert playlist.playlist_ids[stub.pctl.selected_in_playlist] == 1
	# Folders that grew are sorted whole; a lone new track needs no sort
	resorted = sorted(call.args[1] for call in stub.queue_import_resort.call_args_list)
	assert resorted == [[2, 1, 6], [4, 8]]


def test_sync_only_touches_tracks_under_target(stub):
	for track_id, folder in ((1, "/m/a"), (2, "/m/ab"), (3, "/m/a/disc 2")):
		stub.track(track_id, folder)
	playlist = make_playlist([1, 2, 3])
	stub.pctl.multi_playlist.append(playlist)
	sync(stub, "/m/a/", [])
	# /m/ab is a sibling, not a child
	assert playlist.playlist_ids == [2]


def test_sync_without_changes_leaves_playlist_alone(stub):
	stub.track(1, "/m/a")
	playlist = make_playlist([1])
	stub.pctl.multi_playlist.append(playlist)
	sync(stub, "/m", [1], changed=[1])
	assert playlist.playlist_ids == [1]
	stub.reload.assert_not_called()
	# A modified file still gets its tags read again
	assert stub.to_scan == [1]


def test_sync_into_empty_playlist(stub):
	stub.track(1, "/m/a")
	stub.track(2, "/m/a")
	playlist = make_playlist([])
	stub.pctl.multi_playlist.append(playlist)
	sync(stub, "/m", [1, 2])
	assert playlist.playlist_ids == [1, 2]


def plan(tracks: dict[int, str], ids: list[int], new: list[int], removed: tuple[int, ...] = ()) -> list[int]:
	"""The playlist after placing new tracks and dropping removed positions. tracks: id -> "folder/name"."""
	inserts = place_new_tracks(
		ids, removed, new, lambda t: tracks[t].rsplit("/", 1)[0], lambda t: tracks[t].rsplit("/", 1)[1])
	merged = inserts.get(-1, [])[:]
	for k, track_id in enumerate(ids):
		if k not in removed:
			merged.append(track_id)
		merged.extend(inserts.get(k, ()))
	return merged


def test_natural_path_key():
	folders = ["/m/a/Disc 10", "/m/a/Disc 2", "/m/a", "/m/B", "/m/a b"]
	assert sorted(folders, key=natural_path_key) == ["/m/a", "/m/a/Disc 2", "/m/a/Disc 10", "/m/a b", "/m/B"]


def test_new_album_goes_with_its_artist_whatever_was_rescanned():
	tracks = {1: "/m/A/x/1", 2: "/m/B/x/1", 3: "/m/B/z/1", 4: "/m/C/x/1", 5: "/m/B/y/1", 6: "/m/B/y/2"}
	# Same answer whether the scan covered the artist or the whole root
	assert plan(tracks, [1, 2, 3, 4], [5, 6]) == [1, 2, 5, 6, 3, 4]


def test_new_artist_goes_in_path_order():
	tracks = {1: "/m/Adele/x/1", 2: "/m/Coldplay/x/1", 3: "/m/Blur/x/1", 4: "/m/Zz/x/1"}
	assert plan(tracks, [1, 2], [3]) == [1, 3, 2]
	assert plan(tracks, [1, 2], [4]) == [1, 2, 4]


def test_albums_by_different_artists_each_find_their_place():
	tracks = {1: "/m/A/x/1", 2: "/m/B/x/1", 3: "/m/C/x/1", 4: "/m/A/y/1", 5: "/m/C/y/1"}
	assert plan(tracks, [1, 2, 3], [4, 5]) == [1, 4, 2, 3, 5]


def test_new_track_joins_its_album():
	tracks = {1: "/m/A/x/1", 2: "/m/A/x/2", 3: "/m/B/x/1", 4: "/m/A/x/5"}
	assert plan(tracks, [1, 2, 3], [4]) == [1, 2, 4, 3]


def test_user_order_is_kept_around_new_tracks():
	# The user put Zeta first; a new album lands before the first folder sorting after it
	tracks = {1: "/m/A/Zeta/1", 2: "/m/A/Alpha/1", 3: "/m/A/Beta/1"}
	assert plan(tracks, [1, 2], [3]) == [3, 1, 2]


def test_renamed_files_and_folders_keep_their_place():
	tracks = {
		1: "/m/A/x/1", 2: "/m/A/old/01 Song", 3: "/m/A/old/02 Song", 4: "/m/B/x/1",
		5: "/m/A/new/01 Song", 6: "/m/A/new/02 Song"}
	# The only album under A, renamed: without matching it would move to the end of A's group
	assert plan(tracks, [2, 3, 4], [5, 6], removed=(0, 1)) == [5, 6, 4]
	assert plan(tracks, [1, 2, 3, 4], [5, 6], removed=(1, 2)) == [1, 5, 6, 4]


def test_converted_files_keep_their_place():
	tracks = {1: "/m/A/x/01.mp3", 2: "/m/A/x/02.mp3", 3: "/m/A/x/01.flac"}
	inserts = place_new_tracks([1, 2], (0,), [3], lambda t: "/m/A/x", lambda t: tracks[t].rsplit("/", 1)[1].split(".")[0])
	assert inserts == {0: [3]}


def test_generic_names_dont_pull_tracks_into_another_album():
	# x/01 was deleted while y, which already has tracks, gained its own 01
	tracks = {1: "/m/A/x/01", 2: "/m/A/y/02", 3: "/m/A/y/01"}
	assert plan(tracks, [1, 2], [3], removed=(0,)) == [2, 3]


def test_loose_files_go_before_disc_folders():
	tracks = {1: "/m/A/x/Disc 1/1", 2: "/m/A/x/Disc 2/1", 3: "/m/A/x/booklet track"}
	assert plan(tracks, [1, 2], [3]) == [3, 1, 2]


def test_nothing_related_appends_at_the_end():
	tracks = {1: "/other/x/1", 2: "/m/A/x/1"}
	assert plan(tracks, [1], [2]) == [1, 2]
	assert plan(tracks, [], [2]) == [2]


def test_resort_leaves_a_user_ordered_album_alone(stub):
	for track_id, folder in ((1, "/m/a"), (2, "/m/a"), (3, "/m/a")):
		stub.track(track_id, folder)
	playlist = make_playlist([2, 1])
	stub.pctl.multi_playlist.append(playlist)
	stub.in_import_order.return_value = False
	sync(stub, "/m", [1, 2, 3])
	assert playlist.playlist_ids == [2, 1, 3]
	stub.queue_import_resort.assert_not_called()  # Only the lone new track would be sorted


def test_changed_since_scan(tmp_path):
	path = tmp_path / "a.flac"
	path.write_bytes(b"x")
	mtime = os.path.getmtime(path)

	def track(modified: float, **kw) -> types.SimpleNamespace:
		values = {"is_network": False, "is_cue": False, "fullpath": str(path), "modified_time": modified}
		values.update(kw)
		return types.SimpleNamespace(**values)

	library = {
		1: track(mtime),
		2: track(mtime - 10),
		3: track(0),  # New, not scanned yet
		4: track(mtime - 10, is_cue=True),
		5: track(mtime - 10, fullpath=str(tmp_path / "gone.flac")),
	}
	stub = types.SimpleNamespace(pctl=types.SimpleNamespace(master_library=library))
	assert Tauon.changed_since_scan(stub, [1, 2, 3, 4, 5, 6]) == [2]
