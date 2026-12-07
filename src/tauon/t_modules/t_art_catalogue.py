# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""Find public cover art URLs for an album in the Deezer and iTunes catalogues.

Discord can only show art from a public URL. Most commercial releases already
have one in these catalogues, so nothing needs uploading. A result is only
used when its artist and album names match the track's after normalising, so a
loose search hit never puts the wrong cover on a presence.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from typing import TYPE_CHECKING

import requests

if TYPE_CHECKING:
	from collections.abc import Collection

DEEZER_URL = "https://api.deezer.com/search/album"
ITUNES_URL = "https://itunes.apple.com/search"
TIMEOUT_S = 8
RESULT_LIMIT = 10
# A service that errors or rate limits is left alone for this long
BACKOFF_S = 5 * 60
CACHE_MAX_ENTRIES = 2000

# Words that mark an edition of the same release rather than a different one,
# so "(Deluxe Edition)" is dropped but "(Music From The Motion Picture)" stays
_EDITION_WORDS = (
	r"deluxe|edition|remaster(?:ed)?|expanded|anniversary|version|bonus|explicit|"
	r"clean|mono|stereo|reissue|special|ep|single|\d{4}")
_EDITION_BRACKET = re.compile(
	rf"\s*[\(\[\{{][^\)\]\}}]*\b(?:{_EDITION_WORDS})\b[^\)\]\}}]*[\)\]\}}]", re.IGNORECASE)
# iTunes appends " - Single" / " - EP"; some titles carry " - 2011 Remaster"
_EDITION_DASH = re.compile(
	rf"\s+[-\u2013\u2014]\s+[^-\u2013\u2014]*\b(?:{_EDITION_WORDS})\b[^-\u2013\u2014]*$", re.IGNORECASE)
_NON_WORD = re.compile(r"[\W_]+")
_ARTIST_SPLIT = re.compile(r"\s*(?:,|;|/|&|\bfeat\.?|\bft\.?|\bfeaturing)\s*", re.IGNORECASE)


def strip_edition(text: str) -> str:
	"""Drop edition markers such as "(Deluxe Edition)" or " - Single"."""
	stripped = _EDITION_DASH.sub("", _EDITION_BRACKET.sub("", text)).strip()
	return stripped if _NON_WORD.sub("", stripped) else text.strip()


def normalise(text: str | None, editions: bool = False) -> str:
	"""Casefold and drop punctuation for name comparison.

	``editions`` keeps edition markers, for telling an exact title match from
	one that only matches once they're gone.
	"""
	if not text:
		return ""
	text = unicodedata.normalize("NFKC", text).casefold().strip()
	if not editions:
		text = strip_edition(text)
	text = text.replace("&", " and ")
	text = _NON_WORD.sub(" ", text).strip()
	return text.removeprefix("the ")


def _first_credit(artist: str) -> str:
	return normalise(_ARTIST_SPLIT.split(artist, maxsplit=1)[0])


def artists_match(artist: str, found_artist: str | None) -> bool:
	want = normalise(artist)
	if not want or not found_artist:
		return False
	if want == normalise(found_artist):
		return True
	# "A & B" against "A", or "A feat. B" against "A"
	first = _first_credit(artist)
	return bool(first) and first == _first_credit(found_artist)


def names_match(artist: str, album: str, found_artist: str | None, found_album: str | None) -> bool:
	"""True when a catalogue result is the same release as the track's."""
	if not found_album:
		return False
	want_album = normalise(album)
	if not want_album or want_album != normalise(found_album):
		return False
	return artists_match(artist, found_artist)


def pick(artist: str, album: str, candidates: list[tuple[str | None, str | None, str | None]]) -> str | None:
	"""URL of the best matching (artist, album, url), preferring an exact title."""
	exact = normalise(album, editions=True)
	loose = None
	for found_artist, found_album, url in candidates:
		if not isinstance(url, str) or not url.startswith("https://"):
			continue
		if not names_match(artist, album, found_artist, found_album):
			continue
		if normalise(found_album, editions=True) == exact:
			return url
		if loose is None:
			loose = url
	return loose


class LookupFailedError(Exception):
	"""The service couldn't be asked, as opposed to having no match."""


def _deezer(artist: str, album: str, agent: str) -> str | None:
	# Quotes would end the field values early
	query = 'artist:"{}" album:"{}"'.format(artist.replace('"', " "), strip_edition(album).replace('"', " "))
	try:
		response = requests.get(
			DEEZER_URL, params={"q": query, "limit": RESULT_LIMIT},
			headers={"User-Agent": agent}, timeout=TIMEOUT_S)
		response.raise_for_status()
		data = response.json()
	except Exception as e:
		raise LookupFailedError(str(e)) from e
	if not isinstance(data, dict):
		raise LookupFailedError("unexpected response")
	# Quota errors come back as 200 with an error object
	if "error" in data:
		raise LookupFailedError(str(data["error"])[:200])

	candidates = []
	for item in data.get("data") or []:
		if isinstance(item, dict):
			found_artist = (item.get("artist") or {}).get("name")
			candidates.append((found_artist, item.get("title"), item.get("cover_big") or item.get("cover_xl")))
	return pick(artist, album, candidates)


def _itunes(artist: str, album: str, agent: str) -> str | None:
	try:
		response = requests.get(
			ITUNES_URL,
			params={"term": f"{artist} {strip_edition(album)}", "media": "music", "entity": "album", "limit": RESULT_LIMIT},
			headers={"User-Agent": agent}, timeout=TIMEOUT_S)
		response.raise_for_status()
		data = response.json()
	except Exception as e:
		raise LookupFailedError(str(e)) from e
	if not isinstance(data, dict):
		raise LookupFailedError("unexpected response")

	candidates = []
	for item in data.get("results") or []:
		if isinstance(item, dict):
			url = item.get("artworkUrl100")
			if isinstance(url, str):
				# The size is in the path; 100px is too small for the presence
				url = url.replace("/100x100bb.", "/600x600bb.")
			candidates.append((item.get("artistName"), item.get("collectionName"), url))
	return pick(artist, album, candidates)


# Key, display name, lookup; tried in this order
SERVICES = (("deezer", "Deezer", _deezer), ("itunes", "iTunes", _itunes))


class ArtCatalogue:
	"""Album → public art URL per service, remembered for the session."""

	def __init__(self, agent: str) -> None:
		self.agent = agent
		self.lock = threading.Lock()
		# (service, artist, album) normalised -> URL, or None for a miss.
		# Per service, so switching one off never serves its old results
		self.results: dict[tuple[str, str, str], str | None] = {}
		# Service key -> time it last failed
		self.failed_at: dict[str, float] = {}

	def find(self, artist: str | None, album: str | None, services: Collection[str]) -> str | None:
		"""First match from the enabled ``services``, by key, in SERVICES order."""
		if not artist or not album or not services:
			return None
		name_key = (normalise(artist), normalise(album))
		if not name_key[0] or not name_key[1]:
			return None

		for service, name, lookup in SERVICES:
			if service not in services:
				continue
			key = (service, *name_key)
			with self.lock:
				if key in self.results:
					url = self.results[key]
					if url:
						return url
					continue
				last_fail = self.failed_at.get(service)
			if last_fail is not None and time.time() - last_fail < BACKOFF_S:
				continue
			try:
				url = lookup(artist, album, self.agent)
			except LookupFailedError as e:
				# Not remembered as a miss, so it's asked again after the backoff
				logging.warning(f"{name} art lookup failed, pausing it for {BACKOFF_S // 60} minutes: {e}")
				with self.lock:
					self.failed_at[service] = time.time()
				continue
			with self.lock:
				if len(self.results) >= CACHE_MAX_ENTRIES:
					self.results.clear()
				self.results[key] = url
			if url:
				logging.info(f"Found {name} art for {album!r}")
				return url
		return None
