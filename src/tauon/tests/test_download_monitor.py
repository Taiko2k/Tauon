# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001
"""Download scans stay off the UI thread and publish consistent results."""

import os

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"

import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_extra
from tauon.t_modules.t_main import DLMon


def make_monitor(downloads: Path) -> DLMon:
	tauon = SimpleNamespace(
		gui=SimpleNamespace(request_frame=Mock()),
		windows=False,
		pctl=SimpleNamespace(multi_playlist=[], master_library={}),
		prefs=SimpleNamespace(auto_extract=True, monitor_downloads=True, extract_to_music=False),
		formats=SimpleNamespace(Archive={"zip"}, DA={"flac", "mp3"}),
		music_directory=downloads,
		download_directories=[str(downloads)],
		quick_import_done=[],
		launch_prefix="",
		wake=Mock(),
	)
	return DLMon(tauon)


def complete_scan(monitor: DLMon) -> None:
	monitor.ticker.force_set(11)
	monitor.scan()
	assert monitor._scan_future is not None
	monitor._scan_future.result(timeout=3)
	monitor.scan()
	assert monitor._scan_future is None


def test_scan_does_not_block_or_publish_partial_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	monitor = make_monitor(tmp_path)
	started = threading.Event()
	release = threading.Event()
	main_thread = threading.get_ident()
	calls = []

	def slow_scan(snapshot: DLMon, directories: tuple[str, ...]) -> None:
		assert threading.get_ident() != main_thread
		calls.append(directories)
		snapshot.watching["pending"] = 10
		snapshot.ready.add("pending")
		started.set()
		assert release.wait(3)

	monkeypatch.setattr(DLMon, "_scan", slow_scan)
	monitor.ticker.force_set(11)
	try:
		monitor.scan()
		assert started.wait(1)
		assert not monitor.ready
		assert not monitor.watching
		future = monitor._scan_future
		assert future is not None
		assert not future.done()
		monitor.scan()
		assert monitor._scan_future is future
		assert len(calls) == 1
	finally:
		release.set()
	future.result(timeout=3)
	monitor.scan()
	assert monitor.ready == {"pending"}
	assert monitor.watching == {"pending": 10}


@pytest.mark.parametrize("action", ["dismiss", "clear_ready"])
def test_completed_scan_cannot_restore_cleared_items(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
	monitor = make_monitor(tmp_path)
	monitor.ready.add("existing")
	monitor.watching["partial"] = 10
	started = threading.Event()
	release = threading.Event()

	def slow_scan(snapshot: DLMon, _directories: tuple[str, ...]) -> None:
		started.set()
		assert release.wait(3)
		snapshot.ready.add("late")

	monkeypatch.setattr(DLMon, "_scan", slow_scan)
	monitor.ticker.force_set(3)
	try:
		monitor.scan()
		assert started.wait(1)
		getattr(monitor, action)()
	finally:
		release.set()
	assert monitor._scan_future is not None
	monitor._scan_future.result(timeout=3)
	monitor.scan()
	assert not monitor.ready
	if action == "dismiss":
		assert not monitor.watching
		assert "partial" in monitor.done


def test_stable_folder_and_archive_become_ready(tmp_path: Path) -> None:
	folder = tmp_path / "album"
	folder.mkdir()
	(folder / "track.flac").write_bytes(b"music")
	archive = tmp_path / "download.zip"
	with zipfile.ZipFile(archive, "w") as output:
		output.writestr("track.mp3", b"music")
	monitor = make_monitor(tmp_path)
	complete_scan(monitor)
	assert set(monitor.watching) == {str(folder), str(archive)}
	assert not monitor.ready
	complete_scan(monitor)
	assert monitor.ready == {str(folder), str(archive)}
	assert not monitor.watching


def test_scan_removes_missing_and_imported_ready_items(tmp_path: Path) -> None:
	monitor = make_monitor(tmp_path)
	remaining = tmp_path / "remaining.zip"
	remaining.write_bytes(b"download")
	imported = tmp_path / "imported.zip"
	imported.write_bytes(b"download")
	monitor.ready = {str(remaining), str(imported), str(tmp_path / "missing.zip")}
	monitor.done.update(monitor.ready)
	monitor.tauon.quick_import_done.append(str(imported))
	monitor.tauon.download_directories.clear()
	complete_scan(monitor)
	assert monitor.ready == {str(remaining)}


def test_growing_folder_waits_until_stable_and_skips_imported_tracks(tmp_path: Path) -> None:
	folder = tmp_path / "album"
	folder.mkdir()
	track = folder / "track.flac"
	track.write_bytes(b"music")
	monitor = make_monitor(tmp_path)
	complete_scan(monitor)
	track.write_bytes(b"more music")
	complete_scan(monitor)
	assert not monitor.ready
	assert str(folder) in monitor.watching
	monitor.pctl.multi_playlist = [SimpleNamespace(playlist_ids=[1, 2])]
	monitor.pctl.master_library[2] = SimpleNamespace(fullpath=str(track))
	complete_scan(monitor)
	assert not monitor.ready


def test_disabled_monitor_does_not_start_scan(tmp_path: Path) -> None:
	monitor = make_monitor(tmp_path)
	monitor.prefs.monitor_downloads = False
	monitor.ticker.force_set(11)
	monitor.scan()
	assert monitor._scan_future is None


def test_scan_recovers_after_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	monitor = make_monitor(tmp_path)
	original_scan = DLMon._scan

	def failed_scan(_snapshot: DLMon, _directories: tuple[str, ...]) -> None:
		error = OSError("download directory unavailable")
		raise error

	monkeypatch.setattr(DLMon, "_scan", failed_scan)
	monitor.ticker.force_set(11)
	monitor.scan()
	assert monitor._scan_future is not None
	with pytest.raises(OSError, match="download directory unavailable"):
		monitor._scan_future.result(timeout=3)
	monitor.scan()
	assert monitor._scan_future is None
	monkeypatch.setattr(DLMon, "_scan", original_scan)
	complete_scan(monitor)


def test_folder_file_scan_walks_once_and_preserves_ratios(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	nested = tmp_path / "album"
	nested.mkdir()
	for name in ("one.flac", "two.mp3", "three.mp3", "cover.jpg", "notes.txt"):
		(nested / name).touch()
	walk = Mock(wraps=os.walk)
	monkeypatch.setattr(t_extra.os, "walk", walk)
	assert t_extra.folder_file_scan(str(tmp_path), {"FLAC", "MP3"}) == 0.6
	walk.assert_called_once_with(str(tmp_path))


def test_folder_file_scan_empty_small_and_hidden_folders(tmp_path: Path) -> None:
	assert t_extra.folder_file_scan(str(tmp_path), {"flac"}) == 0
	(tmp_path / "track.flac").touch()
	(tmp_path / "cover.jpg").touch()
	assert t_extra.folder_file_scan(str(tmp_path), {"flac"}) == 1
	hidden = tmp_path / ".hidden"
	hidden.mkdir()
	(hidden / "track.flac").touch()
	(tmp_path / ".track.flac").touch()
	(tmp_path / "notes.txt").touch()
	assert t_extra.folder_file_scan(str(tmp_path), {"flac"}) == 0.2
