# Copyright © 2026, Tauon contributors

import os
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import Mock

import mutagen
import pytest
from mutagen.id3 import ID3, POPM, TXXX

from tauon.t_modules.t_extra import StarRecord
from tauon.t_modules.t_main import StarStore, TrackClass
from tauon.t_modules.t_ratings import (
	POPM_EMAIL,
	fmps_to_rating,
	parse_fmps,
	popm_to_rating,
	rating_to_popm,
	read_file_rating,
	tag_rating,
	write_file_rating,
)
from tauon.t_modules.t_tagsave import DeferredTagWrites
from tauon.t_modules.t_tagscan import read_id3_tags
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio


def test_conversions() -> None:
	assert [popm_to_rating(v) for v in (0, 1, 2, 64, 65, 128, 196, 255)] == [0, 2, 4, 4, 6, 6, 8, 10]
	assert [rating_to_popm(r) for r in range(11)] == [0, 1, 1, 64, 64, 128, 128, 196, 196, 255, 255]
	assert fmps_to_rating(0.7) == 7
	assert fmps_to_rating(1.5) == 0
	assert parse_fmps("0,6") == 0.6
	assert parse_fmps(b"0.3") == 0.3
	assert parse_fmps("bad") is None
	assert parse_fmps("2") is None
	# FMPS wins over POPM, POPM fills in when FMPS is missing
	assert tag_rating(0.4, 255) == 4
	assert tag_rating(None, 196) == 8
	assert tag_rating(None, None) == 0


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv", "wav", "aiff"])
def test_write_read_clear_roundtrip(make_audio: Callable, extension: str) -> None:
	path = str(make_audio(extension))
	write_file_rating(path, 7)
	assert read_file_rating(path) == 7
	tags = mutagen.File(path).tags
	if extension in ("mp3", "wav", "aiff"):
		assert tags.getall("TXXX:FMPS_RATING")[0].text == ["0.70"]
		[frame] = tags.getall("POPM")
		assert (frame.email, frame.rating) == (POPM_EMAIL, 196)
	write_file_rating(path, 0)
	assert read_file_rating(path) == 0
	tags = mutagen.File(path).tags
	if extension in ("mp3", "wav", "aiff"):
		assert not tags.getall("POPM")
		assert not tags.getall("TXXX:FMPS_RATING")


def test_preserve_mtime(make_audio: Callable) -> None:
	path = str(make_audio("mp3"))
	stamp = os.stat(path).st_mtime_ns
	write_file_rating(path, 8)
	assert os.stat(path).st_mtime_ns != stamp  # a plain write updates it
	before = os.stat(path).st_mtime_ns
	write_file_rating(path, 0, preserve_mtime=True)
	assert read_file_rating(path) == 0  # the save still happened
	assert os.stat(path).st_mtime_ns == before


def test_existing_popm_frame_is_updated_in_place(make_audio: Callable) -> None:
	path = make_audio("mp3")
	tags = ID3()
	tags.add(POPM(email="other@app", rating=64, count=42))
	tags.save(path)
	write_file_rating(str(path), 10)
	frames = ID3(path).getall("POPM")
	assert [(f.email, f.rating, f.count) for f in frames] == [("other@app", 255, 42)]


def test_read_prefers_fmps_then_popm(make_audio: Callable) -> None:
	path = make_audio("mp3")
	tags = ID3()
	tags.add(POPM(email="x", rating=255, count=0))
	tags.save(path)
	assert read_file_rating(str(path)) == 10
	tags = ID3(path)
	tags.add(TXXX(desc="FMPS_RATING", text=["0.3"]))
	tags.save(path)
	assert read_file_rating(str(path)) == 3


def test_scan_ignores_malformed_fmps(make_audio: Callable) -> None:
	path = make_audio("mp3")
	tags = ID3()
	tags.add(TXXX(desc="FMPS_RATING", text=["five"]))
	tags.add(POPM(email="x", rating=128, count=0))
	tags.save(path)
	tags = ID3(path)
	tags.add(TXXX(desc="REPLAYGAIN_TRACK_GAIN", text=["-3 dB"]))
	track = TrackClass()
	read_id3_tags(tags, track)
	# Parsing carried on past the bad value
	assert track.replaygain_track_gain == -3
	assert track.FMPS_Rating is None
	assert tag_rating(track.FMPS_Rating, track.POPM) == 6


def make_track(**fields: object) -> SimpleNamespace:
	values = {
		"index": 1, "artist": "A", "title": "T", "filename": "t.mp3", "fullpath": "/music/t.mp3",
		"is_network": False, "is_cue": False, "is_embed_cue": False, "FMPS_Rating": None, "POPM": None,
		"format": "MP3",
	}
	values.update(fields)
	return SimpleNamespace(**values)


def make_store(track: SimpleNamespace, *, read: bool = True, write: bool | None = None) -> StarStore:
	prefs = SimpleNamespace(read_ratings=read, write_ratings=write, preserve_rating_mtime=False)
	gui = SimpleNamespace(
		message_box=False, message_mode="info", message_box_confirm_callback=None,
		message_box_no_callback=None, message_box_confirm_reference=())
	tauon = SimpleNamespace(
		prefs=prefs, after_scan=[], gui=gui, show_message=Mock(), server_sync=Mock(), tag_writes=DeferredTagWrites())
	pctl = SimpleNamespace(master_library={track.index: track}, get_track=lambda _index: track)
	return StarStore(tauon=tauon, pctl=pctl)


def test_scan_fills_unrated_but_keeps_local_rating() -> None:
	track = make_track(FMPS_Rating=0.8)
	store = make_store(track)
	store.adopt_file_rating(track)
	assert store.get_rating(1) == 8

	track.FMPS_Rating = 0.2
	store.adopt_file_rating(track)
	assert store.get_rating(1) == 8


@pytest.mark.parametrize("fields", [{"is_cue": True}, {"is_network": True}, {"is_embed_cue": True}])
def test_scan_skips_tracks_that_share_or_lack_a_file(fields: dict) -> None:
	track = make_track(POPM=255, **fields)
	store = make_store(track)
	store.adopt_file_rating(track)
	assert store.get_rating(1) == 0


def test_scan_reading_can_be_turned_off() -> None:
	track = make_track(POPM=255)
	store = make_store(track, read=False)
	store.adopt_file_rating(track)
	assert store.get_rating(1) == 0


def test_rescan_merge_keeps_file_rating_unless_rated_locally() -> None:
	track = make_track(FMPS_Rating=0.6)
	store = make_store(track)
	store.adopt_file_rating(track)
	store.merge(1, StarRecord(playtime=30, rating=0))
	assert store.get_rating(1) == 6
	store.merge(1, StarRecord(playtime=5, rating=9))
	assert store.get_rating(1) == 9


def test_unset_preference_asks_once_and_writes_pending_on_yes(monkeypatch: pytest.MonkeyPatch) -> None:
	written = []
	monkeypatch.setattr("tauon.t_modules.t_main.write_file_rating", lambda path, value, preserve_mtime=False: written.append((path, value)))
	monkeypatch.setattr("os.path.getmtime", lambda _path: 0)
	track = make_track()
	store = make_store(track)
	store.set_rating(1, 6, write=True)
	assert store.tauon.show_message.call_count == 1
	assert written == []
	# Rating again while the box is up doesn't stack another box
	store.tauon.gui.message_box = True
	store.tauon.gui.message_mode = "confirm"
	store.set_rating(1, 8, write=True)
	assert store.tauon.show_message.call_count == 1
	store.tauon.gui.message_box_confirm_callback()
	assert store.prefs.write_ratings is True
	assert written == [("/music/t.mp3", 8)]


def test_declining_turns_writing_off() -> None:
	track = make_track()
	store = make_store(track)
	store.set_rating(1, 6, write=True)
	store.tauon.gui.message_box_no_callback()
	assert store.prefs.write_ratings is False
	assert store.pending_writes == []


def test_cue_tracks_are_never_written_or_asked(monkeypatch: pytest.MonkeyPatch) -> None:
	written = []
	monkeypatch.setattr("tauon.t_modules.t_main.write_file_rating", lambda *args: written.append(args))
	track = make_track(is_cue=True)
	for setting in (None, True):
		store = make_store(track, write=setting)
		store.set_rating(1, 6, write=True)
		store.tauon.show_message.assert_not_called()
	assert written == []


def rating_keys(path: str) -> list[str]:
	"""Every tag key in the file that holds a rating."""
	tags = mutagen.File(path).tags
	return [key for key in tags.keys() if "fmps_rating" in key.lower() or key.startswith("POPM")]  # noqa: SIM118


@pytest.mark.parametrize("extension", ["mp3", "flac", "ogg", "opus", "m4a", "wv", "wav", "aiff"])
def test_unrating_with_writing_on_removes_rating_tags(make_audio: Callable, extension: str) -> None:
	path = str(make_audio(extension))
	track = make_track(fullpath=path, filename=path, format=extension.upper())
	store = make_store(track, write=True)
	store.set_rating(1, 8, write=True)
	assert rating_keys(path)
	assert read_file_rating(path) == 8
	store.set_rating(1, 0, write=True)
	assert rating_keys(path) == []
	assert read_file_rating(path) == 0
	store.tauon.show_message.assert_not_called()


def test_unrating_also_removes_other_apps_popm(make_audio: Callable) -> None:
	path = make_audio("mp3")
	tags = ID3()
	tags.add(POPM(email="other@app", rating=196, count=7))
	tags.add(TXXX(desc="FMPS_RATING", text=["0.8"]))
	tags.save(path)
	track = make_track(fullpath=str(path))
	store = make_store(track, write=True)
	store.set_rating(1, 0, write=True)
	assert rating_keys(str(path)) == []
