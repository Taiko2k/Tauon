"""Tauon Music Box - Lyrics scrape/fetch module

You can add lyric providers in this module

Create a function that takes artist and title, and returns lyrics as a str
If failed to find lyrics, you can return None or raise an exception.
Finally add provider name and function reference to lyric_sources dict below
"""

# Copyright © 2018-2023, Taiko2k captain(dot)gxj(at)gmail.com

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

import json
import logging
import re
import unicodedata
import urllib.parse
from http import HTTPStatus

import requests

from tauon.t_modules.t_romaji import has_japanese_kana, romanize_japanese


def ovh(
	artist: str, title: str, user_agent: str = "unused here but it needs to exist in every lyrics function"
) -> tuple[str, str]:
	"""Get lyrics from lyrics.ovh API"""
	q = urllib.parse.quote(f"{artist}/{title}")
	point = f"https://api.lyrics.ovh/v1/{q}"
	r = requests.get(point, timeout=10)
	if r.status_code == HTTPStatus.OK:
		j = r.json()
		return j["lyrics"], ""
	return "", ""


def _yaml_scalar(value: str) -> str:
	"""Decode a flow scalar the way LRCLIB's Lyricsfile YAML writes them"""
	value = value.strip()
	if len(value) >= 2 and value[0] == value[-1] == "'":
		return value[1:-1].replace("''", "'")
	if len(value) >= 2 and value[0] == value[-1] == '"':
		try:
			return json.loads(value)
		except ValueError:
			return value[1:-1]
	return value


def _lrc_stamp(ms: int) -> str:
	return f"{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms // 10 % 100:02d}"


def _yaml_ms(value: str) -> int | None:
	"""Milliseconds from a scalar, None for null or anything unparsable"""
	try:
		return int(float(_yaml_scalar(value)))
	except ValueError:
		return None


def lyricsfile_to_lrc(lyricsfile: str) -> str:
	"""Convert LRCLIB's Lyricsfile YAML to enhanced LRC, or "" without word timings.

	shortcut: reads only the lines/words/text/start_ms/end_ms keys LRCLIB emits,
	switch to a real YAML parser if those values start using block scalars.
	"""
	lines: list[dict] = []
	line_indent = -1
	word_indent = -1
	in_lines = False
	for raw in lyricsfile.splitlines():
		m = re.match(r"^(\s*)(- )?(\w+):(.*)$", raw)
		if not m:
			continue
		indent, item, key, value = len(m.group(1)), m.group(2), m.group(3), m.group(4)
		if indent == 0 and not item:
			in_lines = key == "lines"
			continue
		if not in_lines:
			continue
		is_word = False
		if item and (line_indent < 0 or indent == line_indent):
			line_indent = indent
			lines.append({"words": []})
		elif item and lines:
			word_indent = indent
			lines[-1]["words"].append({})
			is_word = True
		if not lines:
			continue
		# Word keys sit deeper than the word's "- ", line keys don't
		if is_word or (lines[-1]["words"] and indent > word_indent):
			target = lines[-1]["words"][-1]
		else:
			target = lines[-1]
		if key in ("start_ms", "end_ms"):
			ms = _yaml_ms(value)
			if ms is not None:
				target[key] = ms
		elif key == "text":
			target[key] = _yaml_scalar(value)

	if not any(line["words"] for line in lines):
		return ""
	out: list[str] = []
	for line in lines:
		words = [w for w in line["words"] if "start_ms" in w]
		start = line.get("start_ms", words[0]["start_ms"] if words else None)
		if start is None:
			continue
		if not words:
			out.append(f"[{_lrc_stamp(start)}]{line.get('text', '')}")
			continue
		text = "".join(f"<{_lrc_stamp(w['start_ms'])}>{w.get('text', '')}" for w in words)
		end = line.get("end_ms", words[-1].get("end_ms"))
		if end is not None:
			text += f"<{_lrc_stamp(end)}>"
		out.append(f"[{_lrc_stamp(start)}]{text}")
	return "\n".join(out)


def _lrclib_word_synced(record: dict, artist: str, title: str, headers: dict) -> str:
	"""Enhanced LRC from the record, or from a word-synced copy of the same song.

	Returns "" on any failure so the caller keeps its line-synced lyrics.
	"""
	try:
		if record.get("hasWordSync") and record.get("lyricsfile"):
			return lyricsfile_to_lrc(record["lyricsfile"])
		# Optional extra lookup, so it gives up sooner than the main request
		r = requests.get(
			"https://lrclib.net/api/v2/search",
			headers=headers, params={"track_name": title, "artist_name": artist}, timeout=5)
		if r.status_code != HTTPStatus.OK:
			return ""
		duration = record.get("duration")
		tries = 0
		for hit in r.json():
			if not hit.get("hasWordSync") or hit.get("instrumental"):
				continue
			if (hit.get("trackName") or "").casefold() != title.casefold() \
					or (hit.get("artistName") or "").casefold() != artist.casefold():
				continue
			# LRCLIB matches by duration within 2 seconds, so a different cut is skipped
			if duration and hit.get("duration") and abs(hit["duration"] - duration) > 2:
				continue
			r = requests.get(f"https://lrclib.net/api/get/{hit['id']}", headers=headers, timeout=5)
			if r.status_code == HTTPStatus.OK:
				lrc = lyricsfile_to_lrc(r.json().get("lyricsfile") or "")
				if lrc:
					return lrc
			tries += 1
			if tries >= 2:
				break
	except Exception:
		logging.exception("LRCLIB word-synced lookup failed")
	return ""


def lrclib(artist: str, title: str, user_agent: str = "TauonMusicBox/Devel") -> tuple[str, str]:
	h = {
		"User-Agent": user_agent,
	}

	def _query(track_name: str, artist_name: str) -> tuple[str, str]:
		p = {
			"track_name": track_name,
			"artist_name": artist_name,
		}
		r = requests.get("https://lrclib.net/api/get", headers=h, params=p, timeout=10)
		if r.status_code == HTTPStatus.OK:
			record = r.json()
			plain = record.get("plainLyrics") or ""
			synced = record.get("syncedLyrics") or ""
			if synced:
				# Word-synced lyrics win over line-synced when LRCLIB has them
				synced = _lrclib_word_synced(record, artist_name, track_name, h) or synced
			if plain or synced:
				return plain, synced
		return "", ""

	plain, synced = _query(title, artist)
	if plain or synced:
		return plain, synced

	if has_japanese_kana(title) or has_japanese_kana(artist):
		return _lrclib_romaji(artist, title, h)
	return "", ""


_LONG_VOWELS = str.maketrans("āīūēōâîûêô", "aiueoaiueo")


def _loose_romaji(text: str) -> str:
	"""Fold spacing, case, punctuation and long-vowel spellings so romaji variants compare equal."""
	text = unicodedata.normalize("NFKC", text or "").casefold().translate(_LONG_VOWELS)
	text = re.sub(r"\W", "", text)
	for pair, single in (("ou", "o"), ("oo", "o"), ("uu", "u"), ("aa", "a"), ("ii", "i"), ("ee", "e")):
		text = text.replace(pair, single)
	return text


def _loose_parts(name: str) -> set[str]:
	"""The whole name and each bracketed or dash-separated part, e.g. "夜に駆ける (Yoru ni Kakeru)"."""
	parts = re.split(r"[()\[\]【】（）]| - | / ", name or "")
	return {p for p in map(_loose_romaji, [name or "", *parts]) if p}


def _lrclib_romaji(artist: str, title: str, headers: dict) -> tuple[str, str]:
	"""Find a song listed under romanized names when the exact lookup missed."""
	rom_title = (romanize_japanese(title) if has_japanese_kana(title) else None) or title
	rom_artist = (romanize_japanese(artist) if has_japanese_kana(artist) else None) or artist
	want_title = {_loose_romaji(title), _loose_romaji(rom_title)} - {""}
	want_artist = {_loose_romaji(artist), _loose_romaji(rom_artist)} - {""}
	if not want_title or not want_artist:
		return "", ""
	try:
		r = requests.get(
			"https://lrclib.net/api/search", headers=headers, params={"track_name": rom_title}, timeout=10)
		if r.status_code != HTTPStatus.OK:
			return "", ""
		best = None
		for hit in r.json():
			if hit.get("instrumental") or not (hit.get("plainLyrics") or hit.get("syncedLyrics")):
				continue
			if not (want_title & _loose_parts(hit.get("trackName"))) \
					or not (want_artist & _loose_parts(hit.get("artistName"))):
				continue
			if hit.get("syncedLyrics"):
				best = hit
				break
			best = best or hit
		if best is None:
			return "", ""
		plain = best.get("plainLyrics") or ""
		synced = best.get("syncedLyrics") or ""
		if synced:
			synced = _lrclib_word_synced(
				best, best.get("artistName") or "", best.get("trackName") or "", headers) or synced
		return plain, synced
	except Exception:
		logging.exception("LRCLIB romaji lookup failed")
		return "", ""


def get_lrclib_challenge(user_agent: str = "TauonMusicBox/Devel") -> tuple[str, str]:
	h = {
		"User-Agent": user_agent,
	}
	try:
		r = requests.post("https://lrclib.net/api/request-challenge", headers=h, timeout=10)
	except requests.exceptions.ConnectionError:
		return "", ""
	except Exception:
		logging.exception("Unknown exception")
		return "", ""
	if r.status_code == HTTPStatus.OK:
		p = r.json().get("prefix")
		t = r.json().get("target")
		if p or t:
			return p, t
	return "", ""


lyric_sources = {
	"lyrics.ovh": ovh,
	"LRCLIB": lrclib,
}

uses_scraping: set[str] = set()

provides_synced = {
	"LRCLIB",
}
