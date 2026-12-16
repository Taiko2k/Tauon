"""Audio format detection from file headers rather than trusting filename extensions (#1362)."""
# Copyright © 2026, Tauon contributors

from __future__ import annotations

import io
import logging
import os

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"

import shutil
import struct
import subprocess
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING

import mutagen
import pytest
from mutagen.id3 import ID3, TALB, TIT2, TPE1

from tauon.t_modules import t_main
from tauon.t_modules.t_db_state import snapshot_database
from tauon.t_modules.t_ratings import read_file_rating, write_file_rating
from tauon.t_modules.t_tagedit import TagDocument, TagEditSession
from tauon.t_modules.t_tagscan import (
	detect_audio_format,
	format_matches_extension,
	mismatched_extension,
	open_mutagen_file,
)

if TYPE_CHECKING:
	from pathlib import Path

FFMPEG = shutil.which("ffmpeg")

TITLE = "Real Title"
ARTIST = "Real Artist"
ALBUM = "Real Album"
META = {"title": TITLE, "artist": ARTIST, "album": ALBUM}
FORMATS: dict[str, tuple[list[str], int]] = {
	"flac": ([], 44100),
	"mp3": ([], 44100),
	"opus": ([], 48000),
	"ogg": (["-c:a", "vorbis", "-strict", "experimental", "-ac", "2"], 44100),
	"m4a": ([], 44100),
	"wav": ([], 44100),
	"wv": ([], 44100),
	"aiff": ([], 44100),
	"wma": (["-c:a", "wmav2"], 44100),
	"tta": ([], 44100),
	"aac": (["-f", "adts"], 44100),
}


def encode_audio(path: Path, rate: int, args: list[str], meta: dict[str, str] | None) -> bool:
	"""Create a short sine audio file with ffmpeg; False if unavailable or unsupported."""
	if FFMPEG is None:
		return False
	cmd = [FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5", "-ar", str(rate)]
	if meta is None:
		cmd += ["-map_metadata", "-1", "-fflags", "+bitexact", "-flags:a", "+bitexact"]
	else:
		for key, value in meta.items():
			cmd += ["-metadata", f"{key}={value}"]
	result = subprocess.run([*cmd, *args, "-y", str(path)], capture_output=True, check=False)
	return result.returncode == 0 and path.exists()


@pytest.fixture(scope="module")
def sample_files(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
	if FFMPEG is None:
		pytest.skip("ffmpeg is needed to generate audio files")
	folder = tmp_path_factory.mktemp("formats")
	files: dict[str, Path] = {}
	for ext, (args, rate) in FORMATS.items():
		path = folder / f"sample.{ext}"
		if encode_audio(path, rate, args, META):
			if ext == "aiff":
				audio = mutagen.File(path)
				assert audio is not None
				if audio.tags is None:
					audio.add_tags()
				audio.tags.add(TIT2(encoding=3, text=[TITLE]))
				audio.tags.add(TPE1(encoding=3, text=[ARTIST]))
				audio.tags.add(TALB(encoding=3, text=[ALBUM]))
				audio.save()
			files[ext] = path
	raw_mp3 = folder / "raw.mp3"
	if encode_audio(raw_mp3, 44100, ["-id3v2_version", "0"], None):
		assert raw_mp3.read_bytes()[:1] == b"\xff"
		files["raw_mp3"] = raw_mp3
	vbr_mp3 = folder / "vbr.mp3"
	if encode_audio(vbr_mp3, 44100, ["-q:a", "2"], META):
		files["vbr_mp3"] = vbr_mp3
	return files


def scan_track(path: Path, *, vid: set[str] | None = None, gme: set[str] | None = None) -> t_main.TrackClass:
	"""Run Tauon.tag_scan on path with minimal owner state."""
	owner = object.__new__(t_main.Tauon)
	owner.formats = SimpleNamespace(GME=gme or set(), VID=vid or set(), MOD=set())
	owner.gme, owner.mpt = None, None
	owner.pctl = SimpleNamespace(track_queue=[])
	owner.prefs = SimpleNamespace(artist_joiner="; ", artist_split_separators=[])
	owner.star_store = SimpleNamespace(adopt_file_rating=lambda _track: None)
	owner.windows = False
	owner.get_ffprobe = lambda: "ffprobe"
	track = t_main.TrackClass()
	track.fullpath = str(path)
	track.filename = path.name
	assert owner.tag_scan(track) is track
	return track


def make_id3v2_header(payload: bytes = b"") -> bytes:
	"""Build a minimal valid ID3v2.3 header wrapping payload."""
	size = len(payload)
	syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
	return b"ID3\x03\x00\x00" + syncsafe + payload


def test_format_matches_extension_aliases() -> None:
	assert format_matches_extension("FLAC", "flac") is True
	assert format_matches_extension("FLAC", ".FLAC") is True
	assert format_matches_extension("FLAC", "mp3") is False
	assert format_matches_extension("MP3", "mp2") is True
	assert format_matches_extension("WAV", "wave") is True
	assert format_matches_extension("AIFF", "aif") is True
	assert format_matches_extension("AIFF", "aifc") is True
	assert format_matches_extension("OGG", "oga") is True
	assert format_matches_extension("OGG", "opus") is False
	assert format_matches_extension("OPUS", "ogg") is True
	assert format_matches_extension("OPUS", "oga") is True
	assert format_matches_extension("M4A", "m4b") is True
	assert format_matches_extension("M4A", "mp4") is True
	assert format_matches_extension("M4A", "aac") is False
	assert format_matches_extension("WMA", "asf") is True
	assert format_matches_extension("AAC", "m4a") is False


def test_detect_audio_format_synthetic_headers_and_rejections(tmp_path: Path) -> None:
	cases = [
		("ape.mp3", b"MAC " + b"\x00" * 64, "APE"),
		("dsf.mp3", b"DSD " + b"\x00" * 64, "DSF"),
		("dff.mp3", b"FRM8" + b"\x00" * 8 + b"DSD " + b"\x00" * 48, "DFF"),
		("tta2.mp3", b"TTA2" + b"\x00" * 48, "TTA"),
		("id3_flac.mp3", make_id3v2_header(b"\x00" * 32) + b"fLaC" + b"\x00" * 32, "FLAC"),
		("id3_tta.mp3", make_id3v2_header(b"\x00" * 16) + b"TTA1" + b"\x00" * 32, "TTA"),
		("id3_wv.mp3", make_id3v2_header(b"\x00" * 16) + b"wvpk" + b"\x00" * 32, "WV"),
		("compat_mp4.mp3", struct.pack(">I4s4sI4s", 20, b"ftyp", b"xxxx", 0, b"M4A ") + b"\x00" * 16, "M4A"),
		# Non-audio or unsupported containers must return None
		("qt.mov", struct.pack(">I4s4sI4s", 20, b"ftyp", b"qt  ", 0, b"qt  ") + b"\x00" * 16, None),
		("img.avif", struct.pack(">I4s4sI4s", 20, b"ftyp", b"avif", 0, b"mif1") + b"\x00" * 16, None),
		("vid.avi", b"RIFF\x24\x00\x00\x00AVI " + b"\x00" * 48, None),
		("theora.ogv", b"OggS" + b"\x00" * 22 + b"\x01\x10\x80theora" + b"\x00" * 32, None),
		("ogg_flac.oga", b"OggS" + b"\x00" * 22 + b"\x01\x10\x7fFLAC" + b"\x00" * 32, None),
		("truncated_id3.mp3", b"ID3\x03\x00\x00\x00\x00\x02\x00" + b"\x00" * 20, None),
		("id3_garbage.mp3", make_id3v2_header(b"\x00" * 8) + bytes(range(64)), None),
		("empty.mp3", b"", None),
		("garbage.flac", bytes(range(256)) * 4, None),
	]
	for name, data, expected in cases:
		path = tmp_path / name
		path.write_bytes(data)
		assert detect_audio_format(path) == expected, f"failed for {name}"

	assert detect_audio_format(tmp_path / "does_not_exist.flac") is None


@pytest.mark.parametrize(
	"case",
	[
		("flac", "FLAC", "mp3", True),
		("flac", "FLAC", "wav", True),
		("flac", "FLAC", "opus", True),
		("flac", "FLAC", "m4a", True),
		("mp3", "MP3", "flac", True),
		("mp3", "MP3", "wav", True),
		("mp3", "MP3", "m4a", True),
		("mp3", "MP3", "opus", True),
		("vbr_mp3", "MP3", "flac", True),
		("raw_mp3", "MP3", "flac", False),
		("raw_mp3", "MP3", "wav", False),
		("raw_mp3", "MP3", "m4a", False),
		("opus", "OPUS", "flac", True),
		("opus", "OPUS", "mp3", True),
		("ogg", "OGG", "flac", True),
		("ogg", "OGG", "mp3", True),
		("ogg", "OGG", "opus", True),
		("m4a", "M4A", "flac", True),
		("m4a", "M4A", "mp3", True),
		("m4a", "M4A", "aac", True),
		("wav", "WAV", "flac", True),
		("wav", "WAV", "mp3", True),
		("wv", "WV", "flac", True),
		("wv", "WV", "mp3", True),
		("aiff", "AIFF", "flac", True),
		("aiff", "AIFF", "mp3", True),
		("wma", "WMA", "flac", True),
		("wma", "WMA", "mp3", True),
		("tta", "TTA", "flac", True),
		("tta", "TTA", "mp3", True),
		("aac", "AAC", "flac", False),
		("aac", "AAC", "mp3", False),
	],
)
def test_tag_scan_reads_mismatched_extension_and_logs_warning(
	sample_files: dict[str, Path],
	tmp_path: Path,
	caplog: pytest.LogCaptureFixture,
	case: tuple[str, str, str, bool],
) -> None:
	source_key, expected_format, wrong_ext, has_tags = case
	if source_key not in sample_files:
		pytest.skip(f"ffmpeg could not encode {source_key}")
	misnamed = tmp_path / f"{source_key}_as_{wrong_ext}.{wrong_ext}"
	shutil.copy(sample_files[source_key], misnamed)

	with caplog.at_level(logging.WARNING):
		track = scan_track(misnamed)

	assert track.format == expected_format
	assert track.length == pytest.approx(0.5, abs=0.15)
	assert track.samplerate == (48000 if expected_format == "OPUS" else 44100)
	assert track.bitrate > 0
	if has_tags:
		assert track.title == TITLE
		assert track.artist == ARTIST
	assert any(
		rec.levelno == logging.WARNING and f".{wrong_ext}" in rec.message and expected_format in rec.message
		for rec in caplog.records
	)


def test_tag_scan_detects_padded_raw_mp3_and_id3_wrapped_flac(
	sample_files: dict[str, Path], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
	# Zero-padded raw MP3 with wrong extension
	padded = tmp_path / "padded.flac"
	padded.write_bytes(b"\x00" * 512 + sample_files["raw_mp3"].read_bytes())
	with caplog.at_level(logging.WARNING):
		track = scan_track(padded)
	assert track.format == "MP3"
	assert track.samplerate == 44100
	assert track.length == pytest.approx(0.5, abs=0.15)

	# FLAC wrapped with a leading ID3v2 tag and renamed to .mp3
	id3_flac = tmp_path / "wrapped.mp3"
	id3_flac.write_bytes(make_id3v2_header(b"\x00" * 4096) + sample_files["flac"].read_bytes())
	caplog.clear()
	with caplog.at_level(logging.WARNING):
		track = scan_track(id3_flac)
	assert track.format == "FLAC"
	assert track.title == TITLE
	assert track.artist == ARTIST
	assert track.samplerate == 44100
	assert track.length == pytest.approx(0.5, abs=0.15)


def test_tag_scan_emits_no_warning_for_matching_and_alias_extensions(
	sample_files: dict[str, Path], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
	for ext, path in sample_files.items():
		if ext in ("raw_mp3", "vbr_mp3"):
			continue
		caplog.clear()
		with caplog.at_level(logging.WARNING):
			track = scan_track(path)
		assert track.format == ext.upper()
		assert not [rec for rec in caplog.records if "appears to be" in rec.message]

	# Valid aliases: .m4b for M4A and .ogg for Opus must not warn or clobber format
	aliases = [
		(sample_files["m4a"], "book.m4b", "M4B"),
		(sample_files["opus"], "voice.ogg", "OGG"),
		(sample_files["aiff"], "clip.aif", "AIF"),
	]
	for src, name, expected_ext in aliases:
		dst = tmp_path / name
		shutil.copy(src, dst)
		caplog.clear()
		with caplog.at_level(logging.WARNING):
			track = scan_track(dst)
		assert track.format == expected_ext
		assert track.length == pytest.approx(0.5, abs=0.15)
		assert not [rec for rec in caplog.records if "appears to be" in rec.message]


def test_tag_scan_skips_override_for_video_and_cdda_images(
	sample_files: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	# Video extensions in formats.VID must still route to scan_ffprobe
	mp4_video = tmp_path / "clip.mp4"
	shutil.copy(sample_files["m4a"], mp4_video)
	called: list[str] = []
	monkeypatch.setattr(t_main.Tauon, "scan_ffprobe", lambda _self, tr: called.append(tr.format))
	track = scan_track(mp4_video, vid={"mp4"})
	assert track.format == "MP4"
	assert called == ["MP4"]

	# Headerless CDDA .bin image referenced by a .cue sheet must stay CDDA
	bin_file = tmp_path / "disc.bin"
	bin_file.write_bytes(sample_files["raw_mp3"].read_bytes())
	(tmp_path / "disc.cue").write_text('FILE "disc.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n')
	cdda_track = scan_track(bin_file)
	assert cdda_track.format == "BIN"
	assert cdda_track.samplerate == 44100
	assert cdda_track.bit_depth == 16


@pytest.mark.parametrize(
	("source_key", "wrong_ext"),
	[
		("flac", "mp3"),
		("mp3", "flac"),
		("opus", "flac"),
		("ogg", "flac"),
		("m4a", "flac"),
		("wav", "flac"),
		("wv", "flac"),
		("aiff", "flac"),
		("wma", "flac"),
	],
)
def test_tag_document_reads_and_saves_misnamed_files(
	sample_files: dict[str, Path], tmp_path: Path, source_key: str, wrong_ext: str
) -> None:
	if source_key not in sample_files:
		pytest.skip(f"ffmpeg could not encode {source_key}")
	misnamed = tmp_path / f"edit_{source_key}.{wrong_ext}"
	shutil.copy(sample_files[source_key], misnamed)

	doc = TagDocument(misnamed)
	doc.set_main("title", "Edited Title")
	doc.save()
	assert scan_track(misnamed).title == "Edited Title"

	# Staged temp-file save via TagEditSession keeps the wrong suffix during validation
	session = TagEditSession([str(misnamed)])
	session.main_changes = {"title": "Staged Title"}
	assert session.write() == 1
	assert scan_track(misnamed).title == "Staged Title"


def test_ratings_and_open_mutagen_file_on_misnamed_files(sample_files: dict[str, Path], tmp_path: Path) -> None:
	for src_key, wrong_ext in (("flac", "mp3"), ("mp3", "flac")):
		misnamed = tmp_path / f"rated_{src_key}.{wrong_ext}"
		shutil.copy(sample_files[src_key], misnamed)
		write_file_rating(str(misnamed), 8)
		assert read_file_rating(str(misnamed)) == 8
		assert open_mutagen_file(misnamed) is not None


def test_tag_scan_detects_extensionless_audio_file(
	sample_files: dict[str, Path], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
	no_ext = tmp_path / "audio_blob"
	shutil.copy(sample_files["flac"], no_ext)
	with caplog.at_level(logging.WARNING):
		track = scan_track(no_ext)
	assert track.format == "FLAC"
	assert track.title == TITLE
	assert any("no extension" in rec.message and "FLAC" in rec.message for rec in caplog.records)


def test_id3_check_with_corrupt_header_returns_none(tmp_path: Path) -> None:
	bad_syncsafe = tmp_path / "bad_id3.mp3"
	bad_syncsafe.write_bytes(b"ID3\x03\x00\x00\x80\x00\x00\x00" + b"\x00" * 64)
	assert detect_audio_format(bad_syncsafe) is None


def test_id3_wrapped_adts_aac_is_detected(sample_files: dict[str, Path], tmp_path: Path) -> None:
	wrapped_aac = tmp_path / "wrapped_aac.flac"
	wrapped_aac.write_bytes(make_id3v2_header(b"\x00" * 32) + sample_files["aac"].read_bytes())
	assert detect_audio_format(wrapped_aac) == "AAC"


def id3_tag(title: str) -> bytes:
	tag = ID3()
	tag.add(TIT2(encoding=3, text=[title]))
	out = io.BytesIO()
	tag.save(out)
	return out.getvalue()


def test_tag_scan_reads_id3_on_correctly_named_aac(sample_files: dict[str, Path], tmp_path: Path) -> None:
	path = tmp_path / "radio.aac"
	path.write_bytes(id3_tag(TITLE) + sample_files["aac"].read_bytes())
	track = scan_track(path)
	assert (track.format, track.title, track.samplerate) == ("AAC", TITLE, 44100)
	assert track.length == pytest.approx(0.5, abs=0.15)


def test_flac_with_wrong_id3_size_is_still_read(sample_files: dict[str, Path], tmp_path: Path) -> None:
	path = tmp_path / "wrong_size.flac"
	# Claims 1024 bytes of tag but has 500
	path.write_bytes(b"ID3\x03\x00\x00\x00\x00\x08\x00" + b"\x00" * 500 + sample_files["flac"].read_bytes())
	track = scan_track(path)
	assert (track.format, track.title, track.samplerate) == ("FLAC", TITLE, 44100)


def test_open_mutagen_file_falls_back_when_the_detected_class_fails(
	sample_files: dict[str, Path], tmp_path: Path) -> None:
	if "wv" not in sample_files:
		pytest.skip("ffmpeg could not encode wv")
	path = tmp_path / "tagged.wv"
	path.write_bytes(id3_tag(TITLE) + sample_files["wv"].read_bytes())
	assert detect_audio_format(path) == "WV"
	audio = open_mutagen_file(path)
	assert audio is not None
	assert str(audio.tags["TIT2"]) == TITLE


def test_tag_scan_reads_ape_behind_id3(tmp_path: Path) -> None:
	header = b"MAC " + struct.pack("<H", 3990) + b"\x00" * 50 + struct.pack("<IIIHHI", 73728, 44100, 1, 16, 2, 44100)
	path = tmp_path / "tagged.mp3"
	path.write_bytes(id3_tag(TITLE) + header + b"\x00" * 4096)
	track = scan_track(path)
	assert (track.format, track.samplerate, track.bit_depth, track.length) == ("APE", 44100, 16, 1.0)


def make_track(path: str, audio_format: str) -> t_main.TrackClass:
	track = t_main.TrackClass()
	t_main.set_path(track, path)
	track.format = audio_format
	return track


@pytest.mark.parametrize(
	("path", "audio_format", "expected"),
	[
		("/m/a.mp3", "FLAC", "MP3"),
		("/m/a.flac", "FLAC", ""),
		("/m/a.m4b", "M4B", ""),
		("/m/a.m4a", "M4B", ""),
		("/m/a.ogg", "OGG", ""),
		("/m/a.ogg", "OPUS", ""),
		("/m/a.opus", "OGG", "OPUS"),
		("/m/a.mp4", "MP4", ""),
		("/m/a.bin", "BIN", ""),
		("/m/a.vgz", "VGZ", ""),
		("/m/a", "FLAC", ""),
	],
)
def test_mismatched_extension(path: str, audio_format: str, expected: str) -> None:
	assert mismatched_extension(make_track(path, audio_format)) == expected


def test_mismatched_extension_uses_the_full_path_and_ignores_network_tracks() -> None:
	track = make_track("/m/a.flac", "FLAC")
	track.filename = "stale.mp3"
	assert mismatched_extension(track) == ""
	track = make_track("/m/a.mp3", "JELY")
	track.is_network = True
	assert mismatched_extension(track) == ""


def test_moving_keeps_the_scanned_format_unless_the_extension_changes() -> None:
	track = make_track("/m/a.mp3", "FLAC")
	t_main.set_path(track, "/other/a.mp3")
	assert track.format == "FLAC"
	t_main.set_path(track, "/other/a.wav")
	assert track.format == "WAV"


def test_rename_templates_keep_the_file_extension_but_folders_show_the_format() -> None:
	track = make_track("/m/a.mp3", "FLAC")
	track.title = "T"
	for template in ("<title>.<ext>", "%t%x"):
		assert t_main.parse_template2(template, track, filename=True) == "T.mp3"
		assert t_main.parse_template2(template, track) == "T.flac"
	track.fullpath = "/m/a"
	assert t_main.parse_template2("<title>.<ext>", track, strict=True, filename=True) == "T.flac"


def test_saved_library_uses_the_format_key() -> None:
	track = make_track("/m/a.mp3", "FLAC")
	pctl = SimpleNamespace(
		playlist_playing_position=0, active_playlist_viewing=0, playlist_view_position=0, multi_playlist=[],
		track_queue=[], queue_step=0, default_playlist=[], selected_in_playlist=0, force_queue=[],
		radio_playlists=[], radio_playlist_viewing=0, active_playlist_playing=0,
		master_library={0: track}, master_count=1)
	queue_box = SimpleNamespace(auto_queue_lock=threading.Lock(), auto_queue_state=dict)
	record = snapshot_database(pctl, queue_box)[0][162][0]
	assert record["format"] == "FLAC"
	assert "file_ext" not in record
