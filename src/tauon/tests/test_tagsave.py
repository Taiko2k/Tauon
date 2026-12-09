# Copyright © 2026, Tauon contributors

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import mutagen
import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_main import StarStore
from tauon.t_modules.t_tagsave import DeferredTagWrites, OpenFiles, path_key, reading
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio


def test_free_file_is_written_now() -> None:
	queue = DeferredTagWrites()
	write = Mock()
	assert queue.run("/m/a.flac", write)
	write.assert_called_once_with()
	assert not queue.files.writing


def test_open_file_is_not_written() -> None:
	files = OpenFiles()
	queue = DeferredTagWrites(files)
	write = Mock()
	files.set_player("/m/a.flac")
	assert not queue.run("/m/a.flac", write)
	with files.reading("/m/b.flac"):
		assert not queue.run("/m/b.flac", write)
	write.assert_not_called()
	# Released once the reader is done
	assert queue.run("/m/b.flac", write)


def test_failed_write_releases_the_file() -> None:
	queue = DeferredTagWrites()
	with pytest.raises(ValueError, match="broken"):
		queue.run("/m/a.flac", Mock(side_effect=ValueError("broken")))
	assert not queue.files.writing


def test_paths_match_however_spelled() -> None:
	files = OpenFiles()
	files.set_player("/m/x/../a.flac")
	assert not files.begin_write("/m//a.flac")
	assert path_key("/m/x/../a.flac") == path_key("/m/a.flac")


def test_player_waits_for_save_in_progress() -> None:
	files = OpenFiles()
	queue = DeferredTagWrites(files)
	started, finish, opened = threading.Event(), threading.Event(), threading.Event()

	def write() -> None:
		started.set()
		finish.wait(2)

	saver = threading.Thread(target=queue.run, args=("/m/a.flac", write))
	saver.start()
	assert started.wait(2)
	player = threading.Thread(target=lambda: (files.set_player("/m/a.flac"), opened.set()))
	player.start()
	assert not opened.wait(0.2)
	finish.set()
	assert opened.wait(2)
	saver.join(2)
	player.join(2)
	assert files.busy() == {path_key("/m/a.flac")}


def test_reading_without_open_files_is_a_no_op() -> None:
	with reading(SimpleNamespace(), "/m/a.flac"):
		pass


def test_queue_retries_skips_open_files_and_keeps_latest() -> None:
	files = OpenFiles()
	queue = DeferredTagWrites(files)
	done: list[str] = []
	files.set_player("/m/a.flac")
	queue.add("/m/a.flac", "lyrics", lambda: done.append("old lyrics"))
	queue.add("/m/a.flac", "rating", lambda: done.append("rating"))
	queue.add("/m/a.flac", "lyrics", lambda: done.append("new lyrics"))

	queue.retry()
	assert done == []
	assert len(queue.pending) == 2

	files.set_player("/m/b.flac")
	queue.retry()
	# The newer lyrics replaced the queued ones and now run after the rating
	assert done == ["rating", "new lyrics"]
	assert not queue.pending


def test_queue_retries_locked_files_then_gives_up_and_drops_failures() -> None:
	queue = DeferredTagWrites()
	queue.add("/m/a.mp3", "lyrics", Mock(side_effect=PermissionError(13, "locked")))
	queue.add("/m/b.mp3", "lyrics", Mock(side_effect=ValueError("broken")))
	queue.retry()
	assert list(queue.pending) == [(path_key("/m/a.mp3"), "lyrics")]
	for _attempt in range(DeferredTagWrites.MAX_TRIES - 1):
		queue.retry()
	assert not queue.pending


def test_discard_and_flush() -> None:
	files = OpenFiles()
	queue = DeferredTagWrites(files)
	done: list[str] = []
	files.set_player("/m/b.m4a")
	queue.add("/m/a.m4a", "lyrics", lambda: done.append("a"))
	queue.add("/m/b.m4a", "lyrics", lambda: done.append("b"))
	queue.add("/m/c.m4a", "rating", lambda: done.append("c"))
	queue.discard("/m/c.m4a", "rating")
	queue.flush()
	# b's file never came free, so it's dropped
	assert done == ["a"]
	assert not queue.pending


def test_tick_retries_in_background_when_open_files_change() -> None:
	files = OpenFiles()
	queue = DeferredTagWrites(files)
	ran = threading.Event()

	files.set_player("/m/a.ogg")
	queue.tick()  # Nothing queued: nothing starts
	queue.add("/m/a.ogg", "lyrics", ran.set)
	queue.tick()
	assert not ran.wait(0.2)

	files.set_player("/m/b.ogg")
	queue.tick()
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
		lyrics="It’s plain", synced="[00:01.00]It’s synced",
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
	("mp3", {"USLT": "[00:01.00]It’s synced"}),
	("m4a", {"©lyr": "[00:01.00]It’s synced"}),
	("wv", {"Lyrics": "[00:01.00]It’s synced"}),
	("flac", {"unsyncedlyrics": "It’s plain", "syncedlyrics": "[00:01.00]It’s synced"}),
	("ogg", {"unsyncedlyrics": "It’s plain", "syncedlyrics": "[00:01.00]It’s synced"}),
	("opus", {"unsyncedlyrics": "It’s plain", "syncedlyrics": "[00:01.00]It’s synced"}),
])
def test_lyrics_written_in_one_save(make_audio: Callable, extension: str, expected: dict[str, str]) -> None:
	path = make_audio(extension)
	tauon = lyric_tauon()
	inode = path.stat().st_ino
	# Non-Latin-1 text used to fail every format but MP3
	assert t_main.Tauon.write_lyric_tags(tauon, lyric_track(path, extension.upper()), (False, True))
	assert read_lyrics(path) == expected
	# Edited in place: links and folder permissions are left alone
	assert path.stat().st_ino == inode
	assert sorted(os.listdir(path.parent)) == [path.name]
	assert tauon.lyrics_ren_mini.to_reload


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
def test_lyrics_saved_through_a_symlink(make_audio: Callable, tmp_path: Path) -> None:
	target = make_audio("flac")
	link = tmp_path / "linked" / "track.flac"
	link.parent.mkdir()
	link.symlink_to(target)
	assert t_main.Tauon.write_lyric_tags(lyric_tauon(), lyric_track(link, "FLAC"), (False,))
	assert link.is_symlink()
	assert read_lyrics(target) == {"unsyncedlyrics": "It’s plain"}


def test_lyrics_wait_while_file_is_open(make_audio: Callable) -> None:
	path = make_audio("flac")
	tauon = lyric_tauon()
	track = lyric_track(path, "FLAC")
	tauon.tag_writes.files.set_player(str(path))
	assert t_main.Tauon.write_lyric_tags(tauon, track, (False, True))
	assert read_lyrics(path) == {}
	key = path_key(path)
	assert set(tauon.tag_writes.pending) == {(key, "lyrics"), (key, "synced lyrics")}

	track.lyrics = "Edited later"
	tauon.tag_writes.files.set_player()
	tauon.tag_writes.retry()
	assert read_lyrics(path) == {"unsyncedlyrics": "Edited later", "syncedlyrics": "[00:01.00]It’s synced"}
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


def test_rating_waits_while_file_is_open(make_audio: Callable) -> None:
	from tauon.t_modules.t_ratings import read_file_rating  # noqa: PLC0415

	path = make_audio("mp3")
	tauon = SimpleNamespace(tag_writes=DeferredTagWrites(), show_message=Mock())
	store = StarStore.__new__(StarStore)
	store.tauon = tauon
	track = SimpleNamespace(fullpath=str(path), filename=path.name, FMPS_Rating=None, POPM=1, modified_time=0)
	with tauon.tag_writes.files.reading(path):
		assert store.write_to_file(track, 8)
		assert read_file_rating(str(path)) == 0
		assert track.FMPS_Rating is None
		tauon.tag_writes.retry()
		assert read_file_rating(str(path)) == 0

	tauon.tag_writes.retry()
	assert read_file_rating(str(path)) == 8
	assert track.FMPS_Rating == 0.8
	assert track.POPM is None
	tauon.show_message.assert_not_called()


def test_non_latin_mp3_lyrics_keep_the_id3v1_tag(make_audio: Callable) -> None:
	path = make_audio("mp3")
	tags = mutagen.id3.ID3(path)
	tags.add(mutagen.id3.TIT2(encoding=3, text="Title"))
	tags.save(path, v1=2)
	track = lyric_track(path, "MP3")
	track.lyrics = "歌詞"
	assert t_main.Tauon.write_lyric_tags(lyric_tauon(), track, (False,))
	assert read_lyrics(path) == {"USLT": "歌詞"}
	with path.open("rb") as file:
		file.seek(-128, os.SEEK_END)
		assert file.read(3) == b"TAG"
