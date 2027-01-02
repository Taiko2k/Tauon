"""Tauon Music Box - Tag Module

The purpose of this module is to read metadata from FLAC, OGG, OPUS, APE and WV files

There is additional parsing logic in in Tauon.tag_scan()
"""

# Copyright © 2015-2019, Taiko2k captain(dot)gxj(at)gmail.com

#     This file is part of Tauon Music Box.
#
#     Tauon Music Box is free software: you can redistribute it and/or modify
#     it under the terms of the GNU General Public License as published by
#     the Free Software Foundation, either version 3 of the License, or
#     (at your option) any later version.
#
#     Tauon Music Box is distributed in the hope that it will be useful,
#     but WITHOUT ANY WARRANTY; without even the implied warranty of
#     MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#     GNU Lesser General Public License for more details.
#
#     You should have received a copy of the GNU General Public License
#     along with Tauon Music Box.  If not, see <http://www.gnu.org/licenses/>.

from __future__ import annotations

import base64
import binascii
import io
import logging
import os
import re
import struct
from pathlib import Path
from typing import TYPE_CHECKING

import mutagen
import mutagen.aac
import mutagen.aiff
import mutagen.asf
import mutagen.dsdiff
import mutagen.dsf
import mutagen.flac
import mutagen.id3
import mutagen.monkeysaudio
import mutagen.mp3
import mutagen.mp4
import mutagen.oggopus
import mutagen.oggvorbis
import mutagen.trueaudio
import mutagen.wave
import mutagen.wavpack

from tauon.t_modules.t_asf import asf_field_key, asf_field_values, asf_key, asf_rating
from tauon.t_modules.t_extra import path_extension, process_odat
from tauon.t_modules.t_ratings import parse_fmps
from tauon.t_modules.t_replaygain import parse_r128_gain, parse_replaygain_db

if TYPE_CHECKING:
	from collections.abc import Callable, Iterable
	from io import BufferedReader, BytesIO
	from types import TracebackType

	from typing_extensions import Self

	from tauon.t_modules.t_main import TrackClass


_ASF_HEADER_GUID = b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c"
_MP4_AUDIO_BRANDS = frozenset({
	b"M4A ", b"M4B ", b"M4P ", b"M4R ", b"isom", b"iso2", b"iso5", b"iso6",
	b"mp41", b"mp42", b"dash", b"3gp4", b"3gp5", b"3gp6", b"3g2a",
})
_MP4_NON_AUDIO_BRANDS = frozenset({
	b"qt  ", b"avif", b"avis", b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"jp2 ", b"jpx ",
})
_MPEG_BITRATES = (
	# MPEG 1: layer I, II, III
	(
		(0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
		(0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
		(0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
	),
	# MPEG 2 and 2.5: layer I, II, III
	(
		(0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
		(0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
		(0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
	),
)
_MPEG_SAMPLE_RATES = (
	(11025, 12000, 8000),  # MPEG 2.5
	(0, 0, 0),  # reserved
	(22050, 24000, 16000),  # MPEG 2
	(44100, 48000, 32000),  # MPEG 1
)
_COMPATIBLE_EXTENSIONS: dict[str, frozenset[str]] = {
	"FLAC": frozenset({"FLAC"}),
	"MP3": frozenset({"MP3", "MP2", "MP1", "MPA"}),
	"WAV": frozenset({"WAV", "WAVE"}),
	"AIFF": frozenset({"AIFF", "AIF", "AIFC"}),
	"OGG": frozenset({"OGG", "OGA"}),
	"OPUS": frozenset({"OPUS", "OGG", "OGA"}),
	"M4A": frozenset({"M4A", "M4B", "M4P", "M4R", "MP4"}),
	"AAC": frozenset({"AAC"}),
	"WMA": frozenset({"WMA", "ASF"}),
	"APE": frozenset({"APE"}),
	"TTA": frozenset({"TTA"}),
	"WV": frozenset({"WV"}),
	"DSF": frozenset({"DSF"}),
	"DFF": frozenset({"DFF"}),
}
_MUTAGEN_FORMATS: dict[str, Callable[[str | Path], mutagen.FileType]] = {
	"FLAC": mutagen.flac.FLAC,
	"MP3": mutagen.mp3.MP3,
	"M4A": mutagen.mp4.MP4,
	"OPUS": mutagen.oggopus.OggOpus,
	"OGG": mutagen.oggvorbis.OggVorbis,
	"WAV": mutagen.wave.WAVE,
	"AIFF": mutagen.aiff.AIFF,
	"WMA": mutagen.asf.ASF,
	"WV": mutagen.wavpack.WavPack,
	"APE": mutagen.monkeysaudio.MonkeysAudio,
	"TTA": mutagen.trueaudio.TrueAudio,
	"DSF": mutagen.dsf.DSF,
	"DFF": mutagen.dsdiff.DSDIFF,
	"AAC": mutagen.aac.AAC,
}
_MPG_PADDING_MAX = 65536
_MPG_ID3_SCAN_MAX = 4096


def format_matches_extension(detected: str, ext: str) -> bool:
	"""Whether a filename extension is valid for the detected audio format."""
	normalized = ext.lstrip(".").upper()
	return normalized in _COMPATIBLE_EXTENSIONS.get(detected, frozenset({detected}))


# Formats are often just the extension, so map aliases back to what they hold
_FORMAT_OF_EXTENSION = {
	ext: name for name, extensions in _COMPATIBLE_EXTENSIONS.items() if name != "OPUS" for ext in extensions
}


def mismatched_extension(track: TrackClass) -> str:
	"""A local track's extension if it's wrong for the track's format, else an empty string."""
	if track.is_network or not track.fullpath or not track.format:
		return ""
	ext = path_extension(track.fullpath)
	if not ext or ext == track.format:
		return ""
	audio_format = _FORMAT_OF_EXTENSION.get(track.format, track.format)
	return "" if format_matches_extension(audio_format, ext) else ext


def _skip_id3v2(f: BufferedReader, file_size: int) -> int | None:
	"""Return the byte offset right after leading ID3v2 tags, or None if invalid/truncated."""
	offset = 0
	for _attempt in range(4):
		f.seek(offset)
		hdr = f.read(10)
		if len(hdr) < 10 or hdr[:3] != b"ID3":
			return offset
		if hdr[3] == 0xFF or hdr[4] == 0xFF or any(byte & 0x80 for byte in hdr[6:10]):
			return None
		size = (hdr[6] << 21) | (hdr[7] << 14) | (hdr[8] << 7) | hdr[9]
		footer = 10 if (hdr[3] >= 4 and (hdr[5] & 0x10)) else 0
		offset += 10 + size + footer
		if offset > file_size:
			return None
	return offset


def _mpeg_frame_bytes(header: bytes) -> int:
	"""Return MPEG audio frame length in bytes, 0 for free format, or -1 if invalid."""
	if len(header) < 4 or header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
		return -1
	version = (header[1] >> 3) & 3
	layer = (header[1] >> 1) & 3  # 3 = I, 2 = II, 1 = III
	bitrate_idx = header[2] >> 4
	rate_idx = (header[2] >> 2) & 3
	if version == 1 or layer == 0 or bitrate_idx == 15 or rate_idx == 3:
		return -1
	kbps = _MPEG_BITRATES[0 if version == 3 else 1][3 - layer][bitrate_idx]
	rate = _MPEG_SAMPLE_RATES[version][rate_idx]
	padding = (header[2] >> 1) & 1
	if kbps == 0:
		return 0
	if layer == 3:
		return (12 * kbps * 1000 // rate + padding) * 4
	if layer == 1 and version != 3:
		return 72 * kbps * 1000 // rate + padding
	return 144 * kbps * 1000 // rate + padding


def _verify_mpeg_at(f: BufferedReader, pos: int, file_size: int, *, allow_single_frame: bool = False) -> bool:
	"""Check for a valid MPEG audio frame at pos confirmed by a following frame (or EOF/footer)."""
	if pos + 4 > file_size:
		return False
	f.seek(pos)
	hdr = f.read(4)
	frame_len = _mpeg_frame_bytes(hdr)
	if frame_len <= 0 or pos + frame_len > file_size:
		return False
	next_pos = pos + frame_len
	if next_pos + 4 <= file_size:
		f.seek(next_pos)
		nxt = f.read(4)
		same_stream = (
			_mpeg_frame_bytes(nxt) > 0
			and (nxt[1] & 0xFE) == (hdr[1] & 0xFE)
			and (nxt[2] & 0x0C) == (hdr[2] & 0x0C)
		)
		return same_stream or (allow_single_frame and (nxt[:3] == b"TAG" or nxt == b"APET"))
	return allow_single_frame and next_pos == file_size


def _has_mpeg_frames(f: BufferedReader, start: int, file_size: int, *, allow_single_frame: bool = False) -> bool:
	"""Locate and validate MPEG audio frames starting at start (skipping zero padding)."""
	# Skip leading zero padding (matching phazor's mpg_find_after_padding)
	pos = start
	limit = min(file_size, start + _MPG_PADDING_MAX)
	f.seek(start)
	while pos < limit:
		chunk = f.read(min(4096, limit - pos))
		if not chunk:
			return False
		stripped = chunk.lstrip(b"\x00")
		if stripped:
			pos += len(chunk) - len(stripped)
			break
		pos += len(chunk)
	else:
		return False

	if _verify_mpeg_at(f, pos, file_size, allow_single_frame=allow_single_frame):
		return True

	# After a validated ID3v2 tag, also tolerate a short non-zero gap before the first frame
	if allow_single_frame:
		scan_limit = min(file_size - 4, pos + _MPG_ID3_SCAN_MAX)
		if scan_limit > pos:
			f.seek(pos)
			window = f.read(scan_limit - pos + 4)
			idx = window.find(b"\xff", 1)
			while idx != -1 and idx <= scan_limit - pos:
				if _verify_mpeg_at(f, pos + idx, file_size, allow_single_frame=False):
					return True
				idx = window.find(b"\xff", idx + 1)
	return False


def _adts_frame_bytes(header: bytes) -> int:
	"""Return ADTS AAC frame length in bytes, or -1 if header is not valid ADTS."""
	if len(header) < 7 or header[0] != 0xFF or (header[1] & 0xF6) != 0xF0:
		return -1
	rate_idx = (header[2] >> 2) & 0x0F
	if rate_idx >= 13:
		return -1
	min_hdr = 7 if (header[1] & 0x01) else 9
	frame_len = ((header[3] & 0x03) << 11) | (header[4] << 3) | ((header[5] >> 5) & 0x07)
	return frame_len if frame_len >= min_hdr else -1


def _has_adts_frames(f: BufferedReader, start: int, file_size: int) -> bool:
	"""Confirm two consecutive consistent ADTS AAC frames starting at start."""
	if start + 7 > file_size:
		return False
	f.seek(start)
	hdr = f.read(7)
	frame_len = _adts_frame_bytes(hdr)
	if frame_len <= 0 or start + frame_len + 7 > file_size:
		return False
	f.seek(start + frame_len)
	nxt = f.read(7)
	return (
		_adts_frame_bytes(nxt) > 0
		and (nxt[1] & 0x08) == (hdr[1] & 0x08)
		and (nxt[2] & 0xFC) == (hdr[2] & 0xFC)
	)


def detect_audio_format(filepath: str | Path) -> str | None:
	"""Detect an audio file's real format from its header bytes, or None if unrecognized."""
	try:
		with Path(filepath).open("rb") as f:
			f.seek(0, io.SEEK_END)
			file_size = f.tell()
			f.seek(0)
			header = f.read(64)
			if len(header) < 4:
				return None

			if header[:4] == b"fLaC":
				return "FLAC"
			if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
				return "WAV"
			if len(header) >= 12 and header[:4] == b"FORM" and header[8:12] in (b"AIFF", b"AIFC"):
				return "AIFF"
			if len(header) >= 28 and header[:4] == b"OggS":
				payload_offset = 27 + header[26]
				if payload_offset + 8 <= len(header):
					payload = header[payload_offset : payload_offset + 8]
				else:
					f.seek(payload_offset)
					payload = f.read(8)
				if payload.startswith(b"OpusHead"):
					return "OPUS"
				if payload.startswith(b"\x01vorbis"):
					return "OGG"
				return None
			if len(header) >= 16 and header[4:8] == b"ftyp":
				box_size = int.from_bytes(header[:4], "big")
				major = header[8:12]
				if (box_size == 0 or box_size >= 16) and major not in _MP4_NON_AUDIO_BRANDS:
					if major in _MP4_AUDIO_BRANDS:
						return "M4A"
					compat_end = min(len(header), box_size) if box_size else len(header)
					for offset in range(16, compat_end - 3, 4):
						if header[offset : offset + 4] in _MP4_AUDIO_BRANDS:
							return "M4A"
				return None
			if len(header) >= 16 and header[:16] == _ASF_HEADER_GUID:
				return "WMA"
			if header[:4] == b"MAC ":
				return "APE"
			if header[:4] in (b"TTA1", b"TTA2"):
				return "TTA"
			if header[:4] == b"wvpk":
				return "WV"
			if header[:4] == b"DSD ":
				return "DSF"
			if len(header) >= 16 and header[:4] == b"FRM8" and header[12:16] == b"DSD ":
				return "DFF"
			if header[:3] == b"ID3":
				audio_offset = _skip_id3v2(f, file_size)
				if audio_offset is None or audio_offset >= file_size:
					return None
				f.seek(audio_offset)
				after = f.read(16)
				if after[:4] == b"fLaC":
					return "FLAC"
				if after[:4] == b"MAC ":
					return "APE"
				if after[:4] in (b"TTA1", b"TTA2"):
					return "TTA"
				if after[:4] == b"wvpk":
					return "WV"
				if _has_adts_frames(f, audio_offset, file_size):
					return "AAC"
				if _has_mpeg_frames(f, audio_offset, file_size, allow_single_frame=True):
					return "MP3"
				return None
			if header[0] in (0x00, 0xFF):
				if _has_mpeg_frames(f, 0, file_size):
					return "MP3"
				if header[0] == 0xFF and _has_adts_frames(f, 0, file_size):
					return "AAC"
	except OSError:
		return None
	return None


def open_mutagen_file(filepath: str | Path, detected_format: str | None = None) -> mutagen.FileType | None:
	"""Open an audio file with Mutagen using header-detected format rather than trusting its extension.

	Detects the format unless given; pass "" if detection already found nothing.
	"""
	fmt = detected_format if detected_format is not None else detect_audio_format(filepath)
	opener = _MUTAGEN_FORMATS.get(fmt) if fmt else None
	if opener is not None:
		try:
			return opener(filepath)
		except mutagen.MutagenError:
			# Such as WavPack behind an ID3v2 tag
			logging.debug("Could not open %s as %s, letting Mutagen choose", filepath, fmt)
	return mutagen.File(filepath)


def read_ape_info(filepath: str | Path) -> mutagen.monkeysaudio.MonkeysAudioInfo:
	"""Stream info of a Monkey's Audio file, also behind an ID3v2 tag that Mutagen won't skip."""
	with Path(filepath).open("rb") as f:
		f.seek(_skip_id3v2(f, os.path.getsize(filepath)) or 0)
		return mutagen.monkeysaudio.MonkeysAudioInfo(f)


def read_leading_id3(filepath: str | Path) -> mutagen.id3.ID3 | None:
	"""An ID3 tag on a format Mutagen reads without tags, such as ADTS AAC."""
	try:
		return mutagen.id3.ID3(filepath)
	except mutagen.MutagenError:
		return None


LRC_TIMESTAMP_RE = re.compile(r"\[\d+:\d{1,2}\.\d{2,3}\]")
LRC_INFO_TAGS = (
	"[ti:",
	"[ar:",
	"[al:",
	"[au:",
	"[lr:",
	"[length:",
	"[by:",
	"[offset:",
	"[re:",
	"[tool:",
	"[ve:",
	"[#:",
)


def lyrics_are_synced(lyrics: str) -> bool:
	for line in lyrics.splitlines():
		line = line.strip().lower()
		if not line or line.startswith("#"):
			continue
		if any(line.startswith(tag) for tag in LRC_INFO_TAGS):
			continue
		if LRC_TIMESTAMP_RE.search(line):
			return True
	return False


# Joins multi-value artist tags for display; tag_scan sets it from prefs.
artist_joiner = "; "

# Patterns for splitting single-value artist text, keyed by separator.
ARTIST_SPLIT_PATTERNS = {
	";": r"\s*;\s+",
	"·": r"\s+·\s+",
	"•": r"\s+•\s+",
}


def split_artist_text(text: str, separators: Iterable[str]) -> list[str] | None:
	"""Split single-value artist text into names, or None if it holds only one."""
	patterns = [ARTIST_SPLIT_PATTERNS[separator] for separator in separators]
	if not text or not patterns:
		return None
	names: list[str] = []
	for name in re.split("|".join(patterns), text):
		name = name.strip()
		if name and name not in names:
			names.append(name)
	return names if len(names) > 1 else None


def set_artist_values(track: TrackClass | TrackFile, field: str, values: list[str], list_values: list[str]) -> None:
	"""Fill an artist field and its list from ARTIST and ARTISTS style tag values.

	ARTISTS values become the list and stop the display text being split later.
	"""
	list_attr = "artists" if field == "artist" else "album_artists"
	# Drop blanks and repeats (e.g. ALBUMARTIST and ALBUM ARTIST both set), keeping order
	values = list(dict.fromkeys(value for value in values if value))
	list_values = list(dict.fromkeys(value for value in list_values if value))
	if len(values) > 1:
		setattr(track, field, artist_joiner.join(values))
	elif values:
		setattr(track, field, values[0])
	else:
		setattr(track, field, artist_joiner.join(list_values))
	setattr(track, list_attr, list_values or (values if len(values) > 1 else None))


def parse_mbids_from_vorbis(obj: Ape | Flac | Opus, key: str, value: str | bytes) -> bool:
	if key == "musicbrainz_artistid":
		if obj.musicbrainz_artistids is None:
			obj.musicbrainz_artistids = []
		obj.musicbrainz_artistids.append(value)
		return True

	if key == "musicbrainz_trackid":
		obj.musicbrainz_recordingid = value
		return True

	if key == "musicbrainz_releasetrackid":
		obj.musicbrainz_trackid = value
		return True

	if key == "musicbrainz_albumid":
		obj.musicbrainz_albumid = value
		return True

	if key == "musicbrainz_releasegroupid":
		obj.musicbrainz_releasegroupid = value
		return True

	return False


def parse_picture_block_parts(f: BufferedReader) -> tuple[int, bytes]:
	picture_type = int.from_bytes(f.read(4), byteorder="big")
	# logging.info("Picture type: " + str(picture_type))

	a = f.read(4)
	b = int.from_bytes(a, byteorder="big")
	# logging.info("MIME len: " + str(b))

	a = f.read(b)
	# logging.info(a)
	# logging.info("MIME: " + a.decode('ascii'))

	a = f.read(4)
	a = int.from_bytes(a, byteorder="big")
	# logging.info("Description len: " + str(a))

	a = f.read(a)
	# logging.info("Description: " + a.decode('utf-8'))

	a = f.read(4)
	# a = int.from_bytes(a, byteorder='big')
	# logging.info("Width: " + str(a))

	a = f.read(4)
	# a = int.from_bytes(a, byteorder='big')
	# logging.info("Height: " + str(a))

	a = f.read(4)
	# a = int.from_bytes(a, byteorder='big')
	# logging.info("BPP: " + str(a))

	a = f.read(4)
	# a = int.from_bytes(a, byteorder='big')
	# logging.info("Index colour: " + str(a))

	a = f.read(4)
	a = int.from_bytes(a, byteorder="big")
	# logging.info("Bin len: " + str(a))

	return picture_type, f.read(a)


def parse_picture_block(f: BufferedReader) -> bytes:
	return parse_picture_block_parts(f)[1]


def encoded_picture_block_type(data: bytes) -> int:
	try:
		return int.from_bytes(base64.b64decode(data[:8])[:4], byteorder="big")
	except (binascii.Error, ValueError):
		return -1


def parse_wavpack_header(header_data: bytes, dsd_multiplier: int | None = None) -> tuple[int, float] | None:
	"""Parse a WavPack block header and return (sample_rate, length_seconds) if found.

	If we detect header as DSD (Direct Stream Digital), we apply the detected multiplier,
	or we return None if we failed detecting DSD multiplier in a DSD block.
	"""
	if len(header_data) < 32:
		return None

	try:
		header = struct.unpack("<4cIH2B5I", header_data[:32])
	except struct.error:
		return None

	sample_rates = [
		6000,
		8000,
		9600,
		11025,
		12000,
		16000,
		22050,
		24000,
		32000,
		44100,
		48000,
		64000,
		88200,
		96000,
		192000,
	]  # Adapted from example in WavPack/cli/wvparser.c

	sample_rate_index = (header[11] & (15 << 23)) >> 23
	if sample_rate_index >= len(sample_rates):
		return None

	sample_rate = sample_rates[sample_rate_index]
	if sample_rate <= 0:
		return None

	# DSD samples are packed eight bits at a time
	# Their effective rate has an additional multiplier stored in the DSD metadata block
	# Check if we have a DSD block and if so use the multiplier or fail
	if header[11] & 0x80000000:
		if dsd_multiplier is None:
			logging.debug("Detected DSD WavPack header but DSD multiplier was not supplied, skipping")
			return None
		sample_rate *= dsd_multiplier

	length = header[8] / sample_rate
	return sample_rate, length


def read_wavpack_dsd_multiplier(file: BufferedReader, block_end: int) -> int | None:
	"""Walk WavPack block metadata and read its DSD (Direct Stream Digital) rate multiplier."""
	while file.tell() + 2 <= block_end:
		metadata_header = file.read(2)
		if len(metadata_header) != 2:
			return None

		metadata_id = metadata_header[0]
		stored_length = metadata_header[1] << 1

		if metadata_id & 0x80:
			large_length = file.read(2)
			if len(large_length) != 2:
				return None
			stored_length += large_length[0] << 9
			stored_length += large_length[1] << 17

		if file.tell() + stored_length > block_end:
			return None

		if metadata_id & 0x3F == 0x0E and stored_length:
			dsd_exponent = file.read(1)
			if dsd_exponent and dsd_exponent[0] <= 31:
				return 1 << dsd_exponent[0]
			return None

		file.seek(stored_length, 1)

	return None


class TrackFile:
	"""Base class for codec classes"""

	def __init__(self) -> None:
		# fmt:off
		self.file: BufferedReader | None = None
		self.has_picture = False
		self._picture_type: int | None = None

		self.picture       = ""
		self.filepath      = ""
		self.album_artist  = ""
		self.artist        = ""
		self.genre         = ""
		self.date          = ""
		self.comment       = ""
		self.album         = ""
		self.track_number  = ""
		self.track_total   = ""
		self.title         = ""
		self.encoder       = ""
		self.disc_number   = ""
		self.disc_total    = ""
		self.disc_subtitle = ""
		self.lyrics        = ""
		self.synced_lyrics = ""
		self.synced = ""
		self.POPM: int | None = None
		self.composer      = ""
		self.label         = ""
		self._label_values: dict[str, list[str]] = {}

		# Extended metadata, named to mirror the matching TrackClass fields so
		# the importer can copy them straight across without a conversion table.
		self.artists:                    list[str] | None = None
		self.album_artists:              list[str] | None = None
		self.artist_sort:                str | None = None
		self.genres:                     list[str] | None = None
		self.musicbrainz_artistids:      list[str] | None = None
		self.musicbrainz_recordingid:    str | None = None
		self.musicbrainz_trackid:        str | None = None
		self.musicbrainz_albumid:        str | None = None
		self.musicbrainz_releasegroupid: str | None = None
		self.replaygain_track_gain:      float | None = None
		self.replaygain_track_peak:      float | None = None
		self.replaygain_album_gain:      float | None = None
		self.replaygain_album_peak:      float | None = None
		self.FMPS_Rating:                float | None = None
		self.rdat:                       str | None = None

		self.sample_rate = 48000 # OPUS files are always 48000
		self.length = 0
		self.bit_rate = 0
		self.bit_depth = 0 # Opus and M4a do not need this

		self.track_gain: float | None = None
		self.album_gain: float | None = None
		# fmt:on

	def __enter__(self) -> Self:
		"""Open the file when entering the context"""
		self.file = Path(self.filepath).open("rb")
		return self

	@staticmethod
	def read_mutagen_tags(tags: object, track: TrackClass) -> bool:
		"""Dispatch a supported Mutagen tag container to its scanner."""
		if isinstance(tags, mutagen.mp4.MP4Tags):
			read_mp4_tags(tags, track)
			return True
		if isinstance(tags, mutagen.id3.ID3):
			read_id3_tags(tags, track)
			return True
		if isinstance(tags, mutagen.asf.ASFTags):
			read_asf_tags(tags, track)
			return True
		return False

	def __exit__(
		self,
		exc_type: type[BaseException] | None,
		exc_val: BaseException | None,
		exc_tb: TracebackType | None,
	) -> None:
		"""Close the file when exiting the context"""
		if self.file:
			self.file.close()
		self.file = None

	def set_vorbis_label(self, key: str, value: bytes) -> None:
		self._label_values.setdefault(key, []).append(value.decode("utf-8"))
		self.label = "; ".join(
			next(self._label_values[name] for name in ("label", "organization", "publisher") if name in self._label_values)
		)

	def split_number_totals(self) -> None:
		"""Split "3/12" style track and disc numbers when no separate total was tagged."""
		for number, total in (("track_number", "track_total"), ("disc_number", "disc_total")):
			value = getattr(self, number)
			if "/" in value:
				head, tail = (part.strip() for part in value.split("/", 1))
				setattr(self, number, head)
				if not getattr(self, total):
					setattr(self, total, tail)

	def set_vorbis_lyrics(self, key: str, value: bytes) -> None:
		lyrics = value.decode("utf-8")
		if key == "unsyncedlyrics":
			self.lyrics = lyrics
		elif key == "syncedlyrics":
			self.synced_lyrics = lyrics
		elif key == "lyrics":
			if lyrics_are_synced(lyrics):
				if not self.synced_lyrics:
					self.synced_lyrics = lyrics
			elif not self.lyrics:
				self.lyrics = lyrics


def read_asf_tags(tags: mutagen.asf.ASFTags, track: TrackClass) -> None:
	"""Copy Windows Media attributes into a library track."""
	for field, attr in (
		("title", "title"),
		("album", "album"),
		("date", "date"),
		("genre", "genre"),
		("label", "label"),
		("composer", "composer"),
		("comment", "comment"),
		("artistsort", "artist_sort"),
	):
		values = asf_field_values(tags, field)
		setattr(track, attr, "; ".join(values))
		if field == "genre":
			track.genres = values if len(values) > 1 else None
	set_artist_values(track, "artist", asf_field_values(tags, "artist"), asf_field_values(tags, "WM/ARTISTS"))
	set_artist_values(
		track, "album_artist", asf_field_values(tags, "albumartist"), asf_field_values(tags, "WM/ALBUMARTISTS"))
	process_odat(track, "; ".join(asf_field_values(tags, "originaldate")))
	track.disc_subtitle = "; ".join(asf_field_values(tags, "WM/SetSubTitle"))
	track.FMPS_Rating = asf_rating(tags)
	for field, attr in (("tracknumber", "track"), ("discnumber", "disc")):
		values = asf_field_values(tags, field)
		value = values[0] if values else ""
		if field == "tracknumber" and asf_field_key(tags, field).lower() == "wm/track" and value:
			try:
				value = str(int(value) + 1)
			except ValueError:
				value = ""
		parts = value.split("/", 1)
		setattr(track, attr + "_number", parts[0])
		setattr(track, attr + "_total", parts[1] if len(parts) == 2 else "")
	track.lyrics = "\n".join(asf_field_values(tags, "WM/Lyrics"))
	track.synced = "\n".join(asf_field_values(tags, "syncedlyrics"))
	for key, attr in (
		("MusicBrainz/Track Id", "musicbrainz_recordingid"),
		("MusicBrainz/Release Track Id", "musicbrainz_trackid"),
		("MusicBrainz/Album Id", "musicbrainz_albumid"),
		("MusicBrainz/Release Group Id", "musicbrainz_releasegroupid"),
	):
		values = asf_field_values(tags, key)
		setattr(track, attr, values[0] if values else None)
	track.musicbrainz_artistids = asf_field_values(tags, "MusicBrainz/Artist Id") or None
	for key, attr in (
		("replaygain_track_gain", "replaygain_track_gain"),
		("replaygain_album_gain", "replaygain_album_gain"),
		("replaygain_track_peak", "replaygain_track_peak"),
		("replaygain_album_peak", "replaygain_album_peak"),
	):
		values = asf_field_values(tags, key)
		try:
			value = (parse_replaygain_db(values[0]) if key.endswith("gain") else float(values[0])) if values else None
			setattr(track, attr, value)
		except (TypeError, ValueError):
			logging.warning("Invalid ASF ReplayGain value in %s", asf_key(tags, key))


def read_id3_tags(tags: mutagen.id3.ID3, track: TrackClass | TrackFile) -> None:
	"""Copy ID3 metadata into a library track."""

	def natural_get(frame: str, attr: str | None = None) -> str:
		frames = tags.getall(frame)
		value = str(frames[0].text[0]) if frames and frames[0].text else ""
		if attr is not None:
			setattr(track, attr, value)
		return value

	natural_get("TIT2", "title")
	natural_get("TCON", "genre")
	natural_get("TALB", "album")
	natural_get("TDRC", "date")
	natural_get("TCOM", "composer")
	natural_get("TSST", "disc_subtitle")
	track.label = "; ".join(str(value) for frame in tags.getall("TPUB") for value in frame.text)
	natural_get("COMM", "comment")
	process_odat(track, natural_get("TDOR"))

	for frame in tags.getall("POPM"):
		if frame.rating:
			track.POPM = frame.rating

	if len(track.comment) > 4 and track.comment[2] == "+":
		track.comment = ""
	if track.comment.startswith("000"):
		track.comment = ""

	frames = tags.getall("USLT")
	if frames:
		track.lyrics = frames[0].text
		if 0 < len(track.lyrics) < 150 and (
			"unavailable" in track.lyrics or ".com" in track.lyrics or "www." in track.lyrics
		):
			track.lyrics = ""
	frames = tags.getall("SYLT")
	for frame in frames:
		if frame.format == 2:
			track.synced = "\n".join(
				f"[{stamp // 60000:02d}:{stamp % 60000 / 1000:06.3f}]{text}" for text, stamp in frame.text
			)
			break

	artists_tag: list[str] = []
	album_artists_tag: list[str] = []
	for item in tags.getall("TXXX"):
		desc = item.desc.lower()
		if desc == "artists":
			artists_tag.extend(str(value) for value in item.text)
		elif desc == "albumartists":
			album_artists_tag.extend(str(value) for value in item.text)
	set_artist_values(
		track, "artist", [str(value) for frame in tags.getall("TPE1") for value in frame.text], artists_tag)
	set_artist_values(
		track, "album_artist", [str(value) for frame in tags.getall("TPE2") for value in frame.text], album_artists_tag)

	frames = tags.getall("TCON")
	if frames:
		genres = [value for frame in frames for value in frame.text]
		if len(genres) > 1:
			track.genres = genres
			track.genre = " / ".join(genres)

	track_no = natural_get("TRCK")
	track.track_total = ""
	track.track_number = ""
	if track_no and track_no != "null":
		if "/" in track_no:
			track.track_number, track.track_total = track_no.split("/", 1)
		else:
			track.track_number = track_no

	disc = natural_get("TPOS")
	track.disc_total = ""
	track.disc_number = ""
	if disc:
		if "/" in disc:
			track.disc_number, track.disc_total = disc.split("/", 1)
		else:
			track.disc_number = disc

	for item in tags.getall("UFID"):
		if item.owner == "http://musicbrainz.org":
			track.musicbrainz_recordingid = item.data.decode()

	frames = tags.getall("TSOP")
	if frames:
		track.artist_sort = frames[0].text[0]

	for item in tags.getall("TXXX"):
		if item.desc == "MusicBrainz Release Track Id":
			track.musicbrainz_trackid = item.text[0]
		elif item.desc == "MusicBrainz Album Id":
			track.musicbrainz_albumid = item.text[0]
		elif item.desc == "MusicBrainz Release Group Id":
			track.musicbrainz_releasegroupid = item.text[0]
		elif item.desc == "MusicBrainz Artist Id":
			track.musicbrainz_artistids = [uuid for value in item.text for uuid in value.split("/")]

		try:
			desc = item.desc.lower()
			if desc == "replaygain_track_gain":
				track.replaygain_track_gain = parse_replaygain_db(item.text[0])
			elif desc == "replaygain_track_peak":
				track.replaygain_track_peak = float(item.text[0])
			elif desc == "replaygain_album_gain":
				track.replaygain_album_gain = parse_replaygain_db(item.text[0])
			elif desc == "replaygain_album_peak":
				track.replaygain_album_peak = float(item.text[0])
			elif desc == "r128_track_gain" and track.replaygain_track_gain is None:
				track.replaygain_track_gain = parse_r128_gain(item.text[0])
			elif desc == "r128_album_gain" and track.replaygain_album_gain is None:
				track.replaygain_album_gain = parse_r128_gain(item.text[0])
		except (TypeError, ValueError, UnicodeError):
			logging.exception("Tag Scan: Read ReplayGain ID3 error")
			logging.debug(track.fullpath)

		if item.desc.lower() == "fmps_rating":
			track.FMPS_Rating = parse_fmps(item.text[0])
		elif item.desc.lower() == "syncedlyrics" and not track.synced:
			track.synced = "\n".join(item.text)
		elif item.desc.lower() in ("lyrics", "unsyncedlyrics") and not track.lyrics:
			track.lyrics = "\n".join(item.text)


def read_mp4_tags(tags: mutagen.mp4.MP4Tags, track: TrackClass) -> None:
	"""Copy MP4/iTunes metadata into a library track."""
	def get_text(key: str) -> str:
		return str(tags[key][0]) if key in tags else ""

	def get_bytes(key: str) -> bytes:
		value = tags[key][0]
		if isinstance(value, bytes):
			return value
		raise TypeError(f"Expected a binary MP4 freeform value for {key}")

	def get_pair(key: str) -> tuple[int, int] | None:
		if key not in tags:
			return None
		value = tags[key][0]
		if isinstance(value, tuple) and len(value) == 2:
			return int(value[0]), int(value[1])
		raise TypeError(f"Expected an MP4 number pair for {key}")

	# Freeform names are case sensitive in mutagen but taggers vary (rsgain writes upper case)
	freeform = {native.lower(): native for native in tags if native.startswith("----:")}

	def freeform_key(name: str) -> str | None:
		return freeform.get("----:com.apple.itunes:" + name.lower())

	def get_freeform_texts(name: str) -> list[str]:
		key = freeform_key(name)
		return [value.decode("utf-8") for value in tags[key]] if key is not None else []

	track.title = get_text("\xa9nam")
	track.album = get_text("\xa9alb")
	set_artist_values(
		track, "artist", [str(value) for value in tags.get("\xa9ART", [])],
		get_freeform_texts("artists"))
	set_artist_values(
		track, "album_artist", [str(value) for value in tags.get("aART", [])],
		get_freeform_texts("albumartists"))
	track.composer = get_text("\xa9wrt")
	track.label = "; ".join(get_freeform_texts("label"))
	track.date = get_text("\xa9day")
	track.comment = get_text("\xa9cmt")
	track.genre = get_text("\xa9gen")
	if "\xa9lyr" in tags:
		track.lyrics = get_text("\xa9lyr")
	for name in ("originaldate", "originalyear"):
		key = freeform_key(name)
		if key is not None:
			process_odat(track, get_bytes(key).decode("utf-8"))
			break
	key = freeform_key("fmps_rating")
	if key is not None:
		track.FMPS_Rating = parse_fmps(get_bytes(key))
	key = freeform_key("syncedlyrics")
	if key is not None:
		track.synced = get_bytes(key).decode("utf-8")

	track.track_total = ""
	track.track_number = ""
	number = get_pair("trkn")
	if number:
		track.track_number = str(number[0])
		if number[1]:
			track.track_total = str(number[1])

	track.disc_total = ""
	track.disc_number = ""
	number = get_pair("disk")
	if number:
		track.disc_number = str(number[0])
		if number[1]:
			track.disc_total = str(number[1])

	freeform_fields = {
		"MusicBrainz Track Id": "musicbrainz_recordingid",
		"MusicBrainz Release Track Id": "musicbrainz_trackid",
		"MusicBrainz Album Id": "musicbrainz_albumid",
		"MusicBrainz Release Group Id": "musicbrainz_releasegroupid",
	}
	for name, attr in freeform_fields.items():
		key = freeform_key(name)
		if key is not None:
			setattr(track, attr, get_bytes(key).decode())

	key = freeform_key("discsubtitle")
	track.disc_subtitle = get_bytes(key).decode() if key is not None else ""

	artist_ids = get_freeform_texts("MusicBrainz Artist Id")
	if artist_ids:
		track.musicbrainz_artistids = artist_ids

	for name in ("replaygain_track_gain", "replaygain_album_gain"):
		key = freeform_key(name)
		if key is not None:
			setattr(track, name, parse_replaygain_db(get_bytes(key)))

	for name in ("replaygain_track_peak", "replaygain_album_peak"):
		key = freeform_key(name)
		if key is not None:
			setattr(track, name, float(get_bytes(key).decode()))


class Flac(TrackFile):
	def __init__(self, file: str) -> None:
		super().__init__()
		self.filepath = file
		self.cue_sheet = ""

	def read_vorbis(self, f: BufferedReader) -> None:
		block_position = 0

		buffer = f.read(4)
		block_position += 4
		jump = int.from_bytes(buffer, byteorder="little")

		f.read(jump)
		block_position += jump

		buffer = f.read(4)
		block_position += 4
		fields = int.from_bytes(buffer, byteorder="little")
		# logging.info(fields)
		album_artists: list[str] = []
		artists: list[str] = []
		album_artists_tag: list[str] = []
		artists_tag: list[str] = []
		genres: list[str] = []
		odat = ""
		description = ""

		for i in range(fields):
			buffer = f.read(4)
			block_position += 4

			jump = int.from_bytes(buffer, byteorder="little")
			buffer = f.read(jump)
			block_position += jump

			# logging.info(buffer.decode('utf-8'))

			position = 0

			while position < 40:
				# logging.info(sss[position:position+1])
				position += 1

				if buffer[position : position + 1] == b"=":
					a = buffer[0:position].decode("utf-8").lower()
					b = buffer[position + 1 :]

					if parse_mbids_from_vorbis(self, a, b.decode()):
						pass
						# logging.info("Found MBID data:")
						# logging.info(a)
						# logging.info(b)
					elif a == "genre":
						# self.genre = b.decode("utf-8")
						genres.append(b.decode())
					elif a == "cuesheet":
						self.cue_sheet = b.decode()
					elif a == "date":
						self.date = b.decode("utf-8")
					elif a == "originaldate":
						odat = b.decode("utf-8")
					elif a == "originalyear":
						if odat == "":
							odat = b.decode("utf-8")
					elif a == "comment":
						self.comment = b.decode("utf-8")
					elif a == "description":
						# Written by FFmpeg and some taggers; COMMENT wins
						description = b.decode("utf-8")
					elif a == "album":
						self.album = b.decode("utf-8")
					elif a == "title":
						self.title = b.decode("utf-8")
					elif a == "tracknumber":
						self.track_number = b.decode("utf-8")
					elif a in ("tracktotal", "totaltracks"):
						self.track_total = b.decode("utf-8")
					elif a == "encoder":
						self.encoder = b.decode("utf-8")
					elif a in ("albumartist", "album artist"):
						# self.album_artist = b.decode("utf-8")
						album_artists.append(b.decode("utf-8"))
					elif a == "artist":
						# self.artist = b.decode("utf-8")
						artists.append(b.decode())
					elif a == "albumartists":
						album_artists_tag.append(b.decode())
					elif a == "artists":
						artists_tag.append(b.decode())
					elif a in ("disctotal", "totaldiscs"):
						self.disc_total = b.decode("utf-8")
					elif a == "discnumber":
						self.disc_number = b.decode("utf-8")
					elif a == "discsubtitle":
						self.disc_subtitle = b.decode("utf-8")
					elif a == "metadata_block_picture":
						logging.info("Tag Scanner: Found picture inside vorbis comment inside a FLAC file. Ignoring")
						logging.info(f"      In file: {self.filepath}")
					elif a in ("lyrics", "syncedlyrics", "unsyncedlyrics"):
						self.set_vorbis_lyrics(a, b)
					elif a == "replaygain_track_gain":
						self.replaygain_track_gain = parse_replaygain_db(b)
					elif a == "replaygain_track_peak":
						self.replaygain_track_peak = float(b.decode("utf-8").replace(",", "."))
					elif a == "replaygain_album_gain":
						self.replaygain_album_gain = parse_replaygain_db(b)
					elif a == "replaygain_album_peak":
						self.replaygain_album_peak = float(b.decode("utf-8").replace(",", "."))
					elif a == "r128_track_gain" and self.replaygain_track_gain is None:
						self.replaygain_track_gain = parse_r128_gain(b)
					elif a == "r128_album_gain" and self.replaygain_album_gain is None:
						self.replaygain_album_gain = parse_r128_gain(b)
					elif a == "composer":
						self.composer = b.decode("utf-8")
					elif a in ("label", "organization", "publisher"):
						self.set_vorbis_label(a, b)
					elif a == "fmps_rating":
						self.FMPS_Rating = parse_fmps(b)
					elif a == "artistsort":
						self.artist_sort = b.decode("utf-8")

					# else:
					# logging.info("Tag Scanner: Found unhandled FLAC Vorbis comment field: " + a)
					# logging.info(b)
					# logging.info("\n-------------------------------------------\n")

		f.seek(block_position * -1, 1)

		set_artist_values(self, "album_artist", album_artists, album_artists_tag)
		set_artist_values(self, "artist", artists, artists_tag)
		if genres:
			self.genre = "; ".join(genres)
			if len(genres) > 1:
				self.genres = genres
		process_odat(self, odat)
		if not self.comment:
			self.comment = description
		self.split_number_totals()

	def read_seek_table(self, f: BufferedReader) -> None:
		f.read(10)
		buffer = f.read(8)
		a = int.from_bytes(buffer, byteorder="big")
		k = bin(a)[2:].zfill(64)

		self.sample_rate = int(k[0:20], 2)

		bps = int(k[23:28], 2)
		self.bit_depth = bps + 1

		samples = int(k[28:64], 2)

		self.length = samples / self.sample_rate
		f.seek(-18, 1)

	def read(self, get_picture: bool = False) -> None:
		if not self.file:
			self.file = Path(self.filepath).open("rb")
		f = self.file

		# Very helpful: https://xiph.org/flac/format.html
		size = os.path.getsize(self.filepath) / 8
		if size < 100:
			return

		s = f.read(4)

		# Find start of FLAC stream
		if s[:3] == b"ID3":
			skipped = _skip_id3v2(f, os.path.getsize(self.filepath))
			if skipped is not None:
				f.seek(skipped)
				s = f.read(4)
				if s != b"fLaC":
					# The tag's size is wrong, search from its start
					f.seek(4)
					s = b"ID3\x00"
		if len(s) < 4:
			return
		if s != b"fLaC":
			while f.tell() < size + 100:
				f.seek(-3, 1)
				s = f.read(4)
				if s == b"fLaC":
					break
			else:
				return

		i = 0
		while i < 20:
			i += 1
			z = self.read_block(f)

			if z[1] == 0:
				self.read_seek_table(f)
			if z[1] == 4:
				self.read_vorbis(f)
			if z[1] == 5:
				logging.info("Tag Scan: Flac file has native embedded CUE. Not supported")
				logging.info(f"      In file: {self.filepath}")
				# mark = f.tell()
				#
				# logging.info("Found flac cue")
				#
				# a = f.read(16*8)
				# a = int.from_bytes(a, byteorder='big')
				# logging.info(("Catalog Number: " + str(a)))
				#
				#
				# f.seek(mark)
				# f.seek(z[2], 1)

			if z[1] == 6 and get_picture:
				picture_type, picture = parse_picture_block_parts(f)
				if picture_type == 3 or self._picture_type != 3:
					self.picture = picture
					self._picture_type = picture_type
				self.has_picture = True
			else:
				f.read(z[2])

			if z[0] == 1:
				break

	def read_block(self, f: BufferedReader) -> tuple[int, int, int]:
		q = f.read(1)
		a = int.from_bytes(q, byteorder="big")
		k = bin(a)[2:].zfill(8)
		flag = int(k[:1], 2)
		block_type = int(k[1:], 2)
		s = f.read(3)
		a = int.from_bytes(s, byteorder="big")
		length = a

		return flag, block_type, length

	def get(self) -> None:
		pass


# file = 'b.flac'
#
# item = Flac(file)
# item.read()


class Opus(TrackFile):
	def __init__(self, file: str) -> None:
		super().__init__()
		self.filepath: str = file
		self.length = 0

	def get_more(self, f: BufferedReader, v: BytesIO) -> int:
		header = struct.unpack("<4sBBqIIiB", f.read(27))

		segs = struct.unpack("B" * header[7], f.read(header[7]))
		l = sum(segs)

		o = v.tell()
		v.seek(0, 2)
		v.write(f.read(l))
		v.seek(o)

		return l

	def read(self) -> None:
		if not self.file:
			self.file = Path(self.filepath).open("rb")
		f = self.file

		header = struct.unpack("<4sBBqIIiB", f.read(27))

		# logging.info(header)

		segs = struct.unpack("B" * header[7], f.read(header[7]))

		# l = sum(segs)
		# logging.info(f.read(l + 4))
		# f.seek(l * -1)

		s = f.read(7)

		if s == b"OpusHea":
			f.seek(-7, 1)
		elif s == b"\x01vorbis":
			s = f.read(4)
			a = struct.unpack("<B4i", f.read(17))  # 44100
			self.sample_rate = a[1]
			self.bit_rate = int(a[3] / 1000)
			f.seek(-28, 1)
		else:
			return

		for p in segs:
			f.read(p)

		v = io.BytesIO()
		v.seek(0)

		l = self.get_more(f, v)

		s = v.read(7)
		l -= 7

		if s == b"OpusTag":
			v.read(1)
			l -= 1
		elif s == b"\x03vorbis":
			pass
		else:
			return

		s = v.read(4)
		l -= 4
		a = int.from_bytes(s, byteorder="little")  # Vendor string length
		s = v.read(a)  # Vendor string
		l -= a

		s = v.read(4)
		l -= 4

		number = int.from_bytes(s, byteorder="little")  # Number of comments

		album_artists: list[str] = []
		artists: list[str] = []
		album_artists_tag: list[str] = []
		artists_tag: list[str] = []
		genres: list[str] = []
		odat = ""
		description = ""

		for i in range(number):
			s = v.read(4)
			l -= 4

			length = int.from_bytes(s, byteorder="little")

			while l < length + 4:
				l += self.get_more(f, v)

			s = v.read(length)
			l -= length

			position = 0
			while position < 40:
				position += 1

				if s[position : position + 1] == b"=":
					a = s[0:position].decode("utf-8").lower()
					b = s[position + 1 :]

					# logging.info(a)  # Key
					# logging.info(b)  # Value

					if parse_mbids_from_vorbis(self, a, b.decode()):
						pass
						# logging.info("Found MBID data:")
						# logging.info(a)
						# logging.info(b)

					elif a == "genre":
						# self.genre = b.decode("utf-8")
						genres.append(b.decode())
					elif a == "date":
						self.date = b.decode("utf-8")
					elif a == "originaldate":
						odat = b.decode("utf-8")
					elif a == "originalyear":
						if odat == "":
							odat = b.decode("utf-8")
					elif a == "comment":
						self.comment = b.decode("utf-8")
					elif a == "description":
						# Written by FFmpeg and some taggers; COMMENT wins
						description = b.decode("utf-8")
					elif a == "album":
						self.album = b.decode("utf-8")
					elif a == "title":
						self.title = b.decode("utf-8")
					elif a == "tracknumber":
						self.track_number = b.decode("utf-8")
					elif a in ("tracktotal", "totaltracks"):
						self.track_total = b.decode("utf-8")
					elif a == "encoder":
						self.encoder = b.decode("utf-8")
					elif a in ("albumartist", "album artist"):
						# self.album_artist = b.decode("utf-8")
						album_artists.append(b.decode("utf-8"))
					elif a == "artist":
						# self.artist = b.decode("utf-8")
						artists.append(b.decode())
					elif a == "albumartists":
						album_artists_tag.append(b.decode())
					elif a == "artists":
						artists_tag.append(b.decode())
					elif a == "metadata_block_picture":
						logging.info("Tag Scanner: Found picture in OGG/OPUS file.")
						logging.info(f"      In file: {self.filepath}")
						picture_type = encoded_picture_block_type(b)
						if picture_type == 3 or self._picture_type != 3:
							self.picture = b
							self._picture_type = picture_type
						self.has_picture = True
						# logging.info(b)

					elif a == "replaygain_track_gain":
						self.replaygain_track_gain = parse_replaygain_db(b)
					elif a == "replaygain_track_peak":
						self.replaygain_track_peak = float(b.decode("utf-8"))
					elif a == "replaygain_album_gain":
						self.replaygain_album_gain = parse_replaygain_db(b)
					elif a == "replaygain_album_peak":
						self.replaygain_album_peak = float(b.decode("utf-8"))
					elif a == "r128_track_gain" and self.replaygain_track_gain is None:
						self.replaygain_track_gain = parse_r128_gain(b)
					elif a == "r128_album_gain" and self.replaygain_album_gain is None:
						self.replaygain_album_gain = parse_r128_gain(b)
					elif a == "discnumber":
						self.disc_number = b.decode("utf-8")
					elif a == "discsubtitle":
						self.disc_subtitle = b.decode("utf-8")
					elif a in ("disctotal", "totaldiscs"):
						self.disc_total = b.decode("utf-8")
					elif a in ("lyrics", "syncedlyrics", "unsyncedlyrics"):
						self.set_vorbis_lyrics(a, b)
					elif a == "composer":
						self.composer = b.decode("utf-8")
					elif a in ("label", "organization", "publisher"):
						self.set_vorbis_label(a, b)
					elif a == "fmps_rating":
						self.FMPS_Rating = parse_fmps(b)
					elif a == "artistsort":
						self.artist_sort = b.decode("utf-8")
					# else:
					# logging.info("Tag Scanner: Found unhandled Vorbis comment field: " + a)
					# logging.info(b.decode("utf-8"))
					# logging.info("	  In file: " + self.filepath)

					break

		v.close()

		set_artist_values(self, "album_artist", album_artists, album_artists_tag)
		set_artist_values(self, "artist", artists, artists_tag)
		if genres:
			self.genre = "; ".join(genres)
			if len(genres) > 1:
				self.genres = genres
		process_odat(self, odat)
		if not self.comment:
			self.comment = description
		self.split_number_totals()

		# Find the last Ogg page from end of file to get track length
		f.seek(-1, 2)

		# Crudely seek back for it
		g = 100000
		while g > 0:
			if f.tell() < 10:
				break
			g -= 1
			f.seek(-5, 1)
			s = f.read(4)

			if s == b"OggS":
				f.seek(-4, 1)
				header = struct.unpack("<4sBBqIIiB", f.read(27))
				self.length = header[3] / self.sample_rate
				break


# file = 'a.ogg'
#
# item = Opus(file)
# item.read()


class Ape(TrackFile):
	"""Helpful: http://wiki.hydrogenaud.io/index.php?title=APEv2_specification"""

	def __init__(self, file: str) -> None:
		super().__init__()
		self.filepath: str = file
		self.found_tag: bool = False

	def read(self) -> None:
		odat = ""
		artists: list[str] = []
		album_artists: list[str] = []
		artists_tag: list[str] = []
		album_artists_tag: list[str] = []
		if not self.file:
			self.file = Path(self.filepath).open("rb")
		a = self.file

		# Check size of file
		a.seek(0, 2)
		file_size = a.tell()

		# Get last 32 bytes where ape tag footer might be
		a.seek(-32, 1)
		b = a.read(32)
		footer = struct.unpack("<8c6i", b)

		# For use later
		found = 1

		# If its not an ape footer, seek through the file for a bit to see if we find it
		if b"".join(footer[0:8]) != b"APETAGEX":
			found = 0
			a.seek(0, 2)
			g = 1000
			while g > 0:
				if a.tell() < 1000:
					break
				g -= 1
				a.seek(-9, 1)
				s = a.read(8)

				# Found it
				if s == b"APETAGEX":
					a.seek(-8, 1)
					b = a.read(32)
					if len(b) == 32:
						footer = struct.unpack("<8c6i", b)
						found = 2
					else:
						logging.error(f"Tag Scanner: Found incomplete APE tag footer in {self.filepath}")
						break

		if found == 0:
			logging.info(f"Tag Scanner: Can't find APE tag in {self.filepath}")
		else:
			self.found_tag = True
			tag_len = footer[9]  # The size of the tag data (excludes header)
			num_items = footer[10]  # Number of fields in tag

			# logging.info("Tag len: " + str(tag_len))
			# logging.info("Items: " + str(num_items))

			# Seek to start of tag (after any header)
			if found == 1:
				a.seek(tag_len * -1, 2)
			else:
				a.seek(8 + (tag_len * -1), 1)

			# For every field in tag
			for q in range(num_items):
				# (field value length, 0=text 2=binary)
				ta = struct.unpack("<ii", a.read(8))

				# Collect every character until we reach null terminator
				name = b""
				for i in range(256):
					ch = a.read(1)
					if ch == b"\x00":
						break
					name += ch

				key = name.decode("utf-8").lower()
				# logging.info("Key: " + key)

				value = a.read(ta[0])
				# logging.info(value)

				if ta[1] == 0:
					value = value.decode("utf-8")
				elif ta[1] == 2:
					# Avoid decode of binary data
					pass

				# Fill in the class attributes
				if key == "title":
					self.title = value
				elif key == "artist":
					artists = value.split("\x00")
				elif key == "artists":
					artists_tag = value.split("\x00")
				elif key == "genre":
					genres = value.split("\x00")
					self.genre = "; ".join(genres)
					if len(genres) > 1:
						self.genres = genres
				elif key == "discnumber":
					self.disc_number = value
				elif key == "discsubtitle":
					self.disc_subtitle = value
				elif key == "disc":
					# Ape track fields appear to use fraction format, rather than separate fields for number and total
					# So we need to handle that here for consistency
					if "/" in value:
						self.disc_number, self.disc_total = value.split("/")
					else:
						self.disc_number = value

				elif key == "comment":
					self.comment = value
				elif key == "track":
					# Same deal as with disc number
					if "/" in value:
						self.track_number, self.track_total = value.split("/")
					else:
						self.track_number = value

				elif key == "year" or (key == "date" and not self.date):  # FFmpeg writes "date"
					self.date = value
				elif key in ("originaldate", "originalyear"):
					odat = value
				elif key == "album":
					self.album = value
				elif key == "composer":
					self.composer = value
				elif key in ("album artist", "albumartist", "album_artist"):
					album_artists = value.split("\x00")
				elif key == "albumartists":
					album_artists_tag = value.split("\x00")
				elif key == "label":
					self.label = value.replace("\x00", "; ")
				elif key == "lyrics":
					self.lyrics = value
				elif key == "unsyncedlyrics":
					self.lyrics = value
				elif key == "syncedlyrics":
					self.synced_lyrics = value
				elif key == "fmps_rating":
					self.FMPS_Rating = parse_fmps(value)
				elif key == "replaygain_track_gain":
					self.replaygain_track_gain = parse_replaygain_db(value)
				elif key == "replaygain_track_peak":
					self.replaygain_track_peak = float(value)
				elif key == "replaygain_album_gain":
					self.replaygain_album_gain = parse_replaygain_db(value)
				elif key == "replaygain_album_peak":
					self.replaygain_album_peak = float(value)
				elif key == "r128_track_gain" and self.replaygain_track_gain is None:
					self.replaygain_track_gain = parse_r128_gain(value)
				elif key == "r128_album_gain" and self.replaygain_album_gain is None:
					self.replaygain_album_gain = parse_r128_gain(value)
				elif parse_mbids_from_vorbis(self, key, value):
					pass
				elif key == "cover art (front)":
					# Data appears to have a filename at the start of it, we need to remove to recover a valid picture
					# Im not sure what the actual specification is here

					off = 0
					while off < 64:
						if value[off : off + 1] == b"\x00":
							off += 1
							break
						off += 1
					else:
						logging.info("Tag Scanner: Error reading APE album art")
						continue

					self.picture = value[off:]
					self.has_picture = True
					# logging.info(value)

		set_artist_values(self, "artist", artists, artists_tag)
		set_artist_values(self, "album_artist", album_artists, album_artists_tag)
		process_odat(self, odat)
		# Back to start of file to see if we can find sample rate and duration information
		a.seek(0)

		start = a.read(128)
		header_offset = 0
		if start[:3] == b"ID3":
			skipped = _skip_id3v2(a, file_size)
			if skipped is not None:
				header_offset = skipped
				a.seek(header_offset)
				start = a.read(128)
		if start[0:4] == b"MAC ":  # Ape files start with MAC
			version = struct.unpack("<h", start[4:6])[0]

			if version >= 3980:
				audio_info = struct.unpack("<IIIHHI", start[56:76])

				self.bit_depth = audio_info[3]
				self.sample_rate = audio_info[5]

				frames = audio_info[2] - 1
				blocks = audio_info[0]

				self.length = (frames * blocks) / self.sample_rate
			else:
				logging.info("Note: Old APE file format version")

		elif start[0:4] in (b"TTA1", b"TTA2") or Path(self.filepath).suffix.lower() == ".tta":
			a.seek(header_offset)
			signature = a.read(4)

			if signature == b"TTA1":
				header = a.read(18)
				if len(header) != 18:
					logging.info("WARNING: TTA1 header is incomplete")
				else:
					_audio_format, _channels, bps, sample_rate, total_samples, _crc32 = struct.unpack("<3H3L", header)
					if sample_rate > 0:
						self.sample_rate = sample_rate
					self.bit_depth = bps
					if self.sample_rate > 0:
						self.length = total_samples / self.sample_rate

			elif signature == b"TTA2":
				# TTA2 header:
				# channels(2), bits_per_sample(2), sample_rate(4), channel_mask(4),
				# total_samples(8), data_size(8)
				header = a.read(28)
				if len(header) != 28:
					logging.info("WARNING: TTA2 header is incomplete")
				else:
					_channels, bps, sample_rate, _channel_mask, total_samples, _data_size = struct.unpack(
						"<HHIIQQ", header
					)
					if sample_rate > 0:
						self.sample_rate = sample_rate
					self.bit_depth = bps
					if self.sample_rate > 0 and total_samples > 0:
						self.length = total_samples / self.sample_rate

			else:
				logging.info("WARNING: Does not appear to be a valid TTA file")
		elif start[0:4] == b"wvpk" or Path(self.filepath).suffix.lower() == ".wv":
			#  We can handle WavPack files here too
			#  This code likely won't cover all cases as is, I only tested it on a few files

			a.seek(header_offset)

			found_wvpk = False
			chunk_size = 64 * 1024
			scan_limit = max(file_size - 31, 0)  # Need 32 bytes remaining to parse a full header
			scan_pos = header_offset

			while scan_pos < scan_limit:
				a.seek(scan_pos)
				read_size = min(chunk_size, scan_limit - scan_pos)
				chunk = a.read(read_size)
				if not chunk:
					break

				search_from = 0
				while True:
					relative_pos = chunk.find(b"wvpk", search_from)
					if relative_pos == -1:
						break

					signature_pos = scan_pos + relative_pos
					a.seek(signature_pos)
					header_data = a.read(32)
					dsd_multiplier: int | None = None
					if len(header_data) == 32:
						block_size = int.from_bytes(header_data[4:8], byteorder="little") + 8
						flags = int.from_bytes(header_data[24:28], byteorder="little")
						if flags & 0x80000000 and 32 <= block_size <= file_size - signature_pos:
							dsd_multiplier = read_wavpack_dsd_multiplier(a, signature_pos + block_size)
					parsed = parse_wavpack_header(header_data, dsd_multiplier)
					if parsed:
						self.sample_rate, self.length = parsed
						found_wvpk = True
						break
					search_from = relative_pos + 1

				if found_wvpk:
					break

				# Step by chunk minus 3 bytes so signatures split across chunk boundaries are still visible.
				if read_size <= 3:
					break
				scan_pos += read_size - 3

			if not found_wvpk:
				logging.info("Tag Scanner: Cannot verify WavPack file")
		else:
			logging.info("Tag Scanner: Does not appear to be an APE file")


# RIFF INFO ids and the fields they fill
RIFF_INFO_FIELDS = {
	"INAM": "title",
	"IART": "artist",
	"IPRD": "album",
	"IGNR": "genre",
	"ICRD": "date",
	"ICMT": "comment",
	"ITRK": "track_number",
}


def riff_info_text(raw: bytes) -> str:
	"""RIFF INFO text: UTF-8 when it decodes as such, else the Windows code page older tools wrote."""
	raw = raw.rstrip(b"\x00")
	try:
		return raw.decode("utf-8").strip()
	except UnicodeDecodeError:
		return raw.decode("cp1252", errors="replace").strip()


class Wav(TrackFile):
	def __init__(self, file: str) -> None:
		super().__init__()
		self.filepath = file

	def read(self) -> None:
		if not self.file:
			self.file = Path(self.filepath).open("rb")
		f = self.file
		iprt = ""

		f.read(12)

		while True:
			wav_type = f.read(4)
			if not wav_type:
				break
			remain = int.from_bytes(f.read(4), "little")

			if wav_type != b"LIST":
				# RIFF chunks are word-aligned, so odd-sized chunks include a pad byte.
				f.seek(remain + (remain % 2), io.SEEK_CUR)
			else:
				info = f.read(4)
				if info == b"INFO":
					remain -= 4
					while remain > 0:
						tag_id = f.read(4).decode()
						size = int.from_bytes(f.read(4), "little")
						value = riff_info_text(f.read(size))
						field = RIFF_INFO_FIELDS.get(tag_id)
						if field and value:
							setattr(self, field, value)
						elif tag_id == "IPRT" and value:
							# FFmpeg writes the track here; elsewhere it's a "part", so ITRK wins
							iprt = value

						if size % 2 == 1:
							size += 1
							f.read(1)

						remain -= 8 + size
				else:
					# Skip non-INFO LIST chunks (e.g. adtl) to avoid desyncing the chunk parser.
					remaining_list_bytes = max(remain - 4, 0)
					if remaining_list_bytes:
						f.seek(remaining_list_bytes, io.SEEK_CUR)
					if remain % 2 == 1:
						f.seek(1, io.SEEK_CUR)
		if not self.track_number:
			self.track_number = iprt
		self.split_number_totals()

		audio = mutagen.wave.WAVE(self.filepath)
		self.sample_rate = audio.info.sample_rate
		self.length = audio.info.length
		self.bit_rate = audio.info.bitrate // 1000
		self.bit_depth = audio.info.bits_per_sample
		if audio.tags:
			info = {
				field: getattr(self, field)
				for field, frame in (
					("title", "TIT2"),
					("artist", "TPE1"),
					("album", "TALB"),
					("genre", "TCON"),
					("track_number", "TRCK"),
					("track_total", "TRCK"),
					("date", "TDRC"),
					("comment", "COMM"),
				)
				if not audio.tags.getall(frame)
			}
			read_id3_tags(audio.tags, self)
			for field, value in info.items():
				setattr(self, field, value)
			self.synced_lyrics = self.synced


genre_dict = {
	0: "Blues",
	1: "Classic Rock",
	2: "Country",
	3: "Dance",
	4: "Disco",
	5: "Funk",
	6: "Grunge",
	7: "Hip-Hop",
	8: "Jazz",
	9: "Metal",
	10: "New Age",
	11: "Oldies",
	12: "Other",
	13: "Pop",
	14: "R&B",
	15: "Rap",
	16: "Reggae",
	17: "Rock",
	18: "Techno",
	19: "Industrial",
	20: "Alternative",
	21: "Ska",
	22: "Death Metal",
	23: "Pranks",
	24: "Soundtrack",
	25: "Euro-Techno",
	26: "Ambient",
	27: "Trip-Hop",
	28: "Vocal",
	29: "Jazz+Funk",
	30: "Fusion",
	31: "Trance",
	32: "Classical",
	33: "Instrumental",
	34: "Acid",
	35: "House",
	36: "Game",
	37: "Sound Clip",
	38: "Gospel",
	39: "Noise",
	40: "Alternative Rock",
	41: "Bass",
	42: "Soul",
	43: "Punk",
	44: "Space",
	45: "Meditative",
	46: "Instrumental Pop",
	47: "Instrumental Rock",
	48: "Ethnic",
	49: "Gothic",
	50: "Darkwave",
	51: "Techno-Industrial",
	52: "Electronic",
	53: "Pop-Folk",
	54: "Eurodance",
	55: "Dream",
	56: "Southern Rock",
	57: "Comedy",
	58: "Cult",
	59: "Gangsta",
	60: "Top 40",
	61: "Christian Rap",
	62: "Pop/Funk",
	63: "Jungle",
	64: "Native US",
	65: "Cabaret",
	66: "New Wave",
	67: "Psychedelic",
	68: "Rave",
	69: "Showtunes",
	70: "Trailer",
	71: "Lo-Fi",
	72: "Tribal",
	73: "Acid Punk",
	74: "Acid Jazz",
	75: "Polka",
	76: "Retro",
	77: "Musical",
	78: "Rock & Roll",
	79: "Hard Rock",
	80: "Folk",
	81: "Folk-Rock",
	82: "National Folk",
	83: "Swing",
	84: "Fast Fusion",
	85: "Bebob",
	86: "Latin",
	87: "Revival",
	88: "Celtic",
	89: "Bluegrass",
	90: "Avantgarde",
	91: "Gothic Rock",
	92: "Progressive Rock",
	93: "Psychedelic Rock",
	94: "Symphonic Rock",
	95: "Slow Rock",
	96: "Big Band",
	97: "Chorus",
	98: "Easy Listening",
	99: "Acoustic",
	100: "Humour",
	101: "Speech",
	102: "Chanson",
	103: "Opera",
	104: "Chamber Music",
	105: "Sonata",
	106: "Symphony",
	107: "Booty Bass",
	108: "Primus",
	109: "Porn Groove",
	110: "Satire",
	111: "Slow Jam",
	112: "Club",
	113: "Tango",
	114: "Samba",
	115: "Folklore",
	116: "Ballad",
	117: "Power Ballad",
	118: "Rhythmic Soul",
	119: "Freestyle",
	120: "Duet",
	121: "Punk Rock",
	122: "Drum Solo",
	123: "Acapella",
	124: "Euro-House",
	125: "Dance Hall",
	126: "Goa",
	127: "Drum & Bass",
	128: "Club - House",
	129: "Hardcore",
	130: "Terror",
	131: "Indie",
	132: "BritPop",
	133: "Negerpunk",
	134: "Polsk Punk",
	135: "Beat",
	136: "Christian Gangsta Rap",
	137: "Heavy Metal",
	138: "Black Metal",
	139: "Crossover",
	140: "Contemporary Christian",
	141: "Christian Rock",
	142: "Merengue",
	143: "Salsa",
	144: "Thrash Metal",
	145: "Anime",
	146: "JPop",
	147: "Synthpop",
	148: "Unknown",
}


class M4a(TrackFile):
	def __init__(self, file: str) -> None:
		super().__init__()
		self.filepath = file
		self.sample_rate = 0  # Unknown sample rate

	def read(self, get_picture: bool = False) -> None:
		if not self.file:
			self.file = Path(self.filepath).open("rb")
		f = self.file

		k = [
			b"moov",
			b"trak",
			b"----",
			b"udta",
			b"meta",
			b"ilst",
			b"mdia",
			b"mdhd",
			b"minf",
			b"stbl",
			b"stsd",
			b"esds",
		]

		# s_name = b""

		def meta_get(f: BufferedReader, size: int) -> bytes:
			start = f.tell()
			f.seek(16, 1)
			data = f.read(size - 8 - 16)
			f.seek(start)
			return data

		def atom(f: BufferedReader, tail: bytes = b"", name: str | bytes = "") -> bool:
			# global s_name

			start = f.tell()
			b_size = f.read(4)
			size = int.from_bytes(b_size, "big")

			name = f.read(4)

			if name == b"":
				return False

			# logging.info(f"NAME: {tail}{b'.'}{name}")

			# Too lazy to parse each sub atom, lets just grab the data out the sub atom and
			# hope the file is formatted normally

			if name == b"\xa9nam":
				self.title = meta_get(f, size).decode().replace("\x00", "")

			if name == b"\xa9alb":
				self.album = meta_get(f, size).decode().replace("\x00", "")

			if name == b"\xa9ART":
				self.artist = meta_get(f, size).decode().replace("\x00", "")

			if name == b"\xa9wrt":
				self.composer = meta_get(f, size).decode().replace("\x00", "")

			if name == b"\xa9cmt":
				self.comment = meta_get(f, size).decode().replace("\x00", "")

			if name == b"\xa9lyr":
				self.lyrics = meta_get(f, size).decode().replace("\x00", "")

			if name == b"\xa9day":
				day = meta_get(f, size).decode().replace("\x00", "")
				if len(day) > 10 and day[10] == "T":
					day = day[:10]
				self.date = day

			if name == b"gnre":
				index = int.from_bytes(meta_get(f, size), "big")
				if index - 1 in genre_dict:
					self.genre = genre_dict[index - 1]

				# self.genre = meta_get(f, size).decode()

			if name == b"\xa9gen":
				self.genre = meta_get(f, size).decode().replace("\x00", "")

			if name == b"aART":
				self.album_artist = meta_get(f, size).decode().replace("\x00", "")

			if name == b"covr":
				self.has_picture = True
				if get_picture:
					first = int.from_bytes(f.read(4), byteorder="big")
					f.seek(-4, 1)
					self.picture = meta_get(f, first + 8 if 16 <= first <= size - 8 else size)

			if name == b"trkn":
				self.track_number = int(meta_get(f, size)[3])  # We'll just grab that

			if name == b"disk":  # They spelt disc wrong lol
				self.disc_number = int(meta_get(f, size)[3])

			# if tail[-4:] == b"----":
			# 	s_name: bytes = b""
			# 	if name == b"name":
			# 		s_name = f.read(size - 8)
			# 		f.seek((size - 8) * -1, 1)
			# 	elif name == b"data" and s_name != b"":
			# 		data = f.read(size - 8)
			# 		f.seek((size - 8) * -1, 1)
			# 		logging.info(s_name)
			# 		logging.info(data)

			if name in k:
				if name == b"----":
					f.seek(30, 1)

				if name == b"stsd":
					f.seek(44, 1)

				if name == b"meta":
					f.seek(4, 1)  # The 'meta' atom has some extra space at the start

				if name == b"mdhd":
					data = f.read(size - 8)
					f.seek((size - 8) * -1, 1)
					data = struct.unpack(">iiiiihh", data)
					self.sample_rate = data[3]
					self.length = data[4] / self.sample_rate

				if name == b"esds":
					f.seek(26, 1)
					bitrate = int.from_bytes(f.read(4), "big")
					f.seek(-30, 1)
					self.bit_rate = bitrate // 1000
				else:
					while f.tell() < start + size:
						if not atom(f, tail + b"." + name, name):
							break

			f.seek(start)
			f.seek(size, 1)
			return size != 0

		while atom(f):
			pass
