"""Watched playlist import folders: change debouncing and the order-keeping rescan (#433)."""

from __future__ import annotations

import os
import threading
import time
import types
from unittest.mock import MagicMock

import pytest

from tauon.t_modules.t_extra import TauonPlaylist
from tauon.t_modules.t_folder_watch import FolderWatcher, settled_folder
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


def test_watcher_reports_after_changes_settle(tmp_path, watcher):
	root = tmp_path / "music"
	album = root / "album"
	album.mkdir(parents=True)
	(root / "old.flac").write_bytes(b"x")
	watcher.set_roots([str(root)])
	assert wait_for(lambda: watcher.watching(str(root)))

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
	time.sleep(0.1)
	watcher.take_ready()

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

	def track(track_id: int, folder: str) -> None:
		library[track_id] = types.SimpleNamespace(parent_folder_path=folder)

	pctl = types.SimpleNamespace(
		master_library=library, multi_playlist=[], active_playlist_viewing=0, active_playlist_playing=0,
		playlist_playing_position=-1, selected_in_playlist=0, update_shuffle_pool=MagicMock())
	pctl.playing_playlist = lambda: pctl.multi_playlist[pctl.active_playlist_playing].playlist_ids
	s = types.SimpleNamespace(
		pctl=pctl,
		gui=types.SimpleNamespace(shift_selection=[], request_tracklist_redraw=lambda: None, request_frame=lambda: None),
		prefs=types.SimpleNamespace(import_sort_tracks=True),
		to_scan=[], thread_manager=MagicMock(), queue_import_resort=MagicMock(), reload=MagicMock(),
		tree_view_box=MagicMock(), track=track)
	s.repair_playing_position_after_removals = Tauon.repair_playing_position_after_removals.__get__(s)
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
	stub.queue_import_resort.assert_called_once_with(1, [6, 7])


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
