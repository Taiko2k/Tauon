# Copyright © 2026, Tauon contributors

import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import mutagen
import pytest

from tauon.t_modules import t_main, t_tagsave
from tauon.t_modules.t_main import StarStore
from tauon.t_modules.t_tagsave import DeferredTagWrites, FileInUseError, save_tags_by_replace
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio


def refuse_replace(monkeypatch: pytest.MonkeyPatch) -> None:
	"""Behave like Windows with the file open in the player."""
	monkeypatch.setattr(t_tagsave.sys, "platform", "win32")

	def replace(_self: Path, target: Path) -> Path:
		raise PermissionError(13, "Access is denied", str(target))

	monkeypatch.setattr(Path, "replace", replace)


def test_open_reader_keeps_old_file(tmp_path: Path) -> None:
	path = tmp_path / "track.bin"
	path.write_bytes(b"old audio")
	with path.open("rb") as reader:
		save_tags_by_replace(path, lambda staged: staged.write_bytes(b"tags + shifted audio"))
		assert reader.read() == b"old audio"
	assert path.read_bytes() == b"tags + shifted audio"
	assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_keeps_file_mode(tmp_path: Path) -> None:
	path = tmp_path / "track.bin"
	path.write_bytes(b"audio")
	path.chmod(0o640)
	save_tags_by_replace(path, lambda staged: staged.write_bytes(b"tagged"))
	assert path.stat().st_mode & 0o777 == 0o640


def test_refused_replace_raises_in_use_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	path = tmp_path / "track.bin"
	path.write_bytes(b"audio")
	refuse_replace(monkeypatch)
	with pytest.raises(FileInUseError):
		save_tags_by_replace(path, lambda staged: staged.write_bytes(b"tagged"))
	assert path.read_bytes() == b"audio"
	assert list(tmp_path.iterdir()) == [path]


def test_file_changed_during_save_is_not_overwritten(tmp_path: Path) -> None:
	path = tmp_path / "track.bin"
	path.write_bytes(b"audio")

	def edit(staged: Path) -> None:
		staged.write_bytes(b"tagged")
		path.write_bytes(b"someone else's edit")

	with pytest.raises(OSError, match="changed"):
		save_tags_by_replace(path, edit)
	assert path.read_bytes() == b"someone else's edit"
	assert list(tmp_path.iterdir()) == [path]


def in_use_until(free: list[bool], done: list[str], name: str) -> Callable[[], None]:
	def write() -> None:
		if not free[0]:
			raise FileInUseError(13, "in use")
		done.append(name)
	return write


def test_queue_retries_skips_busy_and_keeps_latest() -> None:
	queue = DeferredTagWrites()
	free, done = [False], []
	queue.add("/m/a.flac", "lyrics", in_use_until(free, done, "old lyrics"))
	queue.add("/m/a.flac", "rating", in_use_until(free, done, "rating"))
	queue.add("/m/a.flac", "lyrics", in_use_until(free, done, "new lyrics"))

	queue.retry()
	assert done == []
	assert all(entry.tries == 1 for entry in queue.pending.values())

	free[0] = True
	queue.retry(busy=["/m/a.flac"])
	assert done == []
	assert all(entry.tries == 1 for entry in queue.pending.values())

	queue.retry()
	# The newer lyrics replaced the queued ones and now run after the rating
	assert done == ["rating", "new lyrics"]
	assert not queue.pending


def test_queue_gives_up_and_drops_failures() -> None:
	queue = DeferredTagWrites()
	queue.add("/m/a.mp3", "lyrics", in_use_until([False], [], "x"))
	queue.add("/m/b.mp3", "lyrics", Mock(side_effect=ValueError("broken")))
	queue.retry()
	assert list(queue.pending) == [("/m/a.mp3", "lyrics")]
	for _ in range(DeferredTagWrites.MAX_TRIES - 1):
		queue.retry()
	assert not queue.pending


def test_discard_and_flush() -> None:
	queue = DeferredTagWrites()
	done: list[str] = []
	queue.add("/m/a.m4a", "lyrics", in_use_until([True], done, "a"))
	queue.add("/m/b.m4a", "lyrics", in_use_until([False], done, "b"))
	queue.add("/m/c.m4a", "rating", in_use_until([True], done, "c"))
	queue.discard("/m/c.m4a", "rating")
	queue.flush()
	assert done == ["a"]
	assert not queue.pending


def test_tick_retries_in_background_when_busy_files_change() -> None:
	queue = DeferredTagWrites()
	ran = threading.Event()

	def write() -> None:
		ran.set()

	queue.tick(["/m/a.ogg"])  # Nothing queued: nothing starts
	queue.add("/m/a.ogg", "lyrics", write)
	queue.tick(["/m/a.ogg"])
	assert not ran.wait(0.2)

	queue.tick(["/m/b.ogg"])
	assert ran.wait(2)
	deadline = time.monotonic() + 2
	while queue.running and time.monotonic() < deadline:
		time.sleep(0.01)
	assert not queue.pending


def lyric_tauon() -> SimpleNamespace:
	return SimpleNamespace(
		tag_writes=DeferredTagWrites(),
		lyric_tags_edit=t_main.Tauon.lyric_tags_edit,
		lyrics_ren_mini=SimpleNamespace(to_reload=False),
		show_message=Mock(),
	)


def lyric_track(path: Path, ext: str) -> SimpleNamespace:
	return SimpleNamespace(
		is_network=False, fullpath=str(path), file_ext=ext, artist="A", title="T",
		lyrics="It\u2019s plain", synced="[00:01.00]It\u2019s synced",
	)


def read_lyrics(path: Path) -> dict[str, str]:
	tags = mutagen.File(path).tags
	if path.suffix == ".mp3":
		return {"USLT": tags.getall("USLT")[0].text}
	if path.suffix == ".m4a":
		return {"©lyr": tags["\xa9lyr"][0]}
	if path.suffix == ".wv":
		return {"Lyrics": str(tags["Lyrics"])}
	return {key: tags[key][0] for key in ("unsyncedlyrics", "syncedlyrics") if key in tags}


@pytest.mark.parametrize(("extension", "expected"), [
	# One frame or atom holds both, so the synced text written last wins, as before
	("mp3", {"USLT": "[00:01.00]It\u2019s synced"}),
	("m4a", {"©lyr": "[00:01.00]It\u2019s synced"}),
	("wv", {"Lyrics": "[00:01.00]It\u2019s synced"}),
	("flac", {"unsyncedlyrics": "It\u2019s plain", "syncedlyrics": "[00:01.00]It\u2019s synced"}),
	("ogg", {"unsyncedlyrics": "It\u2019s plain", "syncedlyrics": "[00:01.00]It\u2019s synced"}),
	("opus", {"unsyncedlyrics": "It\u2019s plain", "syncedlyrics": "[00:01.00]It\u2019s synced"}),
])
def test_lyrics_written_in_one_save(make_audio: Callable, extension: str, expected: dict[str, str]) -> None:
	path = make_audio(extension)
	tauon = lyric_tauon()
	inode = path.stat().st_ino
	# Non-Latin-1 text used to fail every format but MP3
	assert t_main.Tauon.write_lyric_tags(tauon, lyric_track(path, extension.upper()), (False, True))
	assert read_lyrics(path) == expected
	assert path.stat().st_ino != inode
	assert tauon.lyrics_ren_mini.to_reload


def test_lyrics_wait_while_file_in_use(make_audio: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
	path = make_audio("flac")
	tauon = lyric_tauon()
	track = lyric_track(path, "FLAC")
	with monkeypatch.context() as patch:
		refuse_replace(patch)
		assert t_main.Tauon.write_lyric_tags(tauon, track, (False, True))
	assert read_lyrics(path) == {}
	assert set(tauon.tag_writes.pending) == {(str(path), "lyrics"), (str(path), "synced lyrics")}

	track.lyrics = "Edited later"
	tauon.tag_writes.retry()
	assert read_lyrics(path) == {"unsyncedlyrics": "Edited later", "syncedlyrics": "[00:01.00]It\u2019s synced"}
	assert not tauon.tag_writes.pending


def test_auto_search_writes_tags_once(monkeypatch: pytest.MonkeyPatch) -> None:
	from tauon.tests.test_lyrics import make_tauon  # noqa: PLC0415

	monkeypatch.setattr(t_main, "lyric_sources", {"API": Mock(return_value=("Plain", "[00:01.00]Synced"))})
	monkeypatch.setattr(t_main, "provides_synced", {"API"})
	monkeypatch.setattr(t_main, "uses_scraping", set())
	tauon = make_tauon(["API"])
	tauon.prefs.save_lyrics_changes_to_files = True
	tauon.write_lyric_tags = Mock()
	track = SimpleNamespace(index=1, artist="Artist", title="Title", lyrics="", synced="")
	t_main.Tauon.get_lyric_fire(tauon, track, True)
	tauon.write_lyric_tags.assert_called_once_with(track, (False, True))
	tauon.write_lyrics.assert_not_called()


def test_rating_waits_while_file_in_use(make_audio: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
	from tauon.t_modules.t_ratings import read_file_rating  # noqa: PLC0415

	path = make_audio("mp3")
	tauon = SimpleNamespace(tag_writes=DeferredTagWrites(), show_message=Mock())
	store = StarStore.__new__(StarStore)
	store.tauon = tauon
	track = SimpleNamespace(fullpath=str(path), filename=path.name, FMPS_Rating=None, POPM=1, modified_time=0)
	with monkeypatch.context() as patch:
		refuse_replace(patch)
		assert store.write_to_file(track, 8)
	assert read_file_rating(str(path)) == 0
	assert track.FMPS_Rating is None

	tauon.tag_writes.retry()
	assert read_file_rating(str(path)) == 8
	assert track.FMPS_Rating == 0.8
	assert track.POPM is None
	tauon.show_message.assert_not_called()
