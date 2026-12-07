"""Tauon Music Box - Tidal streaming module"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import webbrowser
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import requests

from tauon.t_modules.t_db_state import allocate_track_id
from tauon.t_modules.t_extra import StarRecord
from tauon.t_modules.t_remote_playlists import RemotePlaylist
from tauon.t_modules.t_scrobble_queue import Outcome, http_outcome
from tauon.t_modules.t_server_sync import LOVE, TIDAL, PlaylistGoneError, RemotePlaylistState

allow_tidal = False
try:
	from tidalapi.album import Album
	from tidalapi.artist import Artist
	from tidalapi.exceptions import ObjectNotFound, TidalAPIError, TooManyRequests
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
		# Quality is set on the shared session while a stream is resolved
		self.stream_lock = threading.Lock()
		self.resolved: dict[str, tuple[float, int, str]] = {}
		# Written once loves made here before syncing existed have been sent to TIDAL
		self.loves_marker = Path(tauon.cache_directory) / "tidal-loves-synced"

	def logout(self) -> None:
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

	def build_cache(self) -> None:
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

	def track(self, id: str) -> list | None:
		self.try_load()
		if not self.session:
			return []
		self.build_cache()

		t = self.session.track(id)
		nt = self.new_track(t)
		self.tauon.pctl.multi_playlist[self.tauon.pctl.active_playlist_viewing].playlist_ids.append(nt.index)
		self.tauon.gui.request_tracklist_redraw()
		return None

	def fav_albums(self, return_list: bool = False) -> list[int] | None:
		self.try_load()
		if not self.session:
			return None
		self.build_cache()

		try:
			f = Favorites(self.session, self.session.user.id)
			playlist = []
			for album in f.albums_paginated():
				for track in album.tracks():
					nt = self.new_track(track)
					playlist.append(nt.index)
		except Exception:
			logging.exception("Error getting tidal user favorites")
			return None

		if return_list:
			return playlist

		self._add_playlist("TIDAL Albums", playlist, "tfa")
		self.tauon.show_message(_("Playlist load complete"), mode="done")
		return None

	def fav_tracks(self, return_list: bool = False) -> list[int] | None:
		self.try_load()
		if not self.session:
			return None
		self.build_cache()

		try:
			f = Favorites(self.session, self.session.user.id)
			playlist = [self.new_track(track).index for track in f.tracks_paginated()]
		except Exception:
			logging.exception("Error getting tidal user favorites")
			return None

		self._set_loves(playlist)

		if return_list:
			return playlist

		self._add_playlist("TIDAL Tracks", playlist, "tft")
		self.tauon.show_message(_("Playlist load complete"), mode="done")
		return None

	def _set_loves(self, favourites: list[int]) -> None:
		"""Make loves match a full listing of the TIDAL favourites."""
		tauon = self.tauon
		pending = tauon.server_sync.pending(TIDAL, LOVE)
		favourite = set(favourites)
		# Loves made before they were synced aren't on TIDAL yet: send them rather than drop them
		first = not self.loves_marker.exists()
		to_send = []
		for track_id, tr in list(tauon.pctl.master_library.items()):
			if tr.file_ext != "TIDAL" or tr.url_key in pending:
				continue
			star = tauon.star_store.full_get(track_id)
			if track_id in favourite:
				if star is None:
					star = StarRecord()
				if not star.loved:
					tauon.star_store.insert(track_id, replace(star, loved=True, loved_timestamp=time.time()))
			elif star is not None and star.loved:
				if first:
					to_send.append((tr, LOVE, 1))
				else:
					# Only the love goes, hated and the rest stay
					tauon.star_store.insert(track_id, replace(star, loved=False, loved_timestamp=0))
		if to_send:
			tauon.server_sync.queue_edits(to_send)
		if first:
			try:
				self.loves_marker.touch()
			except OSError:
				logging.exception("Could not save the TIDAL loves marker")
		tauon.gui.request_tracklist_redraw()

	def playlist(self, id: str, return_list: bool = False) -> list[int] | None:
		self.try_load()
		if not self.session:
			return None
		self.build_cache()

		try:
			p = self.session.playlist(id)
			playlist = [self.new_track(track).index for track in p.tracks_paginated()]
		except Exception:
			logging.exception("Error getting tidal playlist")
			return None

		if return_list:
			return playlist

		self._add_playlist(p.name, playlist, f'tpl"{id}"')
		return None

	def mix(self, id: str, return_list: bool = False) -> list[int] | None:
		self.try_load()
		if not self.session:
			return None
		self.build_cache()

		try:
			p = self.session.mix(id)
			playlist = []
			for item in p.items():
				if isinstance(item, Track):
					nt = self.new_track(item)
					playlist.append(nt.index)
		except Exception:
			logging.exception("Error getting tidal mix")
			return None

		if return_list:
			return playlist

		self._add_playlist(p.title, playlist, f'tmix"{id}"')
		return None

	def artist_albums(self, a: Artist) -> list[Album]:
		"""An artist's albums, then their EPs and singles."""
		albums = list(a.get_albums())
		try:
			albums += a.get_ep_singles()
		except Exception:
			logging.exception("Error getting TIDAL EPs and singles")
		return list({album.id: album for album in albums}.values())

	def artist(self, id: str, return_list: bool = False) -> list[int] | None:
		self.try_load()
		if not self.session:
			return None
		self.build_cache()

		try:
			a = self.session.artist(id)
			playlist = []
			for album in self.artist_albums(a):
				for track in album.tracks():
					nt = self.new_track(track)
					playlist.append(nt.index)
		except Exception:
			logging.exception("Error getting tidal artist")
			return None

		if return_list:
			return playlist

		self._add_playlist(a.name, playlist, f'tar"{id}"')
		return None

	def album_tracks(self, id: str) -> list[int] | None:
		self.try_load()
		if not self.session:
			return None
		self.build_cache()
		try:
			album = self.session.album(id)
			return [self.new_track(track).index for track in album.tracks()]
		except Exception:
			logging.exception("Error getting TIDAL album")
			return None

	def append_album(self, id: str) -> None:
		track_ids = self.album_tracks(id)
		if not track_ids:
			return
		self.tauon.pctl.multi_playlist[self.tauon.pctl.active_playlist_viewing].playlist_ids.extend(track_ids)
		self.tauon.gui.request_tracklist_redraw()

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
			self.try_load()
			if not self.session:
				return None
			self.build_cache()
			try:
				return [self.new_track(self.session.track(tidal_id)).index]
			except Exception:
				logging.exception("Error getting TIDAL track")
				return None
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

	def _playlist_items(self, p: Playlist) -> list[object]:
		items: list[object] = []
		while True:
			page = p.items(limit=PAGE, offset=len(items))
			items += page
			if len(page) < PAGE:
				return items

	def fetch_remote_playlist(self, remote_id: str) -> RemotePlaylistState | None:
		"""A playlist and its tracks, adding any that aren't in the library yet. None if it couldn't be fetched."""
		if not self._ready():
			return None
		try:
			p = self.session.playlist(remote_id)
			items = self._playlist_items(p)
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
