"""Tauon Music Box - Misc Functions Module

TODO(Martin): Rewrite all tuple[int, int, int, int] things into actual ColorWhatever objects and pass the objects around instead of list[int]s
"""

# Copyright © 2015-2020, Taiko2k captain(dot)gxj(at)gmail.com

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

import colorsys
import errno
import ipaddress
import locale
import logging
import math
import os
import random
import re
import shlex
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
import zipfile
from collections import Counter, deque
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from gi.repository import GLib
from rapidfuzz import fuzz

if TYPE_CHECKING:
	from collections.abc import Callable, Iterable, Iterator
	from typing import IO

	from tauon.t_modules.t_enums import QueueType
	from tauon.t_modules.t_main import TrackClass
	from tauon.t_modules.t_tagscan import TrackFile


@dataclass
class ColourRGBA:
	"""Red, Green, Blue and Alpha

	SDR, ranging from 0 to 255
	"""

	r: int
	g: int
	b: int
	a: int


@dataclass
class RadioStation:
	title: str
	stream_url: str
	country: str = ""
	website_url: str = ""
	icon: str = ""
	stream_url_fallback: str = ""
	# Filename only. Custom station images are kept in the managed
	# ``radio-images`` directory under Tauon's application data directory.
	custom_image: str = ""


@dataclass
class RadioPlaylist:
	name: str
	uid: int
	scroll: int = 0
	stations: list[RadioStation] = field(default_factory=list[RadioStation])


@dataclass
class StarRecord:
	"""Playtime in seconds, 0 to 10 rating, loved/hated status & timestamp

	Hate status is currently not implemented. Integrations such as ListenBrainz use it.
	"""

	playtime: float = 0
	rating: int = 0
	loved: bool = False
	loved_timestamp: float = 0
	hated: bool = False
	hated_timestamp: float = 0


@dataclass
class TauonQueueItem:
	"""TauonQueueItem is [trackid, position, playlist_id, type, album_stage, uid_gen(), auto_stop]

	type:
		0 is a track
		1 is an album

	Old pre-migration queue[6]-style numbering help table:
		0 track_id    (int)
		1 position    (int)
		2 playlist_id (int)
		3 type        (int)
		4 album_stage (int)
		5 uuid_int    (int)
		6 auto_stop   (bool)
	"""

	track_id: int
	position: int
	playlist_id: int
	type: QueueType
	album_stage: int
	uuid_int: int
	auto_stop: bool
	# None follows the source album; a list queues its remaining tracks individually.
	tracks: list[TauonQueueItem] | None = None
	auto_queued: bool = False

	def __post_init__(self) -> None:
		"""Restore nested queue tracks from saved dictionaries."""
		if self.tracks is not None:
			self.tracks = [TauonQueueItem(**track) if isinstance(track, dict) else track for track in self.tracks]


@dataclass
class TauonPlaylist:
	"""Playlist is [Name, playing, playlist_ids, position, hide folder title, selected, uid (1 to 100000000), last_folder, hidden(bool)]

	Old pre-migration pl[6]-style numbering help table:
		0 title (string)
		1 playing (int)
		2 playlist_ids (list of int)
		3 position (int)
		4 hide_title on playlist folders (bool)
		5 selected (int)
		6 uuid_int (int)
		7 last_folder import paths (list[str])
		8 hidden (bool)
		9 locked (bool)
		10 parent_playlist_id <- Filter (int)
		11 persist_time_positioning
	"""

	title: str
	playing: int
	playlist_ids: list[int]
	position: int  # View Position
	hide_title: bool  # hide playlist folder titles (bool)
	selected: int
	uuid_int: int
	last_folder: list[str]  # last folder import paths
	hidden: bool
	locked: bool
	parent_playlist_id: int  # Filter parent playlist id
	persist_time_positioning: bool  # Persist time positioning
	playlist_file: str = ""  # Playlist may be automatically loaded to and from this filepath
	auto_export: bool = False
	auto_import: bool = False
	relative_export: bool = False
	export_type: str = "xspf"
	file_size: int = 0  # if this is different from last time we'll rescan it
	pre_sort_ids: list[int] = field(default_factory=list)  # Order before the first column sort, empty when none
	# Layout shown on entering the playlist: {"pos", "kind", "ref", "title"} as captured from the layout order
	default_layout: dict | None = None
	auto_scan: bool = False  # Rescan last_folder on startup and when files change
	private: bool = False  # Plays from here are never scrobbled or shown on Discord


def restore_track_order(saved: list[int], current: list[int]) -> list[int]:
	"""Arrange current in saved's order; tracks absent from saved keep their order at the end."""
	remaining = Counter(current)
	order = []
	for track_id in (*saved, *current):
		if remaining[track_id] > 0:
			order.append(track_id)
			remaining[track_id] -= 1
	return order


def N_(m: str) -> str:  # noqa: N802 - N_() is the standard gettext no-op marker name
	"""Mark a string for extraction without translating it yet.

	For strings defined before the translation catalogue is loaded (module
	and class-level tables); translate at the point of use with ``_()``.
	"""
	return m


@contextmanager
def atomic_save(path: Path | str, mode: str = "wb") -> Iterator[IO]:
	"""Open a file for writing user data without risking the existing copy.

	Yields a handle to a sibling ".tmp" file; on a clean exit the data is
	flushed, fsynced and atomically renamed over the target, so a crash,
	power loss or full disk mid-write leaves the previous file intact. On
	error the temp file is removed and the exception propagates."""
	path = Path(path)
	tmp = path.with_name(path.name + ".tmp")
	file = tmp.open(mode, encoding=None if "b" in mode else "utf-8")
	try:
		yield file
		file.flush()
		os.fsync(file.fileno())
		file.close()
		os.replace(tmp, path)
	except BaseException:
		file.close()
		with suppress(OSError):
			tmp.unlink()
		raise


class Timer:
	"""A seconds based timer"""

	def __init__(self, force: float | None = None) -> None:
		self.start: float = 0
		self.end: float = 0
		self.set()
		if force:
			self.force_set(force)

	def set(self) -> None:
		"""Reset"""
		self.start = time.monotonic()

	def hit(self) -> float:
		"""Return time and reset"""
		self.end = time.monotonic()
		elapsed = self.end - self.start
		self.start = time.monotonic()
		return elapsed

	def get(self) -> float:
		"""Return time only"""
		self.end = time.monotonic()
		return self.end - self.start

	def force_set(self, sec: float) -> None:
		self.start = time.monotonic()
		self.start -= sec


class TestTimer:
	"""Simple bool timer object"""

	def __init__(self, time: float) -> None:
		self.timer = Timer()
		self.time = time

	def test(self) -> bool:
		return self.timer.get() > self.time


class ColourGenCache:
	def __init__(self, saturation: float, luminance: float) -> None:
		self.saturation = saturation
		self.luminance = luminance
		self.store: dict[str, ColourRGBA] = {}

	def get(self, key: str) -> ColourRGBA:
		if key in self.store:
			return self.store[key]

		colour = random_colour(self.saturation, self.luminance)

		self.store[key] = colour
		return colour


class FunctionStore:
	"""Stores functions and arguments for calling later"""

	def __init__(self) -> None:
		self.items: list[tuple[Callable[..., None], tuple]] = []

	def store(self, function: Callable[..., None], args: tuple = ()) -> None:
		self.items.append((function, args))

	def recall_all(self) -> None:
		while self.items:
			item = self.items.pop()
			item[0](*item[1])


j_chars = "あおいえうんわらまやはなたさかみりひにちしきるゆむぬつすくれめへねてせけをろもほのとそこアイウエオンヲラマハナタサカミヒニチシキルユムフヌツスクレメヘネテセケロヨモホノトソコ"
year_search = re.compile(r"\d{4}")
# Pre-compile the regular expression pattern for dates like YYYY-MM-DD or DD-MM-YYYY
date_pattern = re.compile(r"\b(?:\d{2}([/. -])\d{2}\1(\d{4})|\b(\d{4})([/. -])\d{2}\4\d{2}).*")
# YYYY or YYYY-MM
year_month_pattern = re.compile(r"^(\d{4})$|^(\d{4})([/. -])\d{2}$")

genre_corrections = [
	"J-Pop",
	"J-Rock",
	"K-Pop",
	"Hip-Hop",
]
genre_corrections2 = [x.lower().replace("-", "").replace(" ", "") for x in genre_corrections]

mac_styles = {
	"mac": None,
	"whitesur": None,
	"vimix": None,
	"sweet": None,
	"dracula": [ColourRGBA(248, 58, 67, 255), ColourRGBA(239, 251, 122, 255), ColourRGBA(74, 254, 104, 255)],
	"nordic": None,
	"juno": None,
}

id3_genre_dict = {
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
	59: "Gangsta Rap",
	60: "Top 40",
	61: "Christian Rap",
	62: "Pop/Funk",
	63: "Jungle",
	64: "Native American",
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
	123: "A Cappella",
	124: "Euro-House",
	125: "Dance Hall",
	126: "Goa",
	127: "Drum & Bass",
	128: "Club-House",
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
	148: "Abstract",
	149: "Art Rock",
	150: "Baroque",
	151: "Bhangra",
	152: "Big Beat",
	153: "Breakbeat",
	154: "Chillout",
	155: "Downtempo",
	156: "Dub",
	157: "EBM",
	158: "Eclectic",
	159: "Electro",
	160: "Electroclash",
	161: "Emo",
	162: "Experimental",
	163: "Garage",
	164: "Global",
	165: "IDM",
	166: "Illbient",
	167: "Industro-Goth",
	168: "Jam Band",
	169: "Krautrock",
	170: "Leftfield",
	171: "Lounge",
	172: "Math Rock",
	173: "New Romantic",
	174: "Nu-Breakz",
	175: "Post-Punk",
	176: "Post-Rock",
	177: "Psytrance",
	178: "Shoegaze",
	179: "Space Rock",
	180: "Trop Rock",
	181: "World Music",
	182: "Neoclassical",
	183: "Audiobook",
	184: "Audio Theatre",
	185: "Neue Deutsche Welle",
	186: "Podcast",
	187: "Indie Rock",
	188: "G-Funk",
	189: "Dubstep",
	190: "Garage Rock",
	191: "Psybient",
	192: "Unknown",
}


def tmp_cache_dir() -> str:
	return str(Path(GLib.get_tmp_dir()) / "TauonMusicBox")


def point_proximity_test(a: list[int], b: list[int], p: float) -> bool:
	"""Test given proximity between two 2d points to given square"""
	return abs(a[0] - b[0]) < p and abs(a[1] - b[1]) < p


def point_distance(a: list[int], b: list[int]) -> float:
	"""Get distance between two points"""
	return math.sqrt(abs(a[0] - b[0]) ** 2 + abs(a[1] - b[1]) ** 2)


def rm_16(line: str) -> str:
	"""Removes whatever this is from a line, I forgot"""
	if "ÿ þ" in line:
		for c in line:
			line = line[1:]
			if c == "þ":
				break

		line = line[::2]
	return line


def get_display_time(seconds: float) -> str:
	"""Returns a string from seconds to a compact time format, e.g 2h:23"""
	if math.isinf(seconds) or math.isnan(seconds):
		logging.error("Infinite/NaN time passed to get_display_time()!")
		return "??:??"
	result = divmod(int(seconds), 60)
	if result[0] > 99:
		result = divmod(result[0], 60)
		return str(result[0]) + "h " + str(result[1]).zfill(2)
	return str(result[0]).zfill(2) + ":" + str(result[1]).zfill(2)


def get_clock_time(seconds: float, hours: bool = False) -> str:
	"""Format seconds as mm:ss, or h:mm:ss from an hour up (or always, if `hours`)."""
	if math.isinf(seconds) or math.isnan(seconds):
		logging.error("Infinite/NaN time passed to get_clock_time()!")
		return "??:??"
	m, s = divmod(max(0, int(seconds)), 60)
	h, m = divmod(m, 60)
	if h or hours:
		return f"{h:d}:{m:02d}:{s:02d}"
	return f"{m:02d}:{s:02d}"


def get_hms_time(seconds: float) -> str:
	m, s = divmod(round(seconds), 60)
	h, m = divmod(m, 60)
	if h:
		return f"{h:d}:{m:02d}:{s:02d}"
	return f"{m:02d}:{s:02d}"


def hms_to_seconds(time_str: str) -> int:
	components = time_str.split(":")
	seconds = 0
	if len(components) == 1:  # If only seconds provided
		seconds = int(components[0])
	elif len(components) == 2:  # If minutes and seconds provided
		seconds = int(components[0]) * 60 + int(components[1])
	elif len(components) == 3:  # If hours, minutes, and seconds provided
		seconds = int(components[0]) * 3600 + int(components[1]) * 60 + int(components[2])
	return seconds


# A CUE sheet's BINARY image: headerless CD audio, 2352 byte sectors at 75 a second
CDDA_BYTES_PER_SECOND = 44100 * 2 * 2


def path_extension(path: str | Path) -> str:
	"""A path's extension as written in its name, upper case without the dot."""
	return os.path.splitext(os.path.basename(path))[1][1:].upper()


def is_cdda_image(path: str | Path) -> bool:
	return str(path).lower().endswith(".bin")


def ffmpeg_input_format(path: str | Path) -> list[str]:
	"""FFmpeg input options for sources it can't probe, to go before -i."""
	if is_cdda_image(path):
		return ["-f", "s16le", "-ar", "44100", "-ac", "2"]
	return []


def get_filesize_string(file_bytes: int, rounding: int = 2) -> str:
	"""Creates a string from number of bytes to X MB/kB etc with Locale adjustment"""
	if not file_bytes:
		return "0"
	if file_bytes < 1000:
		line = locale.str(file_bytes) + " B"
	elif file_bytes < 1000000:
		file_kb = round(file_bytes / 1000, rounding)
		line = locale.str(file_kb) + " KB"
	elif file_bytes < 1000000000:
		file_mb = round(file_bytes / 1000000, rounding)
		line = locale.str(file_mb) + " MB"
	else:
		file_mb = round(file_bytes / 1000000000, 1)
		line = locale.str(file_mb) + " GB"
	return line


def get_filesize_string_rounded(file_bytes: int) -> str:
	if not file_bytes:
		return "0"
	if file_bytes < 1000:
		line = str(round(file_bytes)) + " B"
	elif file_bytes < 1000000:
		file_kb = round(file_bytes / 1000)
		line = str(file_kb) + " KB"
	else:
		file_mb = round(file_bytes / 1000000, 1)
		line = str(file_mb) + " MB"
	return line


def get_dsd_rate_name(samplerate: int) -> str | None:
	"""Return the usual name for a DSD bit rate, e.g. "DSD64", or None if it isn't one.

	DSD rates are stored as the raw 1 bit rate, so a DSD64 file reports 2822400
	rather than a sample rate anything like PCM would use. They are always a
	power of two multiple of a base rate, starting at 64x, which is well clear
	of the highest PCM rates in use (768000 is only 16x).
	"""
	if samplerate <= 0:
		return None
	for base in (44100, 48000):
		if samplerate % base:
			continue
		multiplier = samplerate // base
		if multiplier >= 64 and multiplier & (multiplier - 1) == 0:  # power of two
			return f"DSD{multiplier}"
	return None


def get_samplerate_string(samplerate: int) -> str:
	"""Format a sample rate for display, naming DSD rates instead of showing raw Hz"""
	return get_dsd_rate_name(samplerate) or f"{samplerate} Hz"


def get_samplerate_string_short(samplerate: int, bit_depth: int) -> str:
	"""Format a sample rate for the narrow playlist column, as "44.1|16" or "DSD64"."""
	name = get_dsd_rate_name(samplerate)
	if name:
		return name
	return str(round(samplerate / 1000, 1)).rstrip("0").rstrip(".") + "|" + str(bit_depth)


def get_modify_date_string(modify_date: float) -> str:
	ago = round(time.time() - modify_date)
	if ago < 0:
		ago_str = _("Not yet")
	elif ago < 60:  # < minute
		ago_str = _("Now")
	else:
		ago = ago // 60
		if ago < 60:  # minutes
			ago_str = str(ago) + _("min")
		else:
			ago = ago // 60
			if ago < 24:  # hours
				ago_str = str(ago) + _("hr")
			else:
				ago = ago // 24
				if ago < 7:  # days
					ago_str = str(ago) + _("dy")
				elif ago < 31:  # weeks
					ago_str = str(ago // 7) + _("wk")
				elif ago < 90:  # months. dont worry about it
					ago_str = str(ago // 30) + _("mnth")
				else:
					try:
						modify_date = time.localtime(modify_date)
					except Exception:
						ago_str = _("Unknown")
					else:
						if ago < 365:
							ago_str = time.strftime("%d %b", modify_date)
						else:
							ago_str = time.strftime("%b '%y", modify_date)
	return ago_str


def test_lumi(c1: ColourRGBA) -> float:
	"""Estimates the perceived luminance of a colour"""
	return 1 - (0.299 * c1.r + 0.587 * c1.g + 0.114 * c1.b) / 255


def rel_luminance(colour: ColourRGBA) -> float:
	r = colour.r / 255
	g = colour.g / 255
	b = colour.b / 255

	if r < 0.03928:
		r /= 12.90
	else:
		r = ((r + 0.055) / 1.055) ** 2.4

	if g < 0.03928:
		g /= 12.90
	else:
		g = ((g + 0.055) / 1.055) ** 2.4

	if b < 0.03928:
		b /= 12.90
	else:
		b = ((b + 0.055) / 1.055) ** 2.4

	return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(c1: ColourRGBA, c2: ColourRGBA) -> float:
	l1 = rel_luminance(c1)
	l2 = rel_luminance(c2)

	if l2 > l1:
		l2, l1 = l1, l2

	return (l1 + 0.05) / (l2 + 0.05)


def ensure_contrast(colour: ColourRGBA, background: ColourRGBA, minimum: float = 4.5) -> ColourRGBA:
	"""Return the colour, or the nearest variant of it that is readable.

	Theme roles are corrected against the surface they were designed for. Where
	a role is reused on a different surface the result can be unreadable, so the
	drawing code corrects it against the surface actually behind the text. Hue
	and saturation are kept and only lightness moves, falling back to black or
	white when the hue cannot reach the target at any lightness.
	"""
	if contrast_ratio(colour, background) >= minimum:
		return colour
	hue, start, saturation = colorsys.rgb_to_hls(colour.r / 255, colour.g / 255, colour.b / 255)
	# test_lumi is inverted: below 0.5 means a bright background, so darken. A
	# mid-tone background may not have the headroom either way, so if the
	# preferred direction cannot reach the target, try the other one.
	preferred = -0.02 if test_lumi(background) < 0.5 else 0.02
	for step in (preferred, -preferred):
		lightness = start
		for _step in range(50):
			lightness = min(max(lightness + step, 0.0), 1.0)
			red, green, blue = colorsys.hls_to_rgb(hue, lightness, saturation)
			candidate = ColourRGBA(round(red * 255), round(green * 255), round(blue * 255), colour.a)
			if contrast_ratio(candidate, background) >= minimum:
				return candidate
	# Nothing in this hue reaches the target, so take the most contrast there is.
	return max(
		(ColourRGBA(0, 0, 0, colour.a), ColourRGBA(255, 255, 255, colour.a)),
		key=lambda fallback: contrast_ratio(fallback, background),
	)


def _lightness_variants(colour: ColourRGBA) -> list[tuple[float, ColourRGBA]]:
	"""The colour at every lightness in 0.01 steps, keeping hue and saturation."""
	hue, _lightness, saturation = colorsys.rgb_to_hls(colour.r / 255, colour.g / 255, colour.b / 255)
	variants = []
	for step in range(101):
		lightness = step / 100
		red, green, blue = colorsys.hls_to_rgb(hue, lightness, saturation)
		variants.append((lightness, ColourRGBA(round(red * 255), round(green * 255), round(blue * 255), colour.a)))
	return variants


def ensure_distinct(
	colour: ColourRGBA,
	other: ColourRGBA,
	background: ColourRGBA,
	*,
	separation: float = 1.5,
	minimum: float = 4.5,
	other_minimum: float = 3.0,
) -> tuple[ColourRGBA, ColourRGBA]:
	"""Return (colour, other) adjusted so colour stands apart from other.

	Used for the active lyric line among the inactive lines. The two must differ
	by the separation contrast ratio. Hue and saturation are kept and only
	lightness moves.

	colour moves to the nearest lightness that is distinct from other and still
	readable on background (minimum). When other already sits at the readable
	limit, as on mid-tone surfaces, there is no room for that, so colour takes
	its most distinct readable lightness and other fades towards the background
	instead, staying above other_minimum.
	"""
	if contrast_ratio(colour, other) >= separation and contrast_ratio(colour, background) >= minimum:
		return colour, other
	start = colorsys.rgb_to_hls(colour.r / 255, colour.g / 255, colour.b / 255)[1]
	variants = _lightness_variants(colour)
	readable = [item for item in variants if contrast_ratio(item[1], background) >= minimum]
	passing = [item for item in readable if contrast_ratio(item[1], other) >= separation]
	if passing:
		return min(passing, key=lambda item: abs(item[0] - start))[1], other

	if readable:
		colour = max(readable, key=lambda item: contrast_ratio(item[1], other))[1]
	other_start = colorsys.rgb_to_hls(other.r / 255, other.g / 255, other.b / 255)[1]
	other_passing = [
		item
		for item in _lightness_variants(other)
		if contrast_ratio(item[1], colour) >= separation and contrast_ratio(item[1], background) >= other_minimum
	]
	if other_passing:
		return colour, min(other_passing, key=lambda item: abs(item[0] - other_start))[1]

	# Neither can move far enough, so balance colour between both targets.
	colour = max(
		variants,
		key=lambda item: min(
			contrast_ratio(item[1], other) / separation,
			contrast_ratio(item[1], background) / minimum,
		),
	)[1]
	return colour, other


def colour_value(c1: ColourRGBA) -> int:
	"""Give the sum of first 3 elements in a list"""
	return c1.r + c1.g + c1.b


def alpha_blend(colour: ColourRGBA, base: ColourRGBA) -> ColourRGBA:
	"""Performs alpha blending of one colour (RGB-A) onto another (RGB)

	If the base is itself translucent (alpha < 255, e.g. a frosted panel
	fill), its alpha is preserved so the result stays translucent; an opaque
	base yields an opaque result as before.
	"""
	alpha = colour.a / 255
	return ColourRGBA(
		int(alpha * colour.r + (1 - alpha) * base.r),
		int(alpha * colour.g + (1 - alpha) * base.g),
		int(alpha * colour.b + (1 - alpha) * base.b),
		base.a,
	)


def keep_private(library: dict[int, TrackClass], nt: TrackClass) -> None:
	"""Carry the private flag over when a refresh rebuilds a track under the same id."""
	old = library.get(nt.index)
	if old is not None and old is not nt:
		nt.private = old.private


def alpha_mod(colour: ColourRGBA, alpha: int) -> ColourRGBA:
	"""Change the alpha component of an RGBA list"""
	return ColourRGBA(colour.r, colour.g, colour.b, alpha)


def colour_slide(a: ColourRGBA, b: ColourRGBA, x: int, x_limit: int) -> ColourRGBA:
	"""Shift between two colours based on x where x is between 0 and limit"""
	return ColourRGBA(
		min(int(a.r + ((b.r - a.r) * (x / x_limit))), 255),
		min(int(a.g + ((b.g - a.g) * (x / x_limit))), 255),
		min(int(a.b + ((b.b - a.b) * (x / x_limit))), 255),
		255,
	)


def hex_to_rgb(colour: str) -> list[int]:
	colour = colour.strip("#")
	return [int(colour[i : i + 2], 16) for i in (0, 2, 4)] + [255]


def check_equal(lst: list[int]) -> bool:
	"""Check if all the numbers in a list are the same"""
	return not lst or lst.count(lst[0]) == len(lst)


def is_grey(lst: ColourRGBA) -> bool:
	"""Check if R, G, and B have the same values"""
	return lst.r == lst.g == lst.b


def star_count(sec: float, dur: float) -> int:
	"""Give a score from 0-7 based on number of seconds"""
	stars = 0
	if dur and sec / dur > 0.95:
		stars += 1
	if sec > 60 * 15:
		stars += 1
	if sec > 60 * 30:
		stars += 1
	if sec > 60 * 60:
		stars += 1
	if sec > 60 * 60 * 2:
		stars += 1
	if sec > 60 * 60 * 4:
		stars += 1
	if sec > 60 * 60 * 8:
		stars += 1
	if sec > 60 * 60 * 16:
		stars += 1
	return stars


def star_count3(sec: float, dur: float) -> int:
	stars = 0
	if dur and sec / dur > 0.95:
		stars += 1
	if dur and sec / dur > 1.95:
		stars += 1
	if sec > 60 * 5:
		stars += 1
	if sec > 60 * 10:
		stars += 1
	if sec > 60 * 15:
		stars += 1
	if sec > 60 * 20:
		stars += 1
	if sec > 60 * 30:
		stars += 1
	if sec > 60 * 60:
		stars += 1
	if sec > 60 * 60 * 1.5:
		stars += 1
	if sec > 60 * 60 * 1.75:
		stars += 1
	# if sec > 60 * 60 * 2:
	# stars += 1
	return stars


def star_count2(sec: float) -> float:
	"""Give a score from 0.0 - 1.0 based on number of seconds"""
	star = 0
	star += min(sec / (60 * 4), 0.2)
	star += min(sec / (60 * 60), 0.4)
	star += sec / (60 * 60 * 10)
	return float(round(min(star, 1), 1))


def search_magic(terms: str, evaluate: str) -> bool:
	return all(word in evaluate for word in terms.split())


def search_magic_any(terms: str, evaluate: str) -> bool:
	return any(word in evaluate for word in terms.split())


def search_magic_beefy(terms: str, evaluate: str) -> float:
	return (evaluate != " ") * fuzz.partial_ratio(terms, evaluate)


def random_colour(saturation: float, luminance: float) -> ColourRGBA:
	h = round(random.random(), 2)
	colour = colorsys.hls_to_rgb(h, luminance, saturation)
	return ColourRGBA(int(colour[0] * 255), int(colour[1] * 255), int(colour[2] * 255), 255)


def hsl_to_rgb(h: float, s: float, l: float) -> ColourRGBA:
	colour = colorsys.hls_to_rgb(h, l, s)
	return ColourRGBA(int(colour[0] * 255), int(colour[1] * 255), int(colour[2] * 255), 255)


def hls_to_rgb(h: float, l: float, s: float) -> ColourRGBA:
	"""Duplicate HSL function so it works for the less common alt name too"""
	colour = colorsys.hls_to_rgb(h, l, s)
	return ColourRGBA(int(colour[0] * 255), int(colour[1] * 255), int(colour[2] * 255), 255)


def rgb_to_hls(r: float, g: float, b: float) -> tuple[float, float, float]:
	return colorsys.rgb_to_hls(r / 255, g / 255, b / 255)


def hls_hue_mix(base: ColourRGBA, sample: ColourRGBA, amount: float) -> ColourRGBA:
	"""Tint base towards the hue of sample, keeping base's lightness and alpha.

	`amount` scales how much of sample's saturation is mixed in. Only
	near-grey bases pick up the tint — adopting the sample's hue is only
	meaningful for colours with no hue of their own, so the effect fades
	out as the base's saturation rises and coloured accents pass through
	unchanged."""
	bh, bl, bs = colorsys.rgb_to_hls(base.r / 255, base.g / 255, base.b / 255)
	grey_factor = 1.0 - min(1.0, bs / 0.25)
	if grey_factor <= 0:
		return base
	sh, _sl, ss = colorsys.rgb_to_hls(sample.r / 255, sample.g / 255, sample.b / 255)
	# Add the tint to base's own chroma as vectors on the hue wheel, so a
	# muted colour keeps its hue and only shifts by as much tint as it gets
	# (taking the sample's hue outright swapped e.g. a grey-teal for the
	# art's hue, #2269)
	add = ss * amount * grey_factor
	x = bs * math.cos(bh * math.tau) + add * math.cos(sh * math.tau)
	y = bs * math.sin(bh * math.tau) + add * math.sin(sh * math.tau)
	s = min(1.0, math.hypot(x, y))
	h = (math.atan2(y, x) / math.tau) % 1.0
	r, g, b = colorsys.hls_to_rgb(h, bl, s)
	return ColourRGBA(round(r * 255), round(g * 255), round(b * 255), base.a)


def hls_pull_contrast(base: ColourRGBA, backdrop: ColourRGBA, floor: float = 0.18, knee: float = 0.35) -> ColourRGBA:
	"""Ensure base's lightness differs from backdrop's by at least `floor`.

	Lightness deltas below `knee` are remapped linearly into [floor, knee],
	so near-collisions become readable while the ordering of related shades
	(a button's off/over/active states) is preserved rather than all
	clamping to the same value. Hue, saturation and alpha are kept. Only
	ever lightens — a base darker than the backdrop is pushed up past it,
	never darkened further."""
	bh, bl, bs = colorsys.rgb_to_hls(base.r / 255, base.g / 255, base.b / 255)
	_h, kl, _s = colorsys.rgb_to_hls(backdrop.r / 255, backdrop.g / 255, backdrop.b / 255)
	delta = abs(bl - kl)
	if delta >= knee:
		return base
	new_delta = floor + delta * (knee - floor) / knee
	nl = min(1.0, max(bl, kl + new_delta))
	r, g, b = colorsys.hls_to_rgb(bh, nl, bs)
	return ColourRGBA(round(r * 255), round(g * 255), round(b * 255), base.a)


def hls_raise_lightness(colour: ColourRGBA, floor: float, knee: float = 0.55) -> ColourRGBA:
	"""Ensure colour's lightness is at least `floor`.

	hls_pull_contrast against black: the same knee remap, but for the case
	where what ends up behind the colour isn't knowable (the desktop showing
	through a translucent window), so there is no backdrop to measure
	against and only an absolute floor can be set."""
	return hls_pull_contrast(colour, ColourRGBA(0, 0, 0, colour.a), floor, knee)


_TITLE_OPEN = "([{（【［〔"
_TITLE_CLOSE = ")]}）】］〕"


def split_title_brackets(title: str) -> list[tuple[str, bool]]:
	"""Split a title into (text, is_bracketed) runs.

	Only the top-level bracket groups that end the title are bracketed runs
	("Song (Live) [Remastered]"); one in the middle ("Song (feat. X) Remix")
	or opening it ("(I Can't Get No) Satisfaction") stays part of the title.
	Unpaired brackets are plain text."""
	groups: list[tuple[int, int]] = []  # Top-level (start, end) of closed groups
	opened: list[tuple[int, int]] = []  # (position, bracket type) still waiting to close
	for i, ch in enumerate(title):
		if ch in _TITLE_OPEN:
			opened.append((i, _TITLE_OPEN.index(ch)))
		elif ch in _TITLE_CLOSE:
			kind = _TITLE_CLOSE.index(ch)
			match = next((n for n in range(len(opened) - 1, -1, -1) if opened[n][1] == kind), None)
			if match is None:
				continue
			begin = opened[match][0]
			del opened[match:]
			# This group swallows any closed inside it
			while groups and groups[-1][0] > begin:
				groups.pop()
			groups.append((begin, i + 1))

	runs: list[tuple[str, bool]] = []
	start = 0
	for begin, end in groups:
		if not title[:begin].strip():
			continue
		if begin > start:
			runs.append((title[start:begin], False))
		runs.append((title[begin:end], True))
		start = end
	if start < len(title):
		runs.append((title[start:], False))
	# Keep the trailing groups (and the spaces between them) dimmed
	k = len(runs)
	while k > 0 and (runs[k - 1][1] or not runs[k - 1][0].strip()):
		k -= 1
	while k < len(runs) and not runs[k][1]:
		k += 1
	if k == len(runs):
		return [(title, False)] if title else []
	if k > 0:
		runs = [("".join(text for text, _dim in runs[:k]), False), *runs[k:]]
	return runs


_neutral_ink_cache: dict[tuple[int, ...], ColourRGBA] = {}


def neutral_ink(text: ColourRGBA, background: ColourRGBA, weight: float = 0.4) -> ColourRGBA:
	"""A muted, near-grey ink for secondary text next to `text` on `background`.

	Its contrast against the background is `weight` of the way (on a log
	scale) from the background to `text`, at least 2:1 where the text has
	more, so it reads dimmer than the main text on dark and light themes
	alike. The hue comes from the background, with some of its saturation
	kept, so it sits in the theme instead of being a flat grey. Alpha is
	taken from `text`."""
	key = (text.r, text.g, text.b, background.r, background.g, background.b, round(weight * 100))
	cached = _neutral_ink_cache.get(key)
	if cached is None:
		bg_l = rel_luminance(background) + 0.05
		fg_l = rel_luminance(text) + 0.05
		# Contrast to aim for, with a readable floor that stays below the text's own
		contrast = max(fg_l, bg_l) / min(fg_l, bg_l)
		contrast = max(contrast ** weight, min(2.0, contrast ** 0.7))
		target = (bg_l * contrast if fg_l > bg_l else bg_l / contrast) - 0.05
		h, _l, s = colorsys.rgb_to_hls(background.r / 255, background.g / 255, background.b / 255)
		s = min(s * 0.6, 0.28)
		low, high = 0.0, 1.0
		for _i in range(14):
			mid = (low + high) / 2
			r, g, b = colorsys.hls_to_rgb(h, mid, s)
			if rel_luminance(ColourRGBA(round(r * 255), round(g * 255), round(b * 255), 255)) < target:
				low = mid
			else:
				high = mid
		r, g, b = colorsys.hls_to_rgb(h, (low + high) / 2, s)
		cached = ColourRGBA(round(r * 255), round(g * 255), round(b * 255), 255)
		if len(_neutral_ink_cache) > 256:
			_neutral_ink_cache.clear()
		_neutral_ink_cache[key] = cached
	return ColourRGBA(cached.r, cached.g, cached.b, text.a)


def rgb_add_hls(source: ColourRGBA, h: float = 0, l: float = 0, s: float = 0) -> ColourRGBA:
	c = colorsys.rgb_to_hls(source.r / 255, source.g / 255, source.b / 255)
	colour = colorsys.hls_to_rgb(c[0] + h, min(max(c[1] + l, 0), 1), min(max(c[2] + s, 0), 1))
	return ColourRGBA(int(colour[0] * 255), int(colour[1] * 255), int(colour[2] * 255), source.a)


def hue_matched(
	background: ColourRGBA, reference: ColourRGBA, alpha: int | None = None,
	lighten: float = 0.0, desaturate: float = 0.0,
) -> ColourRGBA:
	"""Recolour ``reference`` onto the hue of ``background``.

	Takes the reference's saturation and lightness — so the tint keeps its
	character — but the background's hue, so it belongs to the theme rather
	than being fixed. ``lighten`` (0-1) moves the result that fraction of the
	way to white and ``desaturate`` (0-1) that fraction of the way to grey,
	for a softer, more readable tint. A background with almost no saturation
	has no meaningful hue, so the reference keeps its own.
	"""
	if alpha is None:
		alpha = reference.a
	bh, _bl, bs = colorsys.rgb_to_hls(background.r / 255, background.g / 255, background.b / 255)
	rh, rl, rs = colorsys.rgb_to_hls(reference.r / 255, reference.g / 255, reference.b / 255)
	if bs >= 0.08:
		rh = bh
	rl += (1 - rl) * min(max(lighten, 0), 1)
	rs *= 1 - min(max(desaturate, 0), 1)
	r, g, b = colorsys.hls_to_rgb(rh, rl, rs)
	return ColourRGBA(round(r * 255), round(g * 255), round(b * 255), alpha)


def is_light(colour: ColourRGBA) -> bool:
	return test_lumi(colour) < 0.2


def folder_file_scan(path: str, extensions: set[str]) -> float:
	match = 0
	count = 0
	suffixes = tuple(f".{ext.lower()}" for ext in extensions)
	for directory, _directory_names, filenames in os.walk(path):
		count += len(filenames)
		relative = os.path.relpath(directory, path)
		if any(part.startswith(".") for part in Path(relative).parts):
			continue
		match += sum(not filename.startswith(".") and os.path.normcase(filename).endswith(suffixes) for filename in filenames)

	if count == 0:
		return 0

	if count < 5 and match > 0:
		return 1

	return match / count


def is_ignorable_file(string: str) -> bool:
	return any(s in string for s in ["Thumbs.db", ".log", "desktop.ini", "DS_Store", ".nfo", "yric"])


def get_year_from_string(s: str) -> str:
	"""Gets year in form of YYYY from a string

	Example usage:
		example_string = "Event date: 2021-12-31."
		print(get_year_from_string(example_string))
		> "2021"
	"""
	# Search for the pattern in the string
	match = date_pattern.search(s)

	# Extract and return the year if a match is found
	if match:
		return match.group(2) or match.group(3)

	match2 = year_month_pattern.search(s)
	if match2:
		return match2.group(1) or match2.group(2)

	return ""


STREAM_SCHEMES = ("http", "https", "icy", "rtsp", "rtsps", "rtmp", "rtmps", "mms", "mmsh", "mmst")


def is_stream_url(url: str) -> bool:
	"""Whether url uses a protocol a radio station can be played from"""
	scheme, sep, _rest = url.partition("://")
	return bool(sep) and scheme.lower() in STREAM_SCHEMES


def is_http_url(url: str) -> bool:
	return url.lower().startswith(("http://", "https://"))


# What fits on a message box line without running off a small window
MESSAGE_TEXT_LIMIT = 90


def short_text(text: object, limit: int = MESSAGE_TEXT_LIMIT) -> str:
	"""Text on one line, cut to a length that fits a message box."""
	line = " ".join(str(text).split())
	return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def describe_http_status(status: int) -> str:
	"""A short reason for an HTTP error status, to show the user."""
	if status == 401:
		return _("The server refused the login. Check the username and password.")
	if status == 403:
		return _("The server refused the request (403).")
	if status == 404:
		return _("The server couldn't find it (404).")
	if status == 429:
		return _("The server is limiting requests. Try again shortly.")
	if status >= 500:
		return _("The server had a problem ({code}).").format(code=status)
	return _("The server returned an error ({code}).").format(code=status)


def describe_error(error: BaseException) -> str:
	"""A short reason for a failed network or file operation, to show the user.

	Libraries wrap the real cause several layers deep, and their own text is long and technical,
	so this goes by what kind of failure it was. The log keeps the detail.
	"""
	# The error, and whatever it wraps
	chain: list[BaseException] = []
	pending = [error]
	while pending and len(chain) < 16:
		item = pending.pop()
		if any(item is seen for seen in chain):
			continue
		chain.append(item)
		for inner in (item.__cause__, item.__context__, getattr(item, "reason", None), *getattr(item, "args", ())):
			if isinstance(inner, BaseException):
				pending.append(inner)

	names = {type(e).__name__ for e in chain}
	text = " ".join(str(e) for e in chain).lower()
	codes = {e.errno for e in chain if isinstance(e, OSError) and e.errno}

	def named(*parts: str) -> bool:
		return any(part in name for part in parts for name in names)

	def says(*phrases: str) -> bool:
		return any(phrase in text for phrase in phrases)

	if any(isinstance(e, ssl.SSLError) for e in chain) or named("SSL") or says("certificate verify failed"):
		return _("Couldn't make a secure connection to the server.")
	if any(isinstance(e, socket.gaierror) for e in chain) or named("NameResolution") or says(
			"name or service not known", "nodename nor servname", "getaddrinfo failed", "name resolution"):
		return _("Couldn't find the server. Check the address and your connection.")
	if any(isinstance(e, TimeoutError) for e in chain) or named("Timeout") or says("timed out"):
		return _("The server took too long to respond.")
	if codes & {errno.ECONNREFUSED} or named("ConnectionRefused") or says("connection refused", "actively refused"):
		return _("The server refused the connection. Is it running?")
	if codes & {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN} or says(
			"network is unreachable", "no route to host", "network is down"):
		return _("No network connection.")
	if codes & {errno.ECONNRESET, errno.EPIPE, errno.ECONNABORTED} or named(
			"ConnectionReset", "RemoteDisconnected", "IncompleteRead", "ChunkedEncoding", "BrokenPipe") or says(
			"connection aborted", "connection reset"):
		return _("The connection to the server was lost.")
	for e in chain:
		status = getattr(e, "code", None)
		if not isinstance(status, int):
			status = getattr(getattr(e, "response", None), "status_code", None)
		if isinstance(status, int) and 400 <= status < 600:
			return describe_http_status(status)
	if named("JSONDecodeError"):
		return _("The server sent a reply that couldn't be read.")
	if named("ConnectionError", "URLError", "ProxyError"):
		return _("Couldn't reach the server.")
	if any(isinstance(e, FileNotFoundError) for e in chain):
		return _("File not found.")
	if any(isinstance(e, PermissionError) for e in chain):
		return _("Permission denied.")
	if isinstance(error, OSError) and error.strerror:
		return short_text(error.strerror)
	return short_text(str(error) or type(error).__name__)


def describe_response(response: object) -> str:
	"""A short reason for a failed HTTP response, with the server's own words when it gave a brief message."""
	status = getattr(response, "status_code", 0) or 0
	message = ""
	with suppress(Exception):
		data = response.json()
		if isinstance(data, dict):
			found = data.get("message") or data.get("error") or data.get("detail")
			if isinstance(found, dict):
				found = found.get("message") or found.get("desc")
			if isinstance(found, str):
				message = short_text(found, 60)
	reason = describe_http_status(status) if status >= 400 else _("The server returned an error.")
	return short_text(f"{reason} {message}") if message else reason


def with_url_scheme(url: str, default_port: int) -> str:
	"""Add the scheme a server URL was typed without.

	http for servers on this machine or the local network, or on the server's own default port,
	which is plain http. https for anything else, as remote servers sit behind a TLS proxy and
	guessing http there would send the password unencrypted.
	"""
	url = url.strip()
	if not url or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", url):
		return url
	try:
		parts = urllib.parse.urlsplit("//" + url)
		host, port = (parts.hostname or "").lower(), parts.port
	except ValueError:
		return url
	# A bare name like "nas" only resolves on the local network
	local = port == default_port or host == "localhost" or host.endswith(".local") or "." not in host.strip("[]")
	with suppress(ValueError):
		address = ipaddress.ip_address(host)
		local = local or address.is_private or address.is_loopback or address.is_link_local
	return ("http://" if local else "https://") + url


def normalise_stream_url(url: str) -> str:
	"""Rewrite scheme aliases to ones the proxy and FFmpeg understand

	icy:// is Shoutcast/Icecast shorthand for HTTP. FFmpeg has no plain mms://,
	and MMS over HTTP is what servers still running it speak.
	"""
	lower = url.lower()
	if lower.startswith("icy://"):
		return "http://" + url[6:]
	if lower.startswith("mms://"):
		return "mmsh://" + url[6:]
	return url


def decode_playlist_text(data: bytes) -> str:
	"""Decode playlist file bytes, stripping any UTF-8 BOM

	Older M3U/PLS files are often Windows-1252 or Latin-1 rather than UTF-8.
	"""
	for encoding in ("utf-8-sig", "cp1252"):
		try:
			return data.decode(encoding)
		except UnicodeDecodeError:
			pass
	return data.decode("latin-1")


def is_music_related(string: str) -> bool:
	for s in [
		"Folder.jpg",
		"folder.jpg",
		"Cover.jpg",
		"cover.jpg",
		"AlbumArt",
		".m3u",
		".m3u8",
		".cue",
		".CUE",
	]:
		if s in string:
			return True
	return False


def archive_file_scan(path: str, extensions: set[str], launch_prefix: str = "") -> float:
	"""Get ratio of given file extensions in archive"""
	ext = os.path.splitext(path)[1][1:].lower()
	# logging.info(path)
	# logging.info(ext)
	try:
		if ext == "rar":
			matches = 0
			count = 0
			line = (
				launch_prefix + "unrar lb -p- " + shlex.quote(path) + " " + shlex.quote(os.path.dirname(path)) + os.sep
			)
			result = subprocess.run(shlex.split(line), stdout=subprocess.PIPE, check=True)
			file_list = result.stdout.decode("utf-8", "ignore").split("\n")
			# logging.info(file_list)
			for fi in file_list:
				for ty in extensions:
					if fi[len(ty) * -1 :].lower() == ty:
						matches += 1
						break
					if is_ignorable_file(fi):
						count -= 1
						break
					if is_music_related(fi):
						matches += 5
				count += 1
			if count > 200:
				# logging.info("RAR archive has many files")
				# logging.info("   --- " + path)
				return 0
			if matches == 0:
				# logging.info("RAR archive does not appear to contain audio files")
				# logging.info("   --- " + path)
				return 0
			if count == 0:
				# logging.info("Archive has no files")
				# logging.info("   --- " + path)
				return 0

		elif ext == "7z":
			matches = 0
			count = 0
			line = launch_prefix + "7z l " + shlex.quote(path)  # + " " + shlex.quote(os.path.dirname(path)) + os.sep
			result = subprocess.run(shlex.split(line), stdout=subprocess.PIPE, check=True)
			file_list = result.stdout.decode("utf-8", "ignore").split("\n")
			# logging.info(file_list)

			for fi in file_list:
				if "....A" not in fi:
					continue
				for ty in extensions:
					if fi[len(ty) * -1 :].lower() == ty:
						matches += 1
						break
					if is_ignorable_file(fi):
						count -= 1
						break
					if is_music_related(fi):
						matches += 5
				count += 1

			if count > 200:
				# logging.info("7z archive has many files")
				# logging.info("   --- " + path)
				return 0
			if matches == 0:
				# logging.info("7z archive does not appear to contain audio files")
				# logging.info("   --- " + path)
				return 0
			if count == 0:
				# logging.info("7z archive has no files")
				# logging.info("   --- " + path)
				return 0

		elif ext == "zip":
			with zipfile.ZipFile(path, "r") as zip_ref:
				matches = 0
				count = 0
				# logging.info(zip_ref.namelist())
				for fi in zip_ref.namelist():
					for ty in extensions:
						if fi[len(ty) * -1 :].lower() == ty:
							matches += 1
							break
						if is_ignorable_file(fi):
							count -= 1
							break
						if is_music_related(fi):
							matches += 5
					count += 1
				if count == 0:
					# logging.info("Archive has no files")
					# logging.info("   --- " + path)
					return 0
				if count > 300:
					# logging.info("Zip archive has many files")
					# logging.info("   --- " + path)
					return 0
				if matches == 0:
					# logging.info("Zip archive does not appear to contain audio files")
					# logging.info("   --- " + path)
					return 0
		else:
			return 0

	except Exception:
		logging.exception("Archive test error")

		return 0

	if count == 0:
		return 0

	ratio = matches / count
	if count < 5 and matches > 0:
		ratio = 100
	return ratio


def get_folder_size(path: str) -> int:
	total_size = 0
	for dirpath, dirnames, filenames in os.walk(path):
		for f in filenames:
			fp = os.path.join(dirpath, f)
			total_size += os.path.getsize(fp)
	return total_size


def filename_safe(text: str, sub: str = "") -> str:
	for cha in '/\\<>:"|?*':
		text = text.replace(cha, sub)
	return text.rstrip(" .")


def filename_to_metadata(filename: str) -> tuple[str, str]:
	# Remove the file extension
	name_without_extension = filename.rsplit(".", 1)[0]

	# Remove leading track numbers if present
	name_without_track_number = re.sub(r"^\d{1,2}[. -]+", "", name_without_extension)

	# Split the filename on ' - ' to separate the artist and the title
	if " - " in name_without_track_number:
		artist, title = name_without_track_number.split(" - ", 1)
	else:
		# If ' - ' is not present, return the whole name as title and empty string as artist
		artist = ""
		title = name_without_track_number

	return artist, title


# "feat", "ft." or "featuring" as a word, so names like "Defeater" stay whole
_FEATURED = re.compile(r"[\s(\[](?:feat\b|featuring\b|ft\.)", re.IGNORECASE)


def strip_featured(artist: str) -> str:
	"""Artist text before any featured-artist credit."""
	return _FEATURED.split(artist, maxsplit=1)[0].strip()


def get_artist_strip_feat(track_object: TrackClass) -> str:
	artist_name = track_object.artist  # .lower()
	if track_object.artists:
		artist_name = track_object.artists[0]
	elif track_object.album_artist:
		if (
			"feat." in artist_name
			or "pres." in artist_name
			or ", " in artist_name
			or "; " in artist_name
			or "& " in artist_name
			or "ft. " in artist_name
			or not artist_name
		):
			if track_object.album_artist.lower() != "va" and track_object.album_artist.lower() != "various artists":
				artist_name = track_object.album_artist
	return artist_name


def _artist_credit(text: str, names: list[str] | None) -> str:
	"""An artist field as tagged, or the first name when it's only a joined list like "A; B"."""
	if not text:
		return names[0] if names else ""
	for separator in (";", "·", "•", " / ", "|", "\\") if names else ():
		pieces = [piece.strip() for piece in text.split(separator)]
		if len(pieces) > 1 and all(piece in names for piece in pieces):
			return pieces[0]
	return text


def get_scrobble_artist(track: TrackClass, prefer_album_artist: bool) -> str:
	"""The one artist name to scrobble a track under: the track artist as tagged, or the album artist if preferred.

	A various artists album always goes by its track artists.
	"""
	artist = _artist_credit(track.artist, track.artists)
	album_artist = _artist_credit(track.album_artist, getattr(track, "album_artists", None))
	if album_artist.lower() in ("va", "various", "various artists"):
		album_artist = ""
	return album_artist or artist if prefer_album_artist else artist or album_artist


_REMASTERED = (
	r"(?:(?:\d{4}|digital(?:ly)?|version|edition)\s+(?:-\s+)?)*remaster(?:ed)?"
	r"(?:\s+(?:in\s+)?(?:\d{4}|version|edition))*")
_REMASTERED_SUFFIX = re.compile(
	rf"(?:\s*[(\[]\s*{_REMASTERED}\s*[)\]]|\s+[-\u2013\u2014/]\s+{_REMASTERED})\s*$", re.IGNORECASE)


def strip_remastered(text: str) -> str:
	"""A title without a trailing "(Remastered)", "[2011 Remaster]" or " - Remastered 2009"."""
	if "remaster" not in text.lower():
		return text
	return _REMASTERED_SUFFIX.sub("", text).rstrip() or text


def get_scrobble_title(title: str, strip: bool) -> str:
	"""A track or album title as it's scrobbled."""
	return strip_remastered(title) if strip else title


def lastfm_artist_names(track_object: TrackClass) -> list[str]:
	"""Artist names a last.fm entry for this track may be filed under."""
	names: list[str] = []
	for name in (get_artist_strip_feat(track_object), track_object.artist, *(track_object.artists or ())):
		if name and name not in names:
			names.append(name)
	return names


def get_artist_safe(track: TrackClass | None) -> str:
	if track:
		artists = track.album_artists if track.album_artist else track.artists
		artist = track.album_artist or track.artist
		if artists:
			artist = artists[0]
		artist = filename_safe(artist)
		artist = strip_featured(artist)
		artist = artist.split(", ")[0]
		return artist.split("; ")[0]
	return ""


def get_first_artist(artist: str) -> str:
	if not artist:
		return ""
	for sep in ("ft. ", "feat. ", "feat(", " & ", " &", " ; ", ";", ", ", ",", " · ", " • "):
		idx = artist.find(sep)
		if idx != -1:
			artist = artist[:idx]
			break
	return artist.strip()


def get_split_artists(track: TrackClass) -> list[str]:
	if track.artists is not None:
		return track.artists
	artist = strip_featured(track.artist)
	return [name for name in (part.strip() for part in re.split(r"[;,&] ", artist)) if name]


def apply_scrobble_counts(
	tracks: Iterable[TrackClass],
	counts: dict[tuple[str, str], int],
	artist_names: Callable[[TrackClass], Iterable[str]],
	strip: bool = False,
) -> int:
	"""Set lfm_scrobbles from lowercased (artist, title) play counts.

	A track's count is the sum over every distinct name artist_names gives it. With strip, plays
	scrobbled without its "(Remastered)" count too.
	Tracks with no match keep their old value. Returns how many were updated.
	"""
	if not counts:
		return 0
	titles = {title for _artist, title in counts}
	updated = 0
	for track in tracks:
		found = {title.lower() for title in (track.title, get_scrobble_title(track.title, strip))} & titles
		if not found:
			continue
		names = {name.lower() for name in artist_names(track) if name}
		total = sum(counts.get((name, title), 0) for name in names for title in found)
		if total:
			track.lfm_scrobbles = total
			updated += 1
	return updated


def coll_rect(rect1: list[int], rect2: list[int]) -> bool:
	return not (
		rect1[0] + rect1[2] < rect2[0]
		or rect1[1] + rect1[3] < rect2[1]
		or rect1[0] > rect2[0] + rect2[2]
		or rect1[1] > rect2[1] + rect2[3]
	)


def commonprefix(parents: str) -> str:
	cp: list[str] = []
	ls = [p.split("/") for p in parents]
	ml = min(len(p) for p in ls)

	for i in range(ml):
		s = set(p[i] for p in ls)
		if len(s) != 1:
			break

		cp.append(s.pop())

	return "/".join(cp)


def fader_timer(time_point: float, start: float, duration: float, off: bool = True, fade_range: int = 255) -> int:
	if time_point < start:
		fade = fade_range
	elif time_point < start + duration:
		p = (time_point - start) / duration
		fade = int(fade_range - (fade_range * p))
	else:
		fade = 0

	return fade


def grow_rect(rect: tuple[int, int, int, int], px: int) -> tuple[int, int, int, int]:
	return rect[0] - px, rect[1] - px, rect[2] + px * 2, rect[3] + px * 2


# def get_hash(f_path, mode='sha256'):
# h = hashlib.new(mode)
# with open(f_path, 'rb') as file:
# data = file.read()
# h.update(data)
# digest = h.hexdigest()
# return digest


def subtract_rect(
	base: tuple[int, int, int, int],
	hole: tuple[int, int, int, int],
) -> tuple[
	tuple[int, int, int, int],
	tuple[int, int, int, int],
	tuple[int, int, int, int],
	tuple[int, int, int, int],
]:
	"""Return 4 rects from 1 minus 1 inner (with overlaps)"""
	west = base[0], base[1], hole[0], base[3]
	north = base[0], base[1], base[2], hole[1] - base[1]
	east = base[0] + hole[0] + hole[2], base[1], base[2] - (hole[0] + hole[2]), base[3]
	south = base[0], hole[1] + hole[3], base[2], base[3] - hole[3] - 2

	return west, north, east, south


def genre_correct(text: str) -> str:
	parsed = text.lower().replace("-", "").replace(" ", "").strip()
	if parsed.startswith("post"):
		return ("Post-" + parsed[4:]).title()
	if parsed in genre_corrections2:
		return genre_corrections[genre_corrections2.index(parsed)]
	return text.title().strip()


def reduce_paths(paths: list[str]) -> None:
	"""In-place remove of redundant sub-paths from list of folder paths"""
	paths[:] = list(set(paths))[:]  # remove duplicates

	while "" in paths:
		paths.remove("")

	while True:
		remove_path = False
		for i in reversed(range(len(paths))):
			path = paths[i].rstrip("\\/")

			for b in reversed(range(len(paths))):
				path2 = paths[b].rstrip("\\/")

				if len(path) > len(path2) and path.startswith(path2) and path[len(path2)] in ("/", "\\"):
					del paths[i]
					remove_path = True
					break

			if remove_path:
				break
		if not remove_path:
			break


def fit_box(inner: tuple[int, int], outer: tuple[int, int]) -> tuple[int, int]:
	scale = min(outer[0] / inner[0], outer[1] / inner[1])
	return round(inner[0] * scale), round(inner[1] * scale)


def seconds_to_day_hms(seconds: float, s_day: float, s_days: float) -> str:
	days, seconds = divmod(seconds, 86400)
	hours, seconds = divmod(seconds, 3600)
	minutes, seconds = divmod(seconds, 60)

	unit = s_day if days == 1 else s_days
	return f"{int(days)} {unit}, {int(hours)}:{int(minutes):02}:{int(seconds):02}"


def shooter(func: Callable[..., None], args: tuple = ()) -> None:
	shoot = threading.Thread(target=func, args=args)
	shoot.daemon = True
	shoot.start()


def d_date_display(track: TrackClass) -> str:
	if track.rdat is not None and str(track.date) != track.rdat:
		return str(track.date) + " → " + track.rdat
	return str(track.date)


def d_date_display2(track: TrackClass) -> str:
	if track.rdat is not None and str(get_year_from_string(track.date)) != get_year_from_string(track.rdat):
		return str(get_year_from_string(track.date)) + " → " + get_year_from_string(track.rdat)
	return str(get_year_from_string(track.date))


def process_odat(nt: TrackFile, odat: str) -> None:
	if (
		odat
		and odat != nt.date
		and odat != nt.date[:4]
		and odat != nt.date[-4:]
		and nt.date != odat[:4]
		and nt.date != odat[-4:]
	):
		if not nt.date:
			nt.date = odat
		else:
			nt.rdat = nt.date
			nt.date = odat


def clean_string(s: str) -> str:
	return s.encode("utf-8", "surrogatepass").decode("utf-8", "replace")


def display_path(path: str) -> str:
	"""A stored path (always "/" separated) as the user's OS writes it, for display or copying."""
	if os.name == "nt":
		return path.replace("/", "\\")
	return path


def uri_parse(s: str) -> str:
	"""Return the path for a file:// URI. Plain paths may contain a literal %, so are not decoded."""
	s = s.replace("\r", "")
	if s.startswith("file://"):
		s = urllib.parse.unquote(s.removeprefix("file://"))
	return s


def sleep_timeout(condition_function: Callable[[], bool], time_limit: int = 2) -> None:
	if condition_function():
		return
	timer = Timer()
	timer.set()
	while not condition_function():
		time.sleep(0.01)
		if timer.get() > time_limit:
			break


def tryint(string: str) -> int | str:
	try:
		return int(string)
	except ValueError:
		return string
	except Exception:
		logging.exception("Unknown error trying to convert string to int!")
		return string


class FPSCounter:
	"""A robust FPS counter that handles pauses and provides smooth measurements.

	Args:
		window_size: Number of frames to average over (default: 60)
		min_update_interval: Minimum time between updates in seconds (default: 0.1)
		max_frame_time: Maximum expected frame time in seconds. If exceeded,
						frame is considered anomalous (default: 1.0)

	"""

	def __init__(self, window_size: int = 60, min_update_interval: float = 0.1, max_frame_time: float = 1.0) -> None:
		self.window_size = window_size
		self.min_update_interval = min_update_interval
		self.max_frame_time = max_frame_time

		self.frame_times = deque(maxlen=window_size)
		self.last_tick_time: float | None = None
		self.last_update_time: float | None = None
		self.cached_fps: float = 0.0
		self.frame_count: int = 0

	def tick(self) -> None:
		"""Call this once per frame to record the frame timing."""
		current_time = time.perf_counter()

		if self.last_tick_time is not None:
			frame_time = current_time - self.last_tick_time

			# Ignore anomalous frame times (e.g., after a pause)
			if frame_time <= self.max_frame_time:
				self.frame_times.append(frame_time)

		self.last_tick_time = current_time
		self.frame_count += 1

	def get(self) -> float:
		"""Get the current FPS value.

		Returns the cached value if called within min_update_interval,
		otherwise recalculates based on recent frame times.

		Returns:
			float: Current FPS value, or 0.0 if insufficient data

		"""
		current_time = time.perf_counter()

		# Return cached value if we updated recently
		if self.last_update_time is not None and current_time - self.last_update_time < self.min_update_interval:
			return self.cached_fps

		# Calculate new FPS value
		if len(self.frame_times) == 0:
			self.cached_fps = 0.0
		else:
			avg_frame_time = sum(self.frame_times) / len(self.frame_times)
			self.cached_fps = 1.0 / avg_frame_time if avg_frame_time > 0 else 0.0

		self.last_update_time = current_time
		return self.cached_fps

	def reset(self) -> None:
		"""Reset the FPS counter."""
		self.frame_times.clear()
		self.last_tick_time = None
		self.last_update_time = None
		self.cached_fps = 0.0
		self.frame_count = 0
