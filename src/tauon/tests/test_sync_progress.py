"""Sync progress follows successful transfers and clears on every exit."""

# Copyright © 2026, Tauon contributors

import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_activity import collect_activities
from tauon.t_modules.t_main import Tauon
from tauon.tests.test_activity import make_tauon


@pytest.fixture
def sync_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	job = make_tauon()
	destination = tmp_path / "device"
	destination.mkdir()
	tracks = {}
	for index, album in enumerate(("First", "Second"), start=1):
		source = tmp_path / album
		source.mkdir()
		(source / "track.flac").write_bytes(b"music")
		(source / "cover.jpg").write_bytes(b"art")
		(source / "subdirectory").mkdir()
		tracks[index] = SimpleNamespace(
			album=album, bitrate=192, parent_folder_path=source, filename="track.flac", is_cue=False)
	job.pctl.get_track = tracks.__getitem__
	job.convert_playlist = Mock(return_value=[[1], [2]])
	job.prefs = SimpleNamespace(
		transcode_inplace=False, sync_deletes=False, bypass_transcode=True, smart_bypass=False,
		encoder_output=tmp_path / "encoded", transcode_codec="opus", transcode_opus_as=False,
	)
	job.sync_target = SimpleNamespace(text=str(destination))
	job.sync_file_timer = SimpleNamespace(set=Mock(), get=lambda: 0.1)
	job.sync_file_update_timer = SimpleNamespace(set=Mock(), get=lambda: 2)
	job.sync_to_device = lambda playlist: Tauon.sync_to_device(job, playlist)
	job.sync_output_names = lambda tracks: Tauon.sync_output_names(job, tracks)
	job.show_message = Mock()
	job.snapshots = []

	def snapshot() -> None:
		rows = collect_activities(job)
		job.snapshots.append((job.gui.sync_folders_done, job.gui.sync_files_done, rows))

	job.gui.request_frame.side_effect = snapshot
	monkeypatch.setattr(t_main, "encode_folder_name", lambda track: track.album)
	monkeypatch.setattr(t_main.shutil, "disk_usage", lambda _path: (10**12, 0, 10**12))
	return job


def assert_cleared(job: SimpleNamespace) -> None:
	assert job.gui.sync_progress == ""
	assert job.gui.sync_speed == 0
	assert not job.gui.stop_sync
	assert not job.gui.sync_transcode_folder
	assert not job.gui.sync_transcode_failed
	assert job.gui.sync_folders_total == job.gui.sync_folders_done == 0
	assert job.gui.sync_files_total == job.gui.sync_files_done == 0


def test_copy_counts_artwork_and_resets_current_folder(sync_job: SimpleNamespace) -> None:
	Tauon.auto_sync_thread(sync_job, 0)
	destination = Path(sync_job.sync_target.text)
	for album in ("First", "Second"):
		assert (destination / album / "track.flac").read_bytes() == b"music"
		assert (destination / album / "cover.jpg").read_bytes() == b"art"
		assert not (destination / album / "subdirectory").exists()
	rows = [rows[0] for folders, files, rows in sync_job.snapshots if rows]
	assert any(row.progress == 0 and row.folder_progress == 0.5 for row in rows)
	assert any(row.progress == 0.5 and row.folder_progress == 0 for row in rows)
	assert any(row.progress == 1 and row.folder_progress == 1 for row in rows)
	sync_job.show_message.assert_called_once_with("Sync completed", mode="done")
	assert_cleared(sync_job)


def test_existing_folders_are_excluded_from_total(sync_job: SimpleNamespace) -> None:
	shutil.copytree(sync_job.pctl.get_track(1).parent_folder_path, Path(sync_job.sync_target.text) / "First")
	Tauon.auto_sync_thread(sync_job, 0)
	assert any(rows and rows[0].overall_count == "1 / 1 folders" for folders, files, rows in sync_job.snapshots)
	sync_job.show_message.assert_called_once_with("Sync completed", mode="done")


def test_cancel_between_files_does_not_finish_folder(
		sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
	real_copy = t_main.shutil.copyfile
	copies = []

	def cancel_after_copy(source: Path, destination: Path) -> None:
		real_copy(source, destination)
		copies.append(destination)
		sync_job.gui.stop_sync = True

	monkeypatch.setattr(t_main.shutil, "copyfile", cancel_after_copy)
	Tauon.auto_sync_thread(sync_job, 0)
	assert len(copies) == 1
	assert max(folders for folders, files, rows in sync_job.snapshots) == 0
	assert max(files for folders, files, rows in sync_job.snapshots) == 1
	sync_job.show_message.assert_called_once_with("Sync canceled", mode="warning")
	assert_cleared(sync_job)


def test_failed_copy_does_not_count_file_or_folder(
		sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
	monkeypatch.setattr(t_main.shutil, "copyfile", Mock(side_effect=OSError("Device disconnected")))
	Tauon.auto_sync_thread(sync_job, 0)
	assert max(folders for folders, files, rows in sync_job.snapshots) == 0
	assert max(files for folders, files, rows in sync_job.snapshots) == 0
	sync_job.show_message.assert_called_once_with("Sync finished with errors", mode="warning")
	assert_cleared(sync_job)


@pytest.mark.parametrize("retry_fails", [False, True])
def test_invalid_filename_retry_counts_only_success(
		sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, retry_fails: bool,
) -> None:
	sync_job.convert_playlist.return_value = [[1]]
	source = Path(sync_job.pctl.get_track(1).parent_folder_path)
	(source / "track.flac").rename(source / "track?.flac")
	real_copy = t_main.shutil.copyfile

	def copy_with_name_restriction(source: Path, destination: Path) -> None:
		if "?" in destination.name:
			raise OSError(22, "Invalid argument")
		if retry_fails and destination.name.startswith("track_.flac"):
			raise OSError(5, "Device disconnected during retry")
		real_copy(source, destination)

	monkeypatch.setattr(t_main.shutil, "copyfile", copy_with_name_restriction)
	Tauon.auto_sync_thread(sync_job, 0)
	assert max(files for folders, files, rows in sync_job.snapshots) == (1 if retry_fails else 2)
	assert max(folders for folders, files, rows in sync_job.snapshots) == (0 if retry_fails else 1)
	assert_cleared(sync_job)


def test_low_space_does_not_report_completion(sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_main.shutil, "disk_usage", lambda _path: (100, 100, 0))
	Tauon.auto_sync_thread(sync_job, 0)
	sync_job.show_message.assert_called_once_with("Sync aborted! Low disk space on target device", mode="warning")
	assert_cleared(sync_job)


def test_missing_source_does_not_count_as_complete(sync_job: SimpleNamespace) -> None:
	sync_job.pctl.get_track(1).parent_folder_path = Path(sync_job.sync_target.text) / "missing"
	Tauon.auto_sync_thread(sync_job, 0)
	assert max(folders for folders, files, rows in sync_job.snapshots) == 1
	assert sync_job.show_message.call_args.args == ("Sync finished with errors",)
	assert_cleared(sync_job)


@pytest.mark.parametrize("target", ["", "missing"])
def test_invalid_target_clears_state(sync_job: SimpleNamespace, target: str) -> None:
	sync_job.sync_target.text = target
	Tauon.auto_sync_thread(sync_job, 0)
	assert sync_job.show_message.call_count == 1
	sync_job.convert_playlist.assert_not_called()
	assert_cleared(sync_job)


def test_unexpected_error_clears_state(sync_job: SimpleNamespace) -> None:
	sync_job.convert_playlist.side_effect = OSError("Device disappeared")
	Tauon.auto_sync_thread(sync_job, 0)
	sync_job.show_message.assert_called_once_with("Sync failed", mode="error")
	assert_cleared(sync_job)


def test_folder_deletion_runs_before_transfer(sync_job: SimpleNamespace) -> None:
	sync_job.prefs.sync_deletes = True
	unwanted = Path(sync_job.sync_target.text) / "Unwanted"
	unwanted.mkdir()
	(unwanted / "old.flac").write_bytes(b"old")
	Tauon.auto_sync_thread(sync_job, 0)
	assert not unwanted.exists()
	sync_job.show_message.assert_called_once_with("Sync completed", mode="done")


@pytest.mark.parametrize("outcome", ["success", "cancel", "failure"])
def test_transcode_and_copy_share_sync_folder_totals(
		sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
	sync_job.prefs.bypass_transcode = False
	sync_job.queue_transcode = lambda folders: Tauon.queue_transcode(sync_job, folders)
	encoding_rows = []

	real_sleep = time.sleep
	sync_thread = threading.current_thread()

	def finish_encoding(seconds: float) -> None:
		# The patch is process wide, and threads left by other tests sleep too
		if threading.current_thread() is not sync_thread:
			real_sleep(seconds)
			return
		track = sync_job.pctl.get_track(sync_job.transcode_list[0][0])
		sync_job.gui.transcoding_batch_total = 1
		sync_job.gui.transcoding_batch_done = 0 if outcome == "failure" else 1
		encoding_rows.append(collect_activities(sync_job)[0])
		output = sync_job.prefs.encoder_output / track.album
		output.mkdir(parents=True)
		if outcome != "failure":
			(output / "track.opus").write_bytes(b"encoded")
		if outcome == "cancel":
			sync_job.top_panel.activity.cancel("sync")
		Tauon.finish_transcode(sync_job)

	monkeypatch.setattr(t_main.time, "sleep", finish_encoding)
	Tauon.auto_sync_thread(sync_job, 0)
	assert [row.progress for row in encoding_rows] == ([0, 0.5] if outcome == "success" else [0] if outcome == "cancel" else [0, 0])
	assert all(row.folder_count == "Transcoding…" for row in encoding_rows)
	if outcome == "cancel":
		assert not (Path(sync_job.sync_target.text) / "First").exists()
		sync_job.show_message.assert_called_once_with("Sync canceled", mode="warning")
	elif outcome == "failure":
		assert not (Path(sync_job.sync_target.text) / "First").exists()
		sync_job.show_message.assert_called_once_with("Sync finished with errors", mode="warning")
	else:
		sync_job.show_message.assert_called_once_with("Sync completed", mode="done")
		assert any(rows and rows[0].progress == 1 for folders, files, rows in sync_job.snapshots)
	assert_cleared(sync_job)


def copied_names(monkeypatch: pytest.MonkeyPatch) -> list[str]:
	real_copy = t_main.shutil.copyfile
	names: list[str] = []

	def record(source: Path, destination: Path) -> None:
		names.append(Path(source).name)
		real_copy(source, destination)

	monkeypatch.setattr(t_main.shutil, "copyfile", record)
	return names


def test_partial_folder_gets_only_missing_files(sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	sync_job.convert_playlist.return_value = [[1]]
	device = Path(sync_job.sync_target.text) / "First"
	device.mkdir()
	(device / "track.flac").write_bytes(b"music")
	(device / "cover.jpg.tauon-part").write_bytes(b"a")
	names = copied_names(monkeypatch)
	Tauon.auto_sync_thread(sync_job, 0)
	assert names == ["cover.jpg"]
	assert (device / "cover.jpg").read_bytes() == b"art"
	assert sorted(p.name for p in device.iterdir()) == ["cover.jpg", "track.flac"]
	sync_job.show_message.assert_called_once_with("Sync completed", mode="done")


def test_existing_name_is_not_copied_again(sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	sync_job.convert_playlist.return_value = [[1]]
	source = Path(sync_job.pctl.get_track(1).parent_folder_path)
	(source / "track.cue").write_bytes(b"sheet")
	device = Path(sync_job.sync_target.text) / "First"
	device.mkdir()
	# An earlier transcoded copy and a different-size cover both count as present
	(device / "track.opus").write_bytes(b"encoded")
	(device / "cover.jpg").write_bytes(b"other art")
	names = copied_names(monkeypatch)
	Tauon.auto_sync_thread(sync_job, 0)
	# Only audio matches across extensions
	assert names == ["track.cue"]
	assert not (device / "track.flac").exists()


def test_sanitized_name_counts_as_present(sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	sync_job.convert_playlist.return_value = [[1]]
	source = Path(sync_job.pctl.get_track(1).parent_folder_path)
	(source / "track.flac").rename(source / "track?.flac")
	device = Path(sync_job.sync_target.text) / "First"
	device.mkdir()
	(device / "track_.flac").write_bytes(b"music")
	(device / "cover.jpg").write_bytes(b"art")
	names = copied_names(monkeypatch)
	Tauon.auto_sync_thread(sync_job, 0)
	assert names == []
	sync_job.show_message.assert_called_once_with("Sync completed", mode="done")


@pytest.fixture
def transcode_job(sync_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	"""One album of three tracks synced through transcoding."""
	sync_job.prefs.bypass_transcode = False
	source = Path(sync_job.pctl.get_track(1).parent_folder_path)
	tracks = {
		index: SimpleNamespace(album="First", bitrate=900, parent_folder_path=source, filename=f"{name}.flac", is_cue=False)
		for index, name in ((1, "a"), (2, "b"), (3, "c"))}
	sync_job.pctl.get_track = tracks.__getitem__
	sync_job.convert_playlist.return_value = [[1, 2, 3]]
	sync_job.queued = []

	def queue(folders: list[list[int]]) -> None:
		batch = folders[0]
		assert batch is sync_job.gui.sync_transcode_folder
		sync_job.queued.append((list(batch), sync_job.gui.sync_transcode_name))
		output = sync_job.prefs.encoder_output / sync_job.gui.sync_transcode_name
		shutil.rmtree(output, ignore_errors=True)
		output.mkdir(parents=True)
		for track in batch:
			(output / (Path(tracks[track].filename).stem + ".opus")).write_bytes(b"encoded")
		(output / "cover.jpg").write_bytes(b"thumb")

	sync_job.queue_transcode = queue
	return sync_job


def test_transcode_only_tracks_missing_on_device(transcode_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	device = Path(transcode_job.sync_target.text) / "First"
	device.mkdir()
	(device / "a.opus").write_bytes(b"old")
	(device / "c.opus").write_bytes(b"old")
	names = copied_names(monkeypatch)
	Tauon.auto_sync_thread(transcode_job, 0)
	assert transcode_job.queued == [([2], "First")]
	assert sorted(names) == ["b.opus", "cover.jpg"]
	assert (device / "a.opus").read_bytes() == b"old"
	transcode_job.show_message.assert_called_once_with("Sync completed", mode="done")
	assert transcode_job.gui.sync_transcode_name is None


def test_complete_transcoded_folder_is_skipped(transcode_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	device = Path(transcode_job.sync_target.text) / "First"
	device.mkdir()
	for name in ("a", "b", "c"):
		(device / f"{name}.opus").write_bytes(b"old")
	names = copied_names(monkeypatch)
	Tauon.auto_sync_thread(transcode_job, 0)
	assert transcode_job.queued == []
	assert names == []
	transcode_job.show_message.assert_called_once_with("Sync completed", mode="done")


def test_cached_transcode_is_reused_when_it_has_the_missing_tracks(
		transcode_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
	cache = transcode_job.prefs.encoder_output / "First"
	cache.mkdir(parents=True)
	(cache / "a.opus").write_bytes(b"encoded")
	(cache / "b.opus").write_bytes(b"encoded")
	(cache / "c.opus").write_bytes(b"encoded")
	device = Path(transcode_job.sync_target.text) / "First"
	device.mkdir()
	(device / "a.opus").write_bytes(b"old")
	names = copied_names(monkeypatch)
	Tauon.auto_sync_thread(transcode_job, 0)
	assert transcode_job.queued == []
	assert sorted(names) == ["b.opus", "c.opus"]


def test_incomplete_cache_is_transcoded_again(transcode_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	cache = transcode_job.prefs.encoder_output / "First"
	cache.mkdir(parents=True)
	(cache / "a.opus").write_bytes(b"encoded")
	names = copied_names(monkeypatch)
	Tauon.auto_sync_thread(transcode_job, 0)
	assert transcode_job.queued == [([1, 2, 3], "First")]
	assert sorted(names) == ["a.opus", "b.opus", "c.opus", "cover.jpg"]


def test_codec_change_does_not_sync_a_second_copy(transcode_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	device = Path(transcode_job.sync_target.text) / "First"
	device.mkdir()
	for name in ("a", "b"):
		(device / f"{name}.mp3").write_bytes(b"old")
	names = copied_names(monkeypatch)
	Tauon.auto_sync_thread(transcode_job, 0)
	assert transcode_job.queued == [([3], "First")]
	assert sorted(names) == ["c.opus", "cover.jpg"]


def test_empty_file_counts_as_missing(transcode_job: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
	device = Path(transcode_job.sync_target.text) / "First"
	device.mkdir()
	(device / "a.opus").write_bytes(b"old")
	(device / "b.opus").write_bytes(b"old")
	(device / "c.opus").write_bytes(b"")
	Tauon.auto_sync_thread(transcode_job, 0)
	assert transcode_job.queued == [([3], "First")]
	assert (device / "c.opus").read_bytes() == b"encoded"

