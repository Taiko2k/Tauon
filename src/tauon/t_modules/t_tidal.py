"""Tauon Music Box - Tidal streaming module"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import requests

from tauon.t_modules.t_db_state import allocate_track_id
from tauon.t_modules.t_extra import describe_error
from tauon.t_modules.t_remote_playlists import RemotePlaylist
from tauon.t_modules.t_scrobble_queue import Outcome, http_outcome
from tauon.t_modules.t_server_sync import LOVE, TIDAL, PlaylistGoneError, RemotePlaylistState, ScanCancelledError, apply_loves

allow_tidal = False
try:
	from tidalapi.album import Album
	from tidalapi.artist import Artist
	from tidalapi.exceptions import AuthenticationError, ObjectNotFound, TidalAPIError, TooManyRequests
	from tidalapi.media import Quality, Track
	from tidalapi.playlist import Playlist, UserPlaylist
	from tidalapi.session import Session
	from tidalapi.user import Favorites

	allow_tidal = True
except ModuleNotFoundError:
	logging.warning("Unable to import tidalapi, Tidal support will be disabled.")
except Exception:
	logging.exception("Tidalapi not found")

if TYPE_CHECKING:
	from collections.abc import Callable

	from tauon.t_modules.t_main import Tauon, TrackClass
	from tauon.t_modules.t_server_sync import ServerEdit

# Global search result kinds, after the local ones
SEARCH_ARTIST = 20
SEARCH_ALBUM = 21
SEARCH_TRACK = 22
SEARCH_PLAYLIST = 23
SEARCH_KINDS = (SEARCH_ARTIST, SEARCH_ALBUM, SEARCH_TRACK, SEARCH_PLAYLIST)

# A resolved stream is reused this long, so the player, the cache and a seek don't each ask again
STREAM_REUSE_S = 60
# Most items a playlist request returns
PAGE = 100
# Items per request when listing favourites
FAVOURITES_PAGE = 50
# Share of the favourites a listing can lack and still be trusted
FAVOURITES_LEFT_OUT = 0.1
# Times a rate limited or failing request is tried again, and the longest wait before one
RETRIES = 4
RETRY_WAIT_MAX_S = 60

LINK_RE = re.compile(r"tidal\.com/(?:browse/)?(album|playlist|mix|track|artist)/([\w-]+)(?:/track/(\d+))?")


def parse_links(text: str) -> list[tuple[str, str]]:
	"""The (kind, id) of each TIDAL link in text. A track linked within its album counts as the track."""
	links = []
	for kind, tidal_id, track_id in LINK_RE.findall(text):
		if track_id:
			links.append(("track", track_id))
		elif kind not in ("album", "track", "artist") or tidal_id.isdecimal():
			links.append((kind, tidal_id))
	return links


def is_manifest(url: object) -> bool:
	"""Whether a resolved stream is a local DASH manifest, which FFmpeg plays."""
	return isinstance(url, str) and url.endswith(".mpd") and not url.startswith(("http://", "https://"))


def plan_playlist_write(current: list[str | None], target: list[str]) -> tuple[list[int], list[tuple[int, list[str]]]] | None:
	"""The removals and insertions that turn a playlist into target without moving anything.

	current is the playlist's items in order, None for one Tauon can't hold, such as a video,
	which stays where it is. Returns the indices to remove, then (position, ids) to insert
	in turn, positions counting the inserts before them. None if the kept tracks are in
	another order than target has them, which needs a rewrite.
	"""
	wanted = set(target)
	seen: set[str] = set()
	removals = []
	kept: list[str | None] = []
	for i, item in enumerate(current):
		if item is not None and (item not in wanted or item in seen):
			removals.append(i)
			continue
		if item is not None:
			seen.add(item)
		kept.append(item)
	if [x for x in target if x in seen] != [x for x in kept if x is not None]:
		return None
	inserts: list[tuple[int, list[str]]] = []
	previous: str | None = None
	group: list[str] = []
	for item in [*target, None]:
		if item is not None and item not in seen:
			group.append(item)
			continue
		if group:
			position = kept.index(previous) + 1 if previous is not None else 0
			inserts.append((position, group))
			kept[position:position] = group
			group = []
		previous = item
	return removals, inserts


class Tidal:
	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.session: Session | None = None
		self.save_path = str(tauon.cache_directory / "tidal.json")
		self.manifest_dir = Path(tauon.cache_directory) / "tidal-manifests"
		self.login_stage: int = 0
		self.import_cache: dict[str, TrackClass] = {}
		# One import at a time, as they share the activity row and its count
		self.scan_lock = threading.Lock()
		# For the activity row: scan_total is 0 while unknown, and counts albums if scan_albums
		self.scanning = False
		self.cancel_scan = False
		self.can_cancel_scan = True
		self.scan_total = 0
		self.scan_albums = False
		# Quality is set on the shared session while a stream is resolved
		self.stream_lock = threading.Lock()
		self.resolved: dict[str, tuple[float, int, str]] = {}
		# Written once loves made here before syncing existed have been sent to TIDAL
		self.loves_marker = Path(tauon.cache_directory) / "tidal-loves-synced"

	def logout(self) -> None:
		state = self._loves_state()
		user = self._user_id()
		if state is not None and user and state.get("user") != user:
			# Any unsent changes were made under the other account
			self._save_loves_state(user, set(state.get("unsent", [])) if not state.get("user") else set())
		self.session = None
		self.login_stage = 0
		if os.path.isfile(self.save_path):
			os.remove(self.save_path)

	def login1(self) -> None:
		if not allow_tidal:
			self.tauon.show_message(_("Tidalapi package not loaded"))
			return
		logging.info("LOGIN 1")
		session = Session()
		login_url = session.pkce_login_url()
		webbrowser.open(login_url, new=2, autoraise=True)
		self.session = session
		self.login_stage = 2

	def login2(self, url: str) -> None:
		logging.info("LOGIN 2")
		if not allow_tidal:
			return
		if self.session is None:
			self.tauon.show_message(_("Start the TIDAL login again"), mode="warning")
			return
		url = url.strip()
		query = parse_qs(urlsplit(url).query)
		if not url.startswith("https://") or not query.get("code"):
			# Denied logins come back with an error instead of a code
			error = (query.get("error_description") or query.get("error") or [""])[0]
			logging.warning("TIDAL redirect URL has no code: %s", error or "not a redirect URL")
			if error:
				self.tauon.show_message(_("TIDAL login failed"), error, mode="warning")
			else:
				self.tauon.show_message(
					_("That isn't the redirect URL"),
					_("Copy the full address of the page TIDAL sends you to after login."),
					mode="warning",
				)
			return
		try:
			auth_token = self.session.pkce_get_auth_token(url)
			self.session.process_auth_token(auth_token, is_pkce_token=True)
		except Exception:
			logging.exception("TIDAL login failed")
			self.tauon.show_message(_("TIDAL login failed"), _("Try logging in again."), mode="warning")
			return
		logging.info("login2 done")
		self.save_session()
		self.login_stage = 0

	def try_load(self) -> None:
		if not allow_tidal:
			self.tauon.show_message(_("Tidalapi package not loaded"))
			return
		if not self.session and os.path.isfile(self.save_path):
			with open(self.save_path) as f:
				session_data = json.load(f)
			session = Session()

			expiry_time = None
			if session_data["expiry_time"]:
				expiry_time = datetime.fromisoformat(session_data["expiry_time"])
				# Ensure the datetime is timezone-aware
				if expiry_time.tzinfo is None:
					expiry_time = expiry_time.replace(tzinfo=timezone.utc)

			success = session.load_oauth_session(
				session_data["token_type"],
				session_data["access_token"],
				session_data["refresh_token"],
				expiry_time,
				session_data["is_pkce"],
			)
			if success:
				self.session = session
				self.save_session()
				logging.info("loaded TIDAL login")
			else:
				logging.error("Failed to load TIDAL login")
				self.tauon.show_message(_("Failed to load TIDAL login, please try log in again"))
				os.remove(self.save_path)

	def available(self) -> bool:
		"""Whether there's a saved login to use."""
		return allow_tidal and os.path.isfile(self.save_path)

	def sync_configured(self) -> bool:
		return self.available()

	def ping(self) -> bool:
		"""Check the saved login still works, for the Add music box."""
		try:
			self.try_load()
			return bool(self.session and self.session.check_login())
		except Exception:
			logging.exception("Error checking TIDAL login")
			return False

	def _ready(self) -> bool:
		"""Load the saved login for a background request, without messages."""
		if not self.available():
			return False
		try:
			self.try_load()
		except Exception:
			logging.exception("Error loading TIDAL login")
			return False
		return self.session is not None

	def list_playlists(self) -> list[RemotePlaylist] | None:
		"""The user's own and followed playlists, or None if they couldn't be fetched."""
		try:
			self.try_load()
			if not self.session:
				return None
			user = self.session.user
			playlists = list(user.playlists()) + list(Favorites(self.session, user.id).playlists())
		except Exception:
			logging.exception("Error listing TIDAL playlists")
			return None
		seen: set[str] = set()
		result = []
		for p in playlists:
			if p.id in seen:
				continue
			seen.add(p.id)
			result.append(RemotePlaylist(id=str(p.id), name=p.name or str(p.id), count=p.num_tracks or 0))
		return result

	def save_session(self) -> None:
		if self.session:
			session = self.session
			session_data = {
				"token_type": session.token_type,
				"access_token": session.access_token,
				"refresh_token": session.refresh_token,
				"expiry_time": session.expiry_time.isoformat() if session.expiry_time else None,
				"is_pkce": session.is_pkce,
			}
			with open(self.save_path, "w", encoding="utf-8") as f:
				json.dump(session_data, f)

	# Playback

	def qualities(self) -> list[Quality]:
		"""The qualities to try, best first."""
		wanted = self.tauon.prefs.tidal_quality
		qualities = []
		if wanted >= 2:
			qualities.append(Quality.hi_res_lossless)
		if wanted >= 1:
			qualities.append(Quality.high_lossless)
		qualities.append(Quality.low_320k)
		return qualities

	def resolve_stream(self, tr: TrackClass) -> str | None:
		"""A URL to play, or a local DASH manifest for FFmpeg (see is_manifest)."""
		quality = self.tauon.prefs.tidal_quality
		reuse = self.resolved.get(tr.url_key)
		if reuse and reuse[1] == quality and time.monotonic() - reuse[0] < STREAM_REUSE_S and \
				(not is_manifest(reuse[2]) or os.path.isfile(reuse[2])):
			return reuse[2]

		self.try_load()
		if not self.session:
			logging.info("Tidal: not logged in")
			return None

		with self.stream_lock:
			for q in self.qualities():
				logging.info(f"Trying TIDAL quality {q.value}")
				self.session.audio_quality = q
				try:
					result = self.resolve_stream2(tr)
				except Exception:
					logging.exception("Failed to resolve stream")
					continue
				if result:
					self.resolved[tr.url_key] = (time.monotonic(), quality, result)
					return result
		return None

	def resolve_stream2(self, tr: TrackClass) -> str | None:
		track = self.session.track(tr.url_key)
		logging.info(f"{track.id}: '{track.name}' by '{track.artist.name}'")
		stream = track.get_stream()
		manifest = stream.get_stream_manifest()
		bits, rate = stream.get_audio_resolution()
		logging.info(f"track:{track.id}, (quality:{stream.audio_quality}, codec:{manifest.get_codecs()}, {bits}bit/{rate}Hz)")
		if manifest.is_encrypted:
			# Nothing here can decrypt it; the next quality down may not be
			logging.warning("TIDAL stream is encrypted")
			return None
		tr.container = manifest.get_codecs().upper()
		tr.samplerate = rate
		tr.bit_depth = bits
		# The stream carries the album gain, which the track listing doesn't
		if stream.album_replay_gain != 1.0 or stream.album_peak_amplitude != 1.0:
			tr.replaygain_album_gain = stream.album_replay_gain
			tr.replaygain_album_peak = stream.album_peak_amplitude
		if stream.track_replay_gain != 1.0 or stream.track_peak_amplitude != 1.0:
			tr.replaygain_track_gain = stream.track_replay_gain
			tr.replaygain_track_peak = stream.track_peak_amplitude

		if stream.is_mpd:
			# Segmented, as hi-res is. FFmpeg plays the manifest, fetching only the segments it needs, so seeks are quick.
			self.manifest_dir.mkdir(parents=True, exist_ok=True)
			path = self.manifest_dir / f"{track.id}.mpd"
			path.write_text(stream.get_manifest_data(), encoding="utf-8")
			return str(path)
		if stream.is_bts:
			urls = manifest.get_urls()
			return urls[0] if urls else None
		return None

	# Library

	def _warn(self, text: str, detail: str = "") -> None:
		# A refresh nobody asked for mustn't interrupt
		if self.tauon.regen_background:
			logging.warning(f"{text} {detail}")
		else:
			self.tauon.show_message(text, detail, mode="warning")

	def _progress(self, done: int) -> None:
		self.tauon.gui.to_got = done
		self.tauon.gui.request_frame()
		self.tauon.wake()

	def _scan_start(self, can_cancel: bool = True) -> None:
		self.cancel_scan = False
		self.can_cancel_scan = can_cancel
		self.scan_total = 0
		self.scan_albums = False
		self.scanning = True
		self._progress(0)

	def _scan_done(self) -> None:
		self.scanning = False
		self.cancel_scan = False
		self.scan_total = 0
		self.scan_albums = False
		self.tauon.gui.request_frame()
		self.tauon.wake()

	def _import(self, fetch: Callable[[], list[int]]) -> list[int] | None:
		"""Run an import with an activity row. None if it failed, which is reported here, or was cancelled."""
		with self.scan_lock:
			self._scan_start()
			try:
				self.try_load()
				if not allow_tidal:
					return None
				if not self.session:
					self._warn(_("Not logged in to TIDAL"), _("Log in from Settings › Connect."))
					return None
				self.build_cache()
				return fetch()
			except ScanCancelledError:
				logging.info("TIDAL import cancelled")
				return None
			except Exception as e:
				logging.exception("Error importing from TIDAL")
				self._warn(_("Couldn't load from TIDAL"), describe_error(e))
				return None
			finally:
				self._scan_done()

	def _check_cancel(self) -> None:
		if self.cancel_scan:
			raise ScanCancelledError

	def _retry[T](self, request: Callable[[], T]) -> T:
		"""Make a request, waiting and trying again if TIDAL is rate limiting or has a server error."""
		for attempt in range(RETRIES + 1):
			self._check_cancel()
			wait = 2 ** attempt
			try:
				return request()
			except TooManyRequests as e:
				if attempt == RETRIES:
					raise
				if e.retry_after > 0:
					wait = e.retry_after
			except requests.HTTPError as e:
				if attempt == RETRIES or e.response is None or e.response.status_code < 500:
					raise
			wait = min(wait, RETRY_WAIT_MAX_S)
			logging.info(f"TIDAL request refused, trying again in {wait}s")
			until = time.monotonic() + wait
			while time.monotonic() < until:
				self._check_cancel()
				time.sleep(0.1)
		raise AssertionError("unreachable")

	def _list_favourites(self, fetch: Callable[..., list], total: int, count: bool) -> tuple[dict[object, object], bool]:
		"""Favourites by id, and whether the listing got to its end.

		tidalapi's own *_paginated methods leave out pages that fail, which would look like
		favourites that were removed.
		"""
		items: dict[object, object] = {}
		offset = 0
		while True:
			page = self._retry(lambda offset=offset: fetch(limit=FAVOURITES_PAGE, offset=offset))
			known = len(items)
			items.update((item.id, item) for item in page)
			if count:
				self._progress(len(items))
			if not page:
				return items, offset + FAVOURITES_PAGE >= total
			# By what came, as pages can be short. Any overlap is dropped.
			offset += len(page)
			if len(items) == known or (offset >= total and len(page) < FAVOURITES_PAGE):
				return items, offset >= total

	def _favourites(self, f: Favorites, kind: str) -> tuple[list, int | None]:
		"""A listing of the favourite albums or tracks, and how many it left out, or None if that isn't certain."""
		fetch = getattr(f, kind)
		get_count = getattr(f, f"get_{kind}_count")
		tracks = kind == "tracks"
		total = self._retry(get_count)
		if tracks:
			self.scan_total = total
		items, ended = self._list_favourites(fetch, total, tracks)
		left_out = total - len(items)
		# Only loves depend on being certain. One added or removed meanwhile moves the rest between pages.
		certain = tracks and ended and left_out >= 0 and total == self._retry(get_count)
		if certain and not total:
			# tidalapi also gives 0 when there was no count
			reply = self._retry(lambda: f.requests.map_request(f"{f.base_url}/{kind}", params={"limit": 1, "offset": 0}))
			certain = reply.get("totalNumberOfItems") == 0
		elif certain and left_out:
			# TIDAL's count has tracks that are no longer available, which a listing may lack. Then
			# it lacks the same few each time.
			certain = left_out <= max(1, total * FAVOURITES_LEFT_OUT) and \
				self._list_favourites(fetch, total, False) == (items, True)
		if left_out:
			logging.warning(f"Got {len(items)} of {total} TIDAL favourites")
		return list(items.values()), left_out if certain else None

	def _unavailable_loves(self, listed: list[Track]) -> set[str]:
		"""Loved tracks that a listing lacks because TIDAL no longer has them, rather than as they were unloved."""
		tauon = self.tauon
		ids = {str(t.id) for t in listed}
		unavailable: set[str] = set()
		for track_id, tr in list(tauon.pctl.master_library.items()):
			if tr.file_ext != "TIDAL" or tr.url_key in ids or tr.url_key in unavailable:
				continue
			star = tauon.star_store.full_get(track_id)
			if star is None or not star.loved:
				continue
			try:
				available = self._retry(lambda tr=tr: self.session.track(tr.url_key)).available
			except ObjectNotFound:
				available = False
			if not available:
				unavailable.add(tr.url_key)
		return unavailable

	def _tracks_of(self, albums: list[Album]) -> list[int]:
		"""The tracks of albums, leaving out any album that can't be read, such as one TIDAL no longer has."""
		self.scan_albums = True
		self.scan_total = len(albums)
		self._progress(0)
		track_ids: list[int] = []
		failed = 0
		for done, album in enumerate(albums, 1):
			try:
				track_ids += [self.new_track(track).index for track in self._retry(album.tracks)]
			except (ScanCancelledError, TooManyRequests, AuthenticationError, requests.ConnectionError, requests.Timeout):
				# The rest would fail too
				raise
			except Exception as e:
				if isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code == 401:
					raise
				logging.exception(f"Could not read TIDAL album {album.id}")
				failed += 1
				if failed == len(albums):
					raise
			self._progress(done)
		if failed:
			self._warn(
				_("Some albums couldn't be loaded from TIDAL"),
				_("{N} of {total} were left out. They may no longer be available.").format(N=failed, total=len(albums)))
		return track_ids

	def build_cache(self) -> None:
		# Afresh, or tracks since removed from the library would be handed out again
		self.import_cache = {}
		for nt in self.tauon.pctl.master_library.values():
			if nt.url_key and nt.file_ext == "TIDAL":
				self.import_cache[nt.url_key] = nt

	def new_track(self, track: Track) -> TrackClass:
		new = False
		track_id = str(track.id)
		nt = self.import_cache.get(track_id)

		if not nt:
			new = True
			nt = self.tauon.TrackClass()
			nt.index = allocate_track_id(self.tauon.pctl)
			self.import_cache[track_id] = nt

		nt.is_network = True
		nt.file_ext = "TIDAL"
		nt.url_key = track_id

		album = track.album
		nt.track_number = str(track.track_num)
		nt.title = track.name
		nt.artist = track.artist.name
		artists = [a.name for a in (track.artists or []) if a.name]
		nt.artists = artists if len(artists) > 1 else None
		nt.album = album.name
		nt.length = track.duration
		nt.album_artist = album.artist.name if album.artist else nt.artist
		nt.tidal_album = album.id
		nt.disc_number = str(track.volume_num) if getattr(track, "volume_num", None) else ""

		# A sparse album, as in a playlist, may not have these
		release = getattr(album, "release_date", None)
		if release:
			nt.date = release.strftime("%Y-%m-%d")
		num_tracks = getattr(album, "num_tracks", None)
		if num_tracks and num_tracks > 0:
			nt.track_total = str(num_tracks)
		num_volumes = getattr(album, "num_volumes", None)
		if num_volumes and num_volumes > 0:
			nt.disc_total = str(num_volumes)

		gain = getattr(track, "replay_gain", None)
		if gain is not None:
			nt.replaygain_track_gain = gain
			nt.replaygain_track_peak = getattr(track, "peak", None)

		parent = (nt.album_artist + " - " + nt.album).strip("- ")
		nt.parent_folder_path = parent
		nt.parent_folder_name = parent

		nt.art_url_key = ""
		if album.cover:
			nt.art_url_key = album.image(dimensions=1280)

		if new:
			self.tauon.pctl.master_library[nt.index] = nt

		return nt

	def _add_playlist(self, title: str, playlist: list[int], code: str | None = None) -> int:
		"""Add a playlist and its generator code, returning its index."""
		pctl = self.tauon.pctl
		pctl.multi_playlist.append(self.tauon.pl_gen(title=title, playlist_ids=playlist))
		pl = len(pctl.multi_playlist) - 1
		if code:
			pctl.gen_codes[self.tauon.pl_to_id(pl)] = code
		return pl

	def track(self, id: str) -> list[int] | None:
		return self._import(lambda: [self.new_track(self.session.track(id)).index])

	def fav_albums(self) -> list[int] | None:
		"""The tracks of the user's favourite albums, or None if they couldn't be fetched."""
		def fetch() -> list[int]:
			f = Favorites(self.session, self.session.user.id)
			return self._tracks_of(self._favourites(f, "albums")[0])

		return self._import(fetch)

	def fav_tracks(self) -> list[int] | None:
		"""The user's favourite tracks, or None if they couldn't all be fetched. Sets loves to match."""
		def fetch() -> list[int]:
			f = Favorites(self.session, self.session.user.id)
			began = time.monotonic()
			tracks, left_out = self._favourites(f, "tracks")
			unavailable = self._unavailable_loves(tracks) if left_out else set()
			playlist = [self.new_track(t).index for t in tracks]
			self._set_loves(playlist, left_out is not None, began, unavailable)
			return playlist

		return self._import(fetch)

	def _loves_state(self) -> dict | None:
		"""What the loves marker holds: the TIDAL user, and ids with an unsent change. None before the first sync."""
		try:
			state = json.loads(self.loves_marker.read_text(encoding="utf-8") or "{}")
		except FileNotFoundError:
			return None
		except (OSError, ValueError):
			logging.exception("Could not read the TIDAL loves marker")
			return {}
		return state if isinstance(state, dict) else {}

	def _save_loves_state(self, user: str, unsent: set[str]) -> None:
		try:
			self.loves_marker.write_text(json.dumps({"user": user, "unsent": sorted(unsent)}), encoding="utf-8")
		except OSError:
			logging.exception("Could not save the TIDAL loves marker")

	def _user_id(self) -> str:
		return str(getattr(getattr(self.session, "user", None), "id", None) or "")

	def _set_loves(
		self, favourites: list[int], complete: bool = True, since: float | None = None,
		unavailable: set[str] | None = None,
	) -> None:
		"""Make loves match a listing of the TIDAL favourites. One that isn't complete only adds loves."""
		tauon = self.tauon
		library = tauon.pctl.master_library
		favourite = {library[i].url_key for i in favourites}
		tracks = {i: tr for i, tr in list(library.items()) if tr.file_ext == "TIDAL"}
		state = self._loves_state()
		# Loves made before they were synced aren't on TIDAL yet: send them rather than drop them
		first = state is None
		user = self._user_id()
		unsent = set(state.get("unsent", [])) if state else set()
		if unsent and state.get("user") in (None, "", user):
			# Changed while logged out of this account. Queued, they're left alone below.
			edits = {}
			for track_id, tr in tracks.items():
				if tr.url_key in unsent:
					star = tauon.star_store.full_get(track_id)
					edits[tr.url_key] = (tr, LOVE, int(star is not None and star.loved))
			if edits:
				tauon.server_sync.queue_edits(list(edits.values()))
		missing = apply_loves(
			tauon, TIDAL,
			{i: tr.url_key in favourite for i, tr in tracks.items() if tr.url_key not in (unavailable or ())},
			since, drop=complete and not first)
		if first and complete and missing:
			tauon.server_sync.queue_edits([(tr, LOVE, 1) for tr in missing])
		if not first or complete:
			self._save_loves_state(user, set())
		tauon.gui.request_tracklist_redraw()

	def loves_dropped(self, server_ids: set[str]) -> None:
		"""Remember loves changed while logged out, to send at the next listing rather than undo them."""
		state = self._loves_state()
		# Before the first sync there's no need, as that sends every love
		if state is not None and server_ids:
			self._save_loves_state(state.get("user") or "", server_ids | set(state.get("unsent", [])))

	def playlist(self, id: str, return_list: bool = False) -> list[int] | None:
		title = ""

		def fetch() -> list[int]:
			nonlocal title
			p = self.session.playlist(id)
			title = p.name
			self.scan_total = p.num_tracks or 0
			return [self.new_track(t).index for t in self._playlist_items(p, self._progress, whole=False) if isinstance(t, Track)]

		playlist = self._import(fetch)
		if playlist is None or return_list:
			return playlist
		self._add_playlist(title, playlist, f'tpl"{id}"')
		return None

	def mix(self, id: str, return_list: bool = False) -> list[int] | None:
		title = ""

		def fetch() -> list[int]:
			nonlocal title
			p = self.session.mix(id)
			title = p.title
			return [self.new_track(item).index for item in p.items() if isinstance(item, Track)]

		playlist = self._import(fetch)
		if playlist is None or return_list:
			return playlist
		self._add_playlist(title, playlist, f'tmix"{id}"')
		return None

	def artist_albums(self, a: Artist) -> list[Album]:
		"""An artist's albums, then their EPs and singles."""
		albums = list(self._retry(a.get_albums))
		try:
			albums += self._retry(a.get_ep_singles)
		except ScanCancelledError:
			raise
		except Exception:
			logging.exception("Error getting TIDAL EPs and singles")
		return list({album.id: album for album in albums}.values())

	def artist(self, id: str, return_list: bool = False) -> list[int] | None:
		title = ""

		def fetch() -> list[int]:
			nonlocal title
			a = self.session.artist(id)
			title = a.name
			return self._tracks_of(self.artist_albums(a))

		playlist = self._import(fetch)
		if playlist is None or return_list:
			return playlist
		self._add_playlist(title, playlist, f'tar"{id}"')
		return None

	def album_tracks(self, id: str) -> list[int] | None:
		return self._import(lambda: [self.new_track(t).index for t in self.session.album(id).tracks()])

	def open_links(self, links: list[tuple[str, str]], playlist_id: int) -> None:
		"""Add pasted links, off the main thread: albums and tracks to the playlist, the rest as playlists."""
		tauon = self.tauon
		pctl = tauon.pctl
		for kind, tidal_id in links:
			if kind in ("album", "track"):
				track_ids = self.album_tracks(tidal_id) if kind == "album" else self.track(tidal_id)
				pl = pctl.id_to_pl(playlist_id)
				if track_ids and pl is not None:
					pctl.multi_playlist[pl].playlist_ids.extend(track_ids)
			else:
				{"playlist": self.playlist, "mix": self.mix, "artist": self.artist}[kind](tidal_id)
		tauon.reload_albums(True)
		pctl.notify_database_changed()
		tauon.gui.request_tracklist_redraw()
		tauon.wake()

	# Global search

	def search(self, text: str) -> list[list] | None:
		"""Results for the search overlay, or None without a login.

		Each is [kind, text, TIDAL id, 0, 0, thumbnail], text being a name or a (title, artist) pair.
		"""
		if not self._ready():
			return None
		try:
			found = self.session.search(text, models=[Artist, Album, Track, Playlist], limit=10)
		except Exception:
			logging.exception("TIDAL search failed")
			return []

		results: list[list] = []
		seen: set[tuple[int, str]] = set()
		thumbs: list[object] = []

		def add(item: object) -> None:
			if isinstance(item, Artist):
				kind, label, size = SEARCH_ARTIST, item.name, 0
			elif isinstance(item, Album):
				kind, label, size = SEARCH_ALBUM, (item.name, item.artist.name if item.artist else ""), 50
			elif isinstance(item, Track):
				kind, label, size = SEARCH_TRACK, (item.name, item.artist.name if item.artist else ""), 25
			elif isinstance(item, Playlist):
				kind, label, size = SEARCH_PLAYLIST, item.name, 0
			else:
				return
			key = (kind, str(item.id))
			if key in seen:
				return
			seen.add(key)
			thumb = None
			cover = item.album if kind == SEARCH_TRACK else item
			if size and getattr(cover, "cover", None):
				from tauon.t_modules.t_draw import QuickThumbnail

				thumb = QuickThumbnail(self.tauon)
				thumb.url = cover.image(dimensions=160)
				thumb.size = round(size * self.tauon.gui.scale)
				thumbs.append(thumb)
			results.append([kind, label, str(item.id), 0, 0, thumb])

		if found.get("top_hit") is not None:
			add(found["top_hit"])
		for item in found.get("artists", [])[:2]:
			add(item)
		for item in found.get("tracks", [])[:5]:
			add(item)
		for item in found.get("albums", [])[:8]:
			add(item)
		for item in found.get("playlists", [])[:3]:
			add(item)

		quick = self.tauon.quickthumbnail
		quick.items.extend(thumbs)
		quick.queue[:0] = thumbs[:10]
		return results

	def search_tracks(self, item: list) -> list[int] | None:
		"""Library ids for a search result, adding the tracks."""
		kind, _text, tidal_id = item[0], item[1], item[2]
		if kind == SEARCH_TRACK:
			return self.track(tidal_id)
		if kind == SEARCH_ALBUM:
			return self.album_tracks(tidal_id)
		if kind == SEARCH_ARTIST:
			return self.artist(tidal_id, return_list=True)
		if kind == SEARCH_PLAYLIST:
			return self.playlist(tidal_id, return_list=True)
		return None

	def open_search_result(self, item: list, add_only: bool = False) -> None:
		"""Act on a search result, off the main thread.

		Artists and playlists open as playlists of their own, albums too, and a track goes
		in the playlist being viewed. add_only puts any of them in the playlist being viewed.
		"""
		tauon = self.tauon
		pctl = tauon.pctl
		kind, text, tidal_id = item[0], item[1], item[2]
		tauon.toast(_("Loading from TIDAL…"), duration=2.5)
		track_ids = self.search_tracks(item)
		if track_ids is None:
			# Cancelled, or already reported
			return
		if not track_ids:
			tauon.show_message(_("Couldn't load that from TIDAL"), mode="warning")
			return

		if add_only or kind == SEARCH_TRACK:
			pl = pctl.active_playlist_viewing
			pctl.multi_playlist[pl].playlist_ids.extend(track_ids)
			position = len(pctl.multi_playlist[pl].playlist_ids) - len(track_ids)
		else:
			if kind == SEARCH_ALBUM:
				title = " - ".join(x for x in reversed(text) if x)
				code = None
			elif kind == SEARCH_ARTIST:
				title, code = text, f'tar"{tidal_id}"'
			else:
				title, code = text, f'tpl"{tidal_id}"'
			pl = self._add_playlist(title, track_ids, code)
			tauon.switch_playlist(pl)
			position = 0

		tauon.reload_albums(True)
		pctl.notify_database_changed()
		tauon.gui.request_tracklist_redraw()
		if add_only:
			tauon.toast(_("Added {N} tracks from TIDAL").format(N=len(track_ids)), duration=2.5)
			return
		pctl.jump(track_ids[0], pl_position=position)
		pctl.show_current()

	# Sync with TIDAL, see t_server_sync

	def push_edit(self, edit: ServerEdit) -> Outcome:
		"""Send a love as a favourite."""
		if edit.kind != LOVE:
			return Outcome.DROP
		if not self._ready():
			return Outcome.RETRY
		return self._outcome(lambda: (
			Favorites(self.session, self.session.user.id).add_track(edit.server_id) if edit.value
			else Favorites(self.session, self.session.user.id).remove_track(edit.server_id)))

	@staticmethod
	def _outcome(send: Callable[[], bool]) -> Outcome:
		try:
			ok = send()
		except ObjectNotFound:
			return Outcome.DROP
		except TooManyRequests:
			return Outcome.RETRY
		except requests.HTTPError as e:
			return http_outcome(e.response.status_code) if e.response is not None else Outcome.RETRY
		except (requests.RequestException, TidalAPIError):
			logging.exception("Error sending to TIDAL")
			return Outcome.RETRY
		return Outcome.SENT if ok else Outcome.RETRY

	def _playlist_items(
		self, p: Playlist, progress: Callable[[int], None] | None = None, whole: bool = True,
	) -> list[object]:
		"""A playlist's items in order. Raises if some are missing, unless whole is False.

		A sync goes by these: one that's missing would look removed, and shift the rest from
		their positions on the server, which is how they're removed there.
		"""
		items: list[object] = []
		total = (p.num_tracks or 0) + max(getattr(p, "num_videos", 0) or 0, 0)
		offset = 0
		while True:
			if progress is not None:
				self._check_cancel()
			page = p.items(limit=PAGE, offset=offset)
			items += page
			offset += PAGE
			if progress is not None:
				progress(sum(isinstance(item, Track) for item in items))
			if not items and total:
				# Taken as empty, it would be emptied here too
				raise TidalAPIError("No items for a playlist that has some")
			# A page can come short with more after it
			if len(page) < PAGE and offset >= total:
				if whole and len(items) < total:
					raise TidalAPIError(f"Got {len(items)} of {total} playlist items")
				return items

	def fetch_remote_playlist(self, remote_id: str) -> RemotePlaylistState | None:
		"""A playlist and its tracks, adding any that aren't in the library yet. None if it couldn't be fetched."""
		with self.scan_lock:
			# Background syncs follow every edit, so they go without an activity row
			shown = not self.tauon.regen_background
			if shown:
				self._scan_start(can_cancel=False)
			try:
				return self._fetch_remote_playlist(remote_id, self._progress if shown else None)
			finally:
				if shown:
					self._scan_done()

	def _fetch_remote_playlist(
		self, remote_id: str, progress: Callable[[int], None] | None,
	) -> RemotePlaylistState | None:
		if not self._ready():
			return None
		try:
			p = self.session.playlist(remote_id)
			self.scan_total = p.num_tracks or 0
			items = self._playlist_items(p, progress)
		except ObjectNotFound:
			raise PlaylistGoneError from None
		except Exception:
			logging.exception("Error fetching TIDAL playlist")
			return None

		self.build_cache()
		server_ids: list[str] = []
		track_ids: list[int] = []
		kept: list[str] = []
		for item in items:
			if isinstance(item, Track):
				server_ids.append(str(item.id))
				track_ids.append(self.new_track(item).index)
			elif getattr(item, "id", None) is not None:
				# Such as a video, which Tauon can't hold but mustn't remove
				kept.append(str(item.id))
		stamp = p._etag or f"{p.last_updated}|{p.num_tracks}|{p.num_videos}"
		return RemotePlaylistState(
			server_ids, track_ids, stamp, p.name or "", readonly=not isinstance(p, UserPlaylist), kept=kept)

	def write_remote_playlist(
		self, remote_id: str, current: RemotePlaylistState, server_ids: list[str], name: str | None,
	) -> bool:
		"""Make a playlist hold server_ids, and take name if given. Videos stay where they are."""
		if not self._ready():
			return False
		try:
			p = self.session.playlist(remote_id)
			if not isinstance(p, UserPlaylist):
				return False
			items = [str(item.id) if isinstance(item, Track) else None for item in self._playlist_items(p)]
			plan = plan_playlist_write(items, server_ids)
			if plan is None:
				# Reordered: take the tracks out and put them back in order
				removals = [i for i, item in enumerate(items) if item is not None]
				inserts = [(-1, server_ids)] if server_ids else []
			else:
				removals, inserts = plan
			# From the end, so the indices of the rest still hold
			removals.sort(reverse=True)
			for start in range(0, len(removals), 50):
				if not p.remove_by_indices(removals[start:start + 50]):
					return False
			for position, ids in inserts:
				for start in range(0, len(ids), PAGE):
					chunk = ids[start:start + PAGE]
					p.add(chunk, position=position if position < 0 else position + start, limit=PAGE)
			if name and name != p.name and not p.edit(title=name):
				return False
		except Exception:
			logging.exception("Error updating TIDAL playlist")
			return False
		return True

	def create_remote_playlist(self, name: str, server_ids: list[str]) -> str | None:
		"""Create a playlist, returning its id."""
		if not self._ready():
			return None
		try:
			p = self.session.user.create_playlist(name, "")
			for start in range(0, len(server_ids), PAGE):
				p.add(server_ids[start:start + PAGE], limit=PAGE)
		except Exception:
			logging.exception("Error creating TIDAL playlist")
			return None
		logging.info("New TIDAL playlist created")
		return str(p.id)
