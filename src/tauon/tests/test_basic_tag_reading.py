"""Importing an ordinary tagged audio file gives the right metadata, per common format."""
# Copyright © 2026, Tauon contributors

import os

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"

import base64
import io
import shutil
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import mutagen
import pytest
from mutagen.flac import Picture
from mutagen.id3 import COMM, TALB, TCOM, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK
from mutagen.mp4 import MP4Cover
from PIL import Image

from tauon.t_modules import t_main

FFMPEG = shutil.which("ffmpeg")
if FFMPEG is None:
	pytest.skip("ffmpeg is needed to generate audio files", allow_module_level=True)

TITLE = "日本語のタイトル"
ARTIST = "Beyoncé"
FIELDS = {
	"title": TITLE,
	"artist": ARTIST,
	"album": "Test Album",
	"album_artist": "Test Band",
	"genre": "Rock",
	"date": "2021",
	"composer": "A. Composer",
	"comment": "Hello there",
	"track_number": "3",
	"track_total": "12",
	"disc_number": "1",
	"disc_total": "2",
}
# ffmpeg metadata keys
META = {
	"title": TITLE, "artist": ARTIST, "album": "Test Album", "album_artist": "Test Band", "track": "3/12",
	"disc": "1/2", "date": "2021", "genre": "Rock", "comment": "Hello there", "composer": "A. Composer",
}
# extension -> (ffmpeg output args, sample rate)
FORMATS = {
	"flac": ([], 44100),
	"mp3": ([], 44100),
	"opus": ([], 48000),
	"ogg": (["-c:a", "vorbis", "-strict", "experimental", "-ac", "2"], 44100),
	"m4a": ([], 44100),
	"wav": ([], 44100),
	"wv": ([], 44100),
	"aiff": ([], 44100),
}


def png_bytes(colour: tuple[int, int, int]) -> bytes:
	buffer = io.BytesIO()
	Image.new("RGB", (8, 8), colour).save(buffer, "PNG")
	return buffer.getvalue()


FRONT_PNG = png_bytes((220, 30, 30))
BACK_PNG = png_bytes((20, 40, 220))


def picture_block(data: bytes, picture_type: int) -> bytes:
	mime = b"image/png"
	return (
		struct.pack(">I", picture_type)
		+ struct.pack(">I", len(mime)) + mime
		+ struct.pack(">I", 0)
		+ struct.pack(">IIII", 8, 8, 24, 0)
		+ struct.pack(">I", len(data)) + data
	)


def flac_picture(data: bytes, picture_type: int) -> Picture:
	picture = Picture()
	picture.type = picture_type
	picture.mime = "image/png"
	picture.width = picture.height = 8
	picture.depth = 24
	picture.data = data
	return picture


def embedded_art(path: Path, ext: str) -> bytes | None:
	art = object.__new__(t_main.AlbumArt)
	art.prefs = SimpleNamespace(precache=False)
	art.tauon = SimpleNamespace(cachement=None)
	track = SimpleNamespace(format=ext.upper(), fullpath=str(path))
	return art.get_embed(track)


def encode(path: Path, rate: int, args: list[str], meta: dict[str, str] | None) -> bool:
	"""Make a 0.5 s sine file; False if this ffmpeg build can't encode it."""
	cmd = [FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5", "-ar", str(rate)]
	if meta is None:
		cmd += ["-map_metadata", "-1", "-fflags", "+bitexact", "-flags:a", "+bitexact"]
	else:
		for key, value in meta.items():
			cmd += ["-metadata", f"{key}={value}"]
	result = subprocess.run([*cmd, *args, "-y", str(path)], capture_output=True, check=False)
	return result.returncode == 0 and path.exists()


def standardise(path: Path) -> None:
	"""Rewrite what ffmpeg writes non-standardly into the keys real taggers use."""
	audio = mutagen.File(path)
	ext = path.suffix[1:]
	if ext in ("flac", "ogg", "opus"):
		# ffmpeg writes DESCRIPTION and a fractional TRACKNUMBER/DISCNUMBER
		audio.tags["COMMENT"] = [FIELDS["comment"]]
		for key in ("DESCRIPTION", "TRACKNUMBER", "DISCNUMBER"):
			del audio.tags[key]
		audio.tags["TRACKNUMBER"] = ["3"]
		audio.tags["TRACKTOTAL"] = ["12"]
		audio.tags["DISCNUMBER"] = ["1"]
		audio.tags["DISCTOTAL"] = ["2"]
		audio.save()
	elif ext == "wv":
		# APEv2 uses Year and Album Artist
		audio.tags["Year"] = "2021"
		audio.tags["Album Artist"] = "Test Band"
		audio.save()
	elif ext == "mp3":
		# ffmpeg writes the comment as TXXX
		audio.tags.delall("TXXX")
		audio.tags.add(COMM(encoding=3, lang="eng", desc="", text=[FIELDS["comment"]]))
		audio.save()
	elif ext in ("wav", "aiff"):
		# ffmpeg writes no ID3 here (WAV gets RIFF INFO), so tag with mutagen
		if audio.tags is None:
			audio.add_tags()
		audio.tags.add(TIT2(encoding=3, text=[TITLE]))
		audio.tags.add(TPE1(encoding=3, text=[ARTIST]))
		audio.tags.add(TALB(encoding=3, text=["Test Album"]))
		audio.tags.add(TPE2(encoding=3, text=["Test Band"]))
		audio.tags.add(TCON(encoding=3, text=["Rock"]))
		audio.tags.add(TDRC(encoding=3, text=["2021"]))
		audio.tags.add(TCOM(encoding=3, text=["A. Composer"]))
		audio.tags.add(TRCK(encoding=3, text=["3/12"]))
		audio.tags.add(TPOS(encoding=3, text=["1/2"]))
		audio.tags.add(COMM(encoding=3, lang="eng", desc="", text=[FIELDS["comment"]]))
		audio.save()


@pytest.fixture(scope="module")
def tagged(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
	folder = tmp_path_factory.mktemp("tagged")
	files = {}
	for ext, (args, rate) in FORMATS.items():
		path = folder / f"song.{ext}"
		if encode(path, rate, args, META):
			standardise(path)
			files[ext] = path
	return files


@pytest.fixture(scope="module")
def untagged(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
	folder = tmp_path_factory.mktemp("untagged")
	files = {}
	for ext, (args, rate) in FORMATS.items():
		path = folder / f"plain.{ext}"
		if encode(path, rate, args, None):
			files[ext] = path
	return files


def scan(path: Path) -> t_main.TrackClass:
	"""Run the real Tauon.tag_scan on a file with only the state it touches."""
	owner = object.__new__(t_main.Tauon)
	owner.formats = SimpleNamespace(GME=[], MOD=[], VID=[])
	owner.gme, owner.mpt = None, None
	owner.pctl = SimpleNamespace(track_queue=[])
	owner.prefs = SimpleNamespace(artist_joiner="; ", artist_split_separators=[])
	owner.star_store = SimpleNamespace(adopt_file_rating=lambda _track: None)
	track = t_main.TrackClass()
	track.fullpath = str(path)
	track.filename = path.name
	assert owner.tag_scan(track) is track
	return track


def get(files: dict[str, Path], ext: str) -> Path:
	if ext not in files:
		pytest.skip(f"this ffmpeg can't encode .{ext}")
	return files[ext]


@pytest.mark.parametrize("ext", list(FORMATS))
@pytest.mark.parametrize("field", list(FIELDS))
def test_tag_field_is_read(tagged: dict[str, Path], ext: str, field: str) -> None:
	track = scan(get(tagged, ext))
	assert getattr(track, field) == FIELDS[field]


@pytest.mark.parametrize("ext", list(FORMATS))
def test_stream_properties(tagged: dict[str, Path], ext: str) -> None:
	path = get(tagged, ext)
	track = scan(path)
	assert track.format == ext.upper()
	assert track.found is True
	assert track.length == pytest.approx(0.5, abs=0.1)
	assert track.samplerate == FORMATS[ext][1]
	assert track.bitrate > 0


@pytest.mark.parametrize("ext", ["flac", "wav"])
def test_bit_depth(tagged: dict[str, Path], ext: str) -> None:
	assert scan(get(tagged, ext)).bit_depth in (16, 32)


@pytest.mark.parametrize("ext", ["flac", "ogg", "opus"])
def test_vorbis_fractional_track_number_is_split(tagged: dict[str, Path], ext: str) -> None:
	path = get(tagged, ext)
	audio = mutagen.File(path)
	audio.tags["TRACKNUMBER"] = ["3/12"]
	audio.tags["DISCNUMBER"] = ["1/2"]
	del audio.tags["TRACKTOTAL"]
	del audio.tags["DISCTOTAL"]
	audio.save()
	track = scan(path)
	assert (track.track_number, track.track_total) == ("3", "12")
	assert (track.disc_number, track.disc_total) == ("1", "2")


def test_wav_info_chunk_ascii(tmp_path: Path) -> None:
	path = tmp_path / "info.wav"
	meta = {"title": "Plain Title", "artist": "Plain Artist", "album": "Plain Album", "genre": "Rock"}
	assert encode(path, 44100, [], meta)
	track = scan(path)
	assert (track.title, track.artist, track.album, track.genre) == ("Plain Title", "Plain Artist", "Plain Album", "Rock")
	assert track.length == pytest.approx(0.5, abs=0.1)


def test_wav_info_chunk_unicode(tmp_path: Path) -> None:
	path = tmp_path / "info.wav"
	assert encode(path, 44100, [], {"title": TITLE, "artist": ARTIST})
	track = scan(path)
	assert (track.title, track.artist) == (TITLE, ARTIST)


def test_wav_info_chunk_comment_date_and_track(tmp_path: Path) -> None:
	path = tmp_path / "info.wav"
	# ffmpeg writes these as ICMT, ICRD and IPRT
	assert encode(path, 44100, [], {"comment": "Hello there", "date": "2021", "track": "3/12"})
	track = scan(path)
	assert (track.comment, track.date) == ("Hello there", "2021")
	assert (track.track_number, track.track_total) == ("3", "12")


def test_riff_info_text_falls_back_to_windows_code_page() -> None:
	from tauon.t_modules.t_tagscan import riff_info_text  # noqa: PLC0415

	assert riff_info_text("Beyoncé".encode()) == "Beyoncé"
	assert riff_info_text("Beyoncé".encode("cp1252") + b"\x00\x00") == "Beyoncé"


@pytest.mark.parametrize("ext", ["flac", "ogg", "opus"])
def test_vorbis_description_is_read_as_comment(tagged: dict[str, Path], tmp_path: Path, ext: str) -> None:
	path = tmp_path / f"description.{ext}"
	shutil.copy(get(tagged, ext), path)
	audio = mutagen.File(path)
	del audio.tags["COMMENT"]
	audio.tags["DESCRIPTION"] = ["From description"]
	audio.save()
	assert scan(path).comment == "From description"
	# A real COMMENT field still wins
	audio.tags["COMMENT"] = ["From comment"]
	audio.save()
	assert scan(path).comment == "From comment"


def test_wavpack_ffmpeg_date_and_album_artist_keys(tmp_path: Path) -> None:
	path = tmp_path / "raw.wv"
	if not encode(path, 44100, [], META):
		pytest.skip("this ffmpeg can't encode .wv")
	# Not standardised: ffmpeg's own "date" and "album_artist" APE keys
	track = scan(path)
	assert (track.date, track.album_artist) == ("2021", "Test Band")


@pytest.mark.parametrize("ext", list(FORMATS))
def test_untagged_file_has_empty_text(untagged: dict[str, Path], ext: str) -> None:
	path = get(untagged, ext)
	track = scan(path)
	assert track.title == ""
	assert track.artist == ""
	assert track.album == ""
	# tag_scan leaves naming to the importer; the filename is untouched
	assert track.filename == path.name
	assert track.length == pytest.approx(0.5, abs=0.1)


@pytest.mark.parametrize("ext", ["flac", "mp3", "ogg", "opus", "m4a", "wav", "wv", "ape", "aiff", "wma"])
@pytest.mark.parametrize("kind", ["garbage", "truncated"])
def test_broken_file_does_not_raise(tagged: dict[str, Path], tmp_path: Path, ext: str, kind: str) -> None:
	path = tmp_path / f"broken.{ext}"
	if kind == "garbage":
		path.write_bytes(bytes(range(256)) * 4)
	elif ext in tagged:
		path.write_bytes(tagged[ext].read_bytes()[:40])
	else:
		pytest.skip("no source file to truncate")
	track = scan(path)
	# tag_scan logs the failure and hands the track back
	assert track.title == ""


def test_missing_file_is_marked_not_found(tmp_path: Path) -> None:
	track = scan(tmp_path / "gone.flac")
	assert track.found is False
	assert track.title == ""


def riff_wav(path: Path, info: list[tuple[bytes, str]]) -> None:
	"""Write a short silent WAV with the given RIFF INFO entries, in order."""
	entries = b""
	for tag_id, text in info:
		value = text.encode() + b"\x00"
		entries += tag_id + struct.pack("<I", len(value)) + value + (b"\x00" if len(value) % 2 else b"")
	fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
	data = b"data" + struct.pack("<I", 1600) + bytes(1600)
	body = b"WAVE" + fmt + b"LIST" + struct.pack("<I", 4 + len(entries)) + b"INFO" + entries + data
	path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


@pytest.mark.parametrize(
	"info", [[(b"IPRT", "Part 2"), (b"ITRK", "3")], [(b"ITRK", "3"), (b"IPRT", "Part 2")]], ids=["iprt-first", "itrk-first"],
)
def test_wav_info_itrk_wins_over_iprt(tmp_path: Path, info: list[tuple[bytes, str]]) -> None:
	path = tmp_path / "parts.wav"
	riff_wav(path, info)
	assert scan(path).track_number == "3"


@pytest.mark.parametrize("ext", ["flac", "ogg", "opus", "m4a"])
def test_front_cover_wins_over_later_back_cover(tagged: dict[str, Path], tmp_path: Path, ext: str) -> None:
	path = tmp_path / f"covers.{ext}"
	shutil.copy(get(tagged, ext), path)
	audio = mutagen.File(path)
	if ext == "flac":
		audio.clear_pictures()
		audio.add_picture(flac_picture(FRONT_PNG, 3))
		audio.add_picture(flac_picture(BACK_PNG, 4))
	elif ext == "m4a":
		audio["covr"] = [
			MP4Cover(FRONT_PNG, imageformat=MP4Cover.FORMAT_PNG),
			MP4Cover(BACK_PNG, imageformat=MP4Cover.FORMAT_PNG),
		]
	else:
		audio.tags["metadata_block_picture"] = [
			base64.b64encode(picture_block(FRONT_PNG, 3)).decode(),
			base64.b64encode(picture_block(BACK_PNG, 4)).decode(),
		]
	audio.save()
	assert embedded_art(path, ext) == FRONT_PNG
