# Copyright © 2026, Tauon contributors

"""Built-in MCP (Model Context Protocol) server, so AI assistants can use the player.

Clients POST single JSON-RPC messages to http://127.0.0.1:7813/mcp (the stateless form of
the Streamable HTTP transport). Every request needs the bearer token from the settings.

Tools can add playlists and change any that isn't locked, private or tied to a server. Each
change can be undone in the player. Private tracks and playlists are never reported, as the
assistant may be a cloud service.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from typing import TYPE_CHECKING, Any, cast

from tauon.t_modules import t_generator as gen
from tauon.t_modules.t_db_state import DATABASE_LOCK
from tauon.t_modules.t_enums import PlayingState
from tauon.t_modules.t_extra import get_year_from_string, search_magic

if TYPE_CHECKING:
	from collections.abc import Callable

	from tauon.t_modules.t_extra import StarRecord, TauonPlaylist
	from tauon.t_modules.t_main import Tauon, TrackClass

MCP_PORT = 7813
MCP_PATH = "/mcp"
MCP_URL = f"http://127.0.0.1:{MCP_PORT}{MCP_PATH}"

PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
MAX_BODY = 1_000_000
MAX_RESULTS = 200
MAX_QUEUE_SHOWN = 20
MAX_TITLE = 100
# How long to wait for a smart playlist refresh that is already running
REGEN_WAIT_S = 10.0

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

INSTRUCTIONS = (
	"Controls the Tauon music player and searches its local library. Find tracks with search_library, then pass their "
	"ids to create_playlist or add_to_playlist. Prefer create_smart_playlist when the request can be written as rules. "
	"To play something already in the library use play_track, or add_to_queue to leave the current track playing, "
	"rather than making a playlist for it. "
	"Existing playlists may be the user's own work: only change one they asked you to change, and read it with "
	"get_playlist before replacing its tracks. Only delete a playlist the user asked you to delete. Changes can be undone in Tauon with Ctrl+Z until it is closed."
)


class ToolError(Exception):
	"""A failed tool call, with a message the assistant can act on."""


@dataclass(frozen=True)
class Tool:
	name: str
	description: str
	properties: dict[str, dict[str, Any]]
	required: tuple[str, ...]
	run: Callable[..., dict[str, Any]]
	read_only: bool = False

	def listing(self) -> dict[str, Any]:
		return {
			"name": self.name,
			"description": self.description,
			"inputSchema": {
				"type": "object",
				"properties": self.properties,
				"required": list(self.required),
				"additionalProperties": False,
			},
			"annotations": {"readOnlyHint": self.read_only, "openWorldHint": False},
		}


def new_token() -> str:
	return secrets.token_hex(16)


def json_config(token: str) -> str:
	"""Client settings in the common mcpServers form."""
	return json.dumps(
		{"mcpServers": {"tauon": {"type": "http", "url": MCP_URL, "headers": {"Authorization": f"Bearer {token}"}}}},
		indent=2)


def claude_code_command(token: str) -> str:
	return f'claude mcp add --transport http tauon {MCP_URL} --header "Authorization: Bearer {token}"'


def check_arguments(tool: Tool, args: dict[str, Any]) -> None:
	"""Check arguments against the parts of JSON Schema the tools use."""
	for name in tool.required:
		if name not in args:
			raise ToolError(f"Missing argument: {name}")
	for name, value in args.items():
		schema = tool.properties.get(name)
		if schema is None:
			raise ToolError(f"Unknown argument: {name}")
		check_value(name, value, schema)


def check_value(name: str, value: object, schema: dict[str, Any]) -> None:
	kind = schema["type"]
	# bool is an int in Python, but not in JSON
	number = isinstance(value, (int, float)) and not isinstance(value, bool)
	valid = {
		"string": isinstance(value, str),
		"boolean": isinstance(value, bool),
		"integer": number and isinstance(value, int),
		"number": number,
		"array": isinstance(value, list),
	}[kind]
	if not valid:
		raise ToolError(f"{name} must be of type {kind}")
	if "enum" in schema and value not in schema["enum"]:
		raise ToolError(f"{name} must be one of: {', '.join(schema['enum'])}")
	if number and "minimum" in schema and value < schema["minimum"]:
		raise ToolError(f"{name} must be at least {schema['minimum']}")
	if number and "maximum" in schema and value > schema["maximum"]:
		raise ToolError(f"{name} must be at most {schema['maximum']}")
	if isinstance(value, list):
		for item in value:
			check_value(f"Each item of {name}", item, schema["items"])


class PlayerTools:
	"""The tools offered to assistants, and what they do to the player."""

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.pctl = tauon.pctl
		self.gui = tauon.gui
		self.prefs = tauon.prefs
		# One call at a time, so two assistants can't interleave
		self.lock = threading.Lock()
		self.tools = {tool.name: tool for tool in self._build()}

	def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
		tool = self.tools[name]
		check_arguments(tool, args)
		with self.lock:
			result = tool.run(**args)
			if not tool.read_only:
				self.gui.request_tracklist_redraw()
				self.gui.request_frame()
				self.tauon.wake()
			return result

	def _build(self) -> list[Tool]:
		playlist_id = {"type": "integer", "description": "The playlist_id from list_playlists or when it was created"}
		track_ids = {
			"type": "array", "items": {"type": "integer"}, "description": "Track ids from search_library, in order"}
		play = {"type": "boolean", "description": "Start playing it, replacing what is playing now. Default false"}
		rules = {"type": "string", "description": "Rules in the language described by create_smart_playlist"}
		return [
			Tool(
				"get_state",
				"What the player is doing now: track, position, shuffle and repeat modes, and what is queued up.",
				{}, (), self.get_state, read_only=True),
			Tool(
				"control_playback", "Play, pause, stop, or move to the next or previous track.",
				{"action": {"type": "string", "enum": ["play", "pause", "stop", "next", "previous"]}},
				("action",), self.control_playback),
			Tool(
				"play_track",
				"Play a track, replacing what is playing now, then carry on through its playlist. Give a track_id, a "
				"playlist_id with a position, or both ids to choose which playlist it plays from. A playlist_id alone plays "
				"from the start.",
				{
					"track_id": {"type": "integer", "description": "From search_library or get_playlist"},
					"playlist_id": playlist_id,
					"position": {
						"type": "integer", "minimum": 1,
						"description": "Row in the playlist, counting from 1, as get_playlist gives it"},
				},
				(), self.play_track),
			Tool(
				"add_to_queue",
				"Queue tracks to play after the current one, without interrupting it. Doesn't start playback if stopped.",
				{
					"track_ids": track_ids,
					"next": {
						"type": "boolean",
						"description": "Put them ahead of what is already queued. Default false, which adds them after it"},
				},
				("track_ids",), self.add_to_queue),
			Tool(
				"set_playback_modes",
				"Set shuffle and repeat. Leave out a mode to keep it as it is.",
				{
					"shuffle": {"type": "string", "enum": ["off", "tracks", "albums"]},
					"repeat": {"type": "string", "enum": ["off", "track", "album"]},
				},
				(), self.set_playback_modes),
			Tool(
				"search_library",
				"Find tracks in the user's library. All filters given must match. Loved is a separate mark from the star "
				"rating. Plays are estimated from total listening time.",
				{
					"query": {
						"type": "string",
						"description": "Words that must all appear in the title, artist, album artist, album or genre"},
					"genre": {"type": "string", "description": "Text the genre contains"},
					"loved": {"type": "boolean"},
					"min_stars": {"type": "number", "minimum": 0, "maximum": 5},
					"min_plays": {"type": "integer", "minimum": 0},
					"max_plays": {"type": "integer", "minimum": 0, "description": "0 finds tracks never played"},
					"year_from": {"type": "integer"},
					"year_to": {"type": "integer"},
					"sort": {
						"type": "string", "enum": ["plays", "stars", "artist", "newest", "oldest"],
						"description": "Default plays, most first"},
					"limit": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS, "description": "Default 50"},
					"offset": {"type": "integer", "minimum": 0, "description": "Results to skip, for paging"},
				},
				(), self.search_library, read_only=True),
			Tool(
				"list_playlists",
				"List playlists with their ids. Smart playlists include their rules. Only editable ones can be changed.",
				{}, (), self.list_playlists, read_only=True),
			Tool(
				"get_playlist", "Read the tracks of a playlist, in order.",
				{
					"playlist_id": playlist_id,
					"limit": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS, "description": "Default 50"},
					"offset": {"type": "integer", "minimum": 0, "description": "Tracks to skip, for paging"},
				},
				("playlist_id",), self.get_playlist, read_only=True),
			Tool(
				"create_playlist", "Make a new playlist. Never replaces one: a number is added if the name is taken.",
				{"name": {"type": "string"}, "track_ids": track_ids, "play": play},
				("name", "track_ids"), self.create_playlist),
			Tool(
				"add_to_playlist",
				"Add tracks to the end of an editable normal playlist. Ones already in it are skipped.",
				{"playlist_id": playlist_id, "track_ids": track_ids},
				("playlist_id", "track_ids"), self.add_to_playlist),
			Tool(
				"update_playlist",
				"Replace all the tracks of an editable normal playlist, to reorder it, remove tracks or refresh it. Tracks "
				"left out are removed. The library is made up of what is in the playlists, so a track left out of its only "
				"playlist can no longer be found; the result counts these in lost_from_library.",
				{"playlist_id": playlist_id, "track_ids": track_ids},
				("playlist_id", "track_ids"), self.update_playlist),
			Tool(
				"create_smart_playlist",
				"Make a new playlist that fills itself from rules.\n" + self.rules_help(),
				{
					"name": {"type": "string"}, "rules": rules,
					"auto_update": {
						"type": "boolean",
						"description": "Refresh by itself as the library changes. Default true. Use false for a shuffled mix "
						"that should stay put until refreshed"},
					"play": play,
				},
				("name", "rules"), self.create_smart_playlist),
			Tool(
				"update_smart_playlist", "Replace the rules of an editable smart playlist, then refresh it.",
				{
					"playlist_id": playlist_id, "rules": rules,
					"auto_update": {"type": "boolean", "description": "Leave out to keep it as it is"},
				},
				("playlist_id", "rules"), self.update_smart_playlist),
			Tool(
				"refresh_smart_playlist",
				"Run an editable smart playlist's rules again, picking up library changes and reshuffling if it shuffles.",
				{"playlist_id": playlist_id}, ("playlist_id",), self.refresh_smart_playlist),
			Tool(
				"delete_playlist",
				"Delete an editable playlist, normal or smart, if the user asked for it to go. The user can bring it back with "
				"Ctrl+Z until Tauon is closed. No files are deleted, but tracks in no other playlist leave the library; the "
				"result counts these in lost_from_library.",
				{"playlist_id": playlist_id}, ("playlist_id",), self.delete_playlist),
		]

	@staticmethod
	def rules_help() -> str:
		return (
			"Rules are codes separated by spaces and run left to right. Take tracks first, then filter, sort and limit. "
			"Quotes are required where shown, with no space before them. N is a number.\n"
			+ gen.code_reference()
			+ "\nExamples: `a l d>5 st` is all loved tracks over 5 minutes, shuffled. `g\"jazz\" y<1970 rat>3 n50` is up to "
			"50 jazz tracks from before 1970 rated above 3 stars. A playlist source needs a take step after it: "
			"`s\"Party\" a st`."
		)

	# Reading ------------------------------------------------------------------

	def star(self, track: TrackClass) -> StarRecord | None:
		return self.pctl.star_store.db.get(self.pctl.star_store.object_key(track))

	def track_info(self, track: TrackClass) -> dict[str, Any]:
		star = self.star(track)
		return {
			"id": track.index,
			"title": track.title or track.filename,
			"artist": track.artist,
			"album": track.album,
			"year": get_year_from_string(track.date),
			"genre": track.genre,
			"seconds": round(track.length),
			"plays": self.plays(track, star),
			"stars": star.rating / 2 if star else 0,
			"loved": bool(star and star.loved),
		}

	@staticmethod
	def plays(track: TrackClass, star: StarRecord | None) -> int:
		return int(star.playtime / track.length) if star and track.length > 0 else 0

	def visible_tracks(self) -> dict[int, TrackClass]:
		"""Library tracks by id, leaving out private ones."""
		with DATABASE_LOCK:
			ids = dict.fromkeys(i for pl in self.pctl.multi_playlist if not pl.private for i in pl.playlist_ids)
			library = self.pctl.master_library
			return {i: library[i] for i in ids if i in library and not library[i].private}

	def modes(self) -> dict[str, str]:
		pctl = self.pctl
		return {
			"shuffle": "off" if not pctl.random_mode else "albums" if pctl.album_shuffle_mode else "tracks",
			"repeat": "off" if not pctl.repeat_mode else "album" if pctl.album_repeat_mode else "track",
		}

	def get_state(self) -> dict[str, Any]:
		pctl = self.pctl
		state = {
			PlayingState.STOPPED: "stopped", PlayingState.PLAYING: "playing",
			PlayingState.PAUSED: "paused", PlayingState.URL_STREAM: "radio",
		}[pctl.playing_state]
		result: dict[str, Any] = {"state": state, **self.modes()}

		if pctl.playing_state == PlayingState.URL_STREAM:
			station = self.tauon.radiobox.loaded_station
			result["station"] = station.title if station else ""
			result["station_track"] = pctl.tag_meta
		else:
			track = pctl.playing_object()
			if track is not None and pctl.is_private(track):
				result["track"] = "private"
			elif track is not None:
				result["track"] = self.track_info(track)
				result["position_seconds"] = round(pctl.playing_time)

		with DATABASE_LOCK:
			queue = [(item.track_id, item.playlist_id) for item in pctl.force_queue]
			private = {pl.uuid_int for pl in pctl.multi_playlist if pl.private}
		result["queue_length"] = len(queue)
		# An album in the queue shows as its first track
		result["queue"] = [
			{"id": track.index, "title": track.title or track.filename, "artist": track.artist, "album": track.album}
			for track_id, playlist_id in queue[:MAX_QUEUE_SHOWN]
			if playlist_id not in private and (track := pctl.master_library.get(track_id)) is not None and not track.private
		]
		return result

	def search_library(  # noqa: PLR0917
		self, query: str = "", genre: str = "", loved: bool | None = None, min_stars: float = 0, min_plays: int = 0,
		max_plays: int | None = None, year_from: int | None = None, year_to: int | None = None, sort: str = "plays",
		limit: int = 50, offset: int = 0,
	) -> dict[str, Any]:
		query = query.lower()
		genre = genre.lower()
		found: list[tuple[TrackClass, StarRecord | None]] = []
		for track in self.visible_tracks().values():
			if genre and genre not in track.genre.lower():
				continue
			if query and not search_magic(
					query, f"{track.title} {track.artist} {track.album_artist} {track.album} {track.genre}".lower()):
				continue
			if year_from is not None or year_to is not None:
				year = int(get_year_from_string(track.date) or 0)
				if not year or (year_from is not None and year < year_from) or (year_to is not None and year > year_to):
					continue
			star = self.star(track)
			if loved is not None and bool(star and star.loved) != loved:
				continue
			if min_stars and (star.rating if star else 0) < min_stars * 2:
				continue
			plays = self.plays(track, star)
			if plays < min_plays or (max_plays is not None and plays > max_plays):
				continue
			found.append((track, star))

		if sort == "plays":
			found.sort(key=lambda x: self.plays(*x), reverse=True)
		elif sort == "stars":
			found.sort(key=lambda x: (x[1].rating if x[1] else 0, self.plays(*x)), reverse=True)
		elif sort == "artist":
			found.sort(key=lambda x: (x[0].artist.lower(), x[0].album.lower()))
		else:
			# Undated tracks go last either way
			found.sort(key=lambda x: get_year_from_string(x[0].date) or "", reverse=sort == "newest")
			found.sort(key=lambda x: not get_year_from_string(x[0].date))
		return {
			"total_matches": len(found),
			"tracks": [self.track_info(track) for track, _star in found[offset:offset + limit]],
		}

	def list_playlists(self) -> dict[str, Any]:
		with DATABASE_LOCK:
			return {"playlists": [self.playlist_info(pl) for pl in self.pctl.multi_playlist if not pl.private]}

	def playlist_info(self, playlist: TauonPlaylist) -> dict[str, Any]:
		info: dict[str, Any] = {
			"playlist_id": playlist.uuid_int,
			"name": playlist.title,
			"tracks": len(playlist.playlist_ids),
			"editable": not self.edit_problem(playlist),
		}
		code = self.pctl.gen_codes.get(playlist.uuid_int)
		if code:
			tokens, _open = gen.tokenize(code)
			info["rules"] = gen.join([t for t in tokens if t != "auto"])
			info["auto_update"] = "auto" in tokens
		return info

	def get_playlist(self, playlist_id: int, limit: int = 50, offset: int = 0) -> dict[str, Any]:
		with DATABASE_LOCK:
			playlist = self.find_playlist(playlist_id)
			library = self.pctl.master_library
			tracks = [
				(row, library[i]) for row, i in enumerate(playlist.playlist_ids, 1)
				if i in library and not library[i].private]
			info = self.playlist_info(playlist)
		contents = [{"position": row, **self.track_info(track)} for row, track in tracks[offset:offset + limit]]
		return {**info, "tracks": len(tracks), "contents": contents}

	# Changing playlists -------------------------------------------------------

	def find_playlist(self, playlist_id: int) -> TauonPlaylist:
		playlist = next(
			(pl for pl in self.pctl.multi_playlist if pl.uuid_int == playlist_id and not pl.private), None)
		if playlist is None:
			raise ToolError("No playlist has that id.")
		return playlist

	def edit_problem(self, playlist: TauonPlaylist) -> str:
		"""Why a playlist can't be changed, or an empty string."""
		if playlist.locked:
			return "The user has locked this playlist."
		# Changes to a linked playlist would reach the server, and new rules would unlink it
		if not all(gen.is_local(step) for step in gen.parse(self.pctl.gen_codes.get(playlist.uuid_int, ""))):
			return "This playlist is tied to a server, a streaming service or its own contents. Only the user can change it."
		return ""

	def editable_playlist(self, playlist_id: int, smart: bool) -> TauonPlaylist:
		playlist = self.find_playlist(playlist_id)
		if problem := self.edit_problem(playlist):
			raise ToolError(problem)
		if smart and not self.pctl.gen_codes.get(playlist_id):
			raise ToolError("That is a normal playlist. Use add_to_playlist or update_playlist.")
		if not smart and self.pctl.gen_codes.get(playlist_id):
			raise ToolError("That is a smart playlist. Use update_smart_playlist or refresh_smart_playlist.")
		return playlist

	def change_playlist(
		self, playlist_id: int, smart: bool, change: Callable[[TauonPlaylist], None] | None = None,
	) -> TauonPlaylist:
		"""Back a playlist up for undo, then change it."""
		def job() -> TauonPlaylist:
			playlist = self.editable_playlist(playlist_id, smart)
			backup = self.tauon.undo.contents_of(playlist)
			if change is not None:
				change(playlist)
			self.tauon.undo.e.append(backup)
			self.pctl.notify_database_changed()
			return playlist

		return self.between_frames(job)

	def between_frames[T](self, job: Callable[[], T]) -> T:
		"""Run something on the main thread between frames, and return or raise what it does.

		A list that shrinks mid-draw crashes the tracklist. Don't hold DATABASE_LOCK when calling this,
		as the main thread may be waiting for it.
		"""
		results: list[T] = []
		errors: list[Exception] = []

		def run() -> None:
			try:
				with DATABASE_LOCK:
					results.append(job())
			except Exception as e:  # noqa: BLE001
				errors.append(e)

		self.tauon.run_between_frames(run)
		if errors:
			raise errors[0]
		return results[0]

	# Playback -----------------------------------------------------------------

	def control_playback(self, action: str) -> dict[str, Any]:
		pctl = self.pctl
		{
			"play": pctl.play, "pause": pctl.pause_only, "stop": pctl.stop, "next": pctl.advance, "previous": pctl.back,
		}[action]()
		return {"done": action}

	def set_playback_modes(self, shuffle: str | None = None, repeat: str | None = None) -> dict[str, Any]:
		tauon = self.tauon
		if shuffle is None and repeat is None:
			raise ToolError("Give shuffle, repeat or both.")
		self.refuse_lockdown()
		if shuffle is not None:
			{"off": tauon.menu_shuffle_off, "tracks": tauon.menu_set_random, "albums": tauon.menu_album_random}[shuffle]()
		if repeat is not None:
			{"off": tauon.menu_repeat_off, "track": tauon.menu_set_repeat, "album": tauon.menu_album_repeat}[repeat]()
		return self.modes()

	def refuse_lockdown(self) -> None:
		if self.prefs.shuffle_lock:
			raise ToolError("The player is in Shuffle Lockdown. The user has to leave it first.")

	def play_track(
		self, track_id: int | None = None, playlist_id: int | None = None, position: int | None = None,
	) -> dict[str, Any]:
		if track_id is None and playlist_id is None:
			raise ToolError("Give track_id, playlist_id or both.")
		if position is not None and playlist_id is None:
			raise ToolError("position needs a playlist_id.")
		self.refuse_lockdown()

		def play() -> dict[str, Any]:
			playlist = self.find_playlist(playlist_id) if playlist_id is not None else self.playlist_with(cast("int", track_id))
			row = self.find_row(playlist, track_id, position)
			self.play_row(playlist, row)
			track = self.pctl.master_library[playlist.playlist_ids[row]]
			return {
				"track": self.track_info(track), "playlist_id": playlist.uuid_int, "playlist": playlist.title,
				"position": row + 1}

		return self.between_frames(play)

	def add_to_queue(self, track_ids: list[int], next: bool = False) -> dict[str, Any]:  # noqa: A002
		from tauon.t_modules.t_main import MenuTrackRef  # noqa: PLC0415  # Circular at import time

		self.refuse_lockdown()
		known, unknown = self.known_ids(track_ids, repeats=True)

		def add() -> None:
			refs = []
			for track_id in known:
				playlist = self.playlist_with(track_id)
				refs.append(MenuTrackRef(track_id, playlist.playlist_ids.index(track_id), playlist.uuid_int))
			if next:
				# Each goes to the front, so the last one in ends up first
				for ref in reversed(refs):
					self.tauon.add_to_queue_next(ref)
			else:
				for ref in refs:
					self.tauon.add_to_queue(ref)

		self.between_frames(add)
		state = self.get_state()
		return {
			"added": len(known), "unknown_track_ids": unknown, "state": state["state"],
			"queue_length": state["queue_length"], "queue": state["queue"]}

	def playable(self, track_id: int) -> bool:
		track = self.pctl.master_library.get(track_id)
		return track is not None and not track.private

	def playlist_with(self, track_id: int) -> TauonPlaylist:
		"""A playlist holding the track: the one in view, else the one playing, else the first."""
		pctl = self.pctl
		order = [pctl.active_playlist_viewing, pctl.active_playlist_playing, *range(len(pctl.multi_playlist))]
		for index in order if self.playable(track_id) else ():
			if 0 <= index < len(pctl.multi_playlist):
				playlist = pctl.multi_playlist[index]
				if not playlist.private and track_id in playlist.playlist_ids:
					return playlist
		raise ToolError("No playlist has a track with that id. Get ids from search_library.")

	def find_row(self, playlist: TauonPlaylist, track_id: int | None, position: int | None) -> int:
		"""Index of the track to play, or raise saying why there isn't one."""
		ids = playlist.playlist_ids
		if position is not None:
			if position > len(ids):
				raise ToolError(f"That playlist only has {len(ids)} tracks.")
			row = position - 1
			if not self.playable(ids[row]):
				raise ToolError("The track at that position is private or missing.")
			if track_id is not None and ids[row] != track_id:
				raise ToolError("A different track is at that position now. Read the playlist again.")
			return row
		for row, i in enumerate(ids):
			if (track_id is None or i == track_id) and self.playable(i):
				return row
		raise ToolError("That playlist has nothing to play." if track_id is None else "That track isn't in that playlist.")

	def leave_radio_view(self) -> None:
		"""Playlist functions act on the station lists while the radio view is open."""
		if self.gui.radio_view:
			self.tauon.exit_combo()
			if self.gui.radio_view:
				raise ToolError("The radio view is open. The user has to leave it first.")

	def play_row(self, playlist: TauonPlaylist, row: int) -> None:
		"""Show a playlist and play from a row of it. Main thread, between frames."""
		self.leave_radio_view()
		self.pctl.switch_playlist(self.pctl.multi_playlist.index(playlist))
		self.pctl.jump(playlist.playlist_ids[row], row)

	# Playlists ----------------------------------------------------------------

	def known_ids(self, track_ids: list[int], repeats: bool = False) -> tuple[list[int], list[int]]:
		"""Split ids into those in the library and those not, dropping repeats unless they are wanted."""
		visible = self.visible_tracks()
		unique = list(dict.fromkeys(track_ids))
		known = [i for i in (track_ids if repeats else unique) if i in visible]
		if not known:
			raise ToolError("None of those track ids are in the library. Get ids from search_library.")
		return known, [i for i in unique if i not in visible]

	def add_playlist(self, name: str, track_ids: list[int], code: str = "") -> TauonPlaylist:
		title = " ".join(name.split())[:MAX_TITLE]
		if not title:
			raise ToolError("name is empty")
		with DATABASE_LOCK:
			playlist = self.tauon.pl_gen(title=self.tauon.gen_unique_pl_title(title), playlist_ids=track_ids)
			if code:
				self.pctl.gen_codes[playlist.uuid_int] = code
			self.pctl.multi_playlist.append(playlist)
			self.pctl.notify_database_changed()
		return playlist

	def create_playlist(self, name: str, track_ids: list[int], play: bool = False) -> dict[str, Any]:
		if play:
			self.refuse_lockdown()
		known, unknown = self.known_ids(track_ids)
		playlist = self.add_playlist(name, known)
		if play:
			self.between_frames(lambda: self.play_row(playlist, 0))
		return {**self.playlist_info(playlist), "unknown_track_ids": unknown}

	def add_to_playlist(self, playlist_id: int, track_ids: list[int]) -> dict[str, Any]:
		known, unknown = self.known_ids(track_ids)
		added: list[int] = []

		def add(playlist: TauonPlaylist) -> None:
			present = set(playlist.playlist_ids)
			added.extend(i for i in known if i not in present)
			if not added:
				raise ToolError(
					"Nothing to add: those tracks are already in the playlist"
					+ (f", or not in the library: {unknown}" if unknown else "."))
			playlist.playlist_ids.extend(added)

		playlist = self.change_playlist(playlist_id, smart=False, change=add)
		self.refresh_views(playlist_id)
		return {**self.playlist_info(playlist), "added": len(added), "unknown_track_ids": unknown}

	def update_playlist(self, playlist_id: int, track_ids: list[int]) -> dict[str, Any]:
		pctl = self.pctl
		known, unknown = self.known_ids(track_ids, repeats=True)
		before = self.visible_tracks()

		def replace(playlist: TauonPlaylist) -> None:
			index = pctl.multi_playlist.index(playlist)
			# The assistant can't see private tracks, so it can't have meant to remove them
			library = pctl.master_library
			new = known + [i for i in playlist.playlist_ids if i in library and library[i].private]
			# In place: default_playlist is this same list while it's in view
			playlist.playlist_ids[:] = new
			playlist.pre_sort_ids = []
			playlist.position = 0
			playlist.selected = 0
			if index == pctl.active_playlist_viewing:
				pctl.playlist_view_position = 0
				pctl.selected_in_playlist = 0
				self.gui.shift_selection = [0]
			if index == pctl.active_playlist_playing:
				track = pctl.playing_object()
				pctl.playlist_playing_position = new.index(track.index) if track and track.index in new else -1

		playlist = self.change_playlist(playlist_id, smart=False, change=replace)
		self.refresh_views(playlist_id)
		lost = len(before.keys() - self.visible_tracks().keys())
		return {**self.playlist_info(playlist), "unknown_track_ids": unknown, "lost_from_library": lost}

	def delete_playlist(self, playlist_id: int) -> dict[str, Any]:
		before = self.visible_tracks()

		def delete() -> dict[str, Any]:
			playlist = self.find_playlist(playlist_id)
			if problem := self.edit_problem(playlist):
				raise ToolError(problem)
			if self.gui.rename_playlist_box:
				raise ToolError("The user is renaming a playlist. Try again when they have finished.")
			self.leave_radio_view()
			self.pctl.delete_playlist_force(self.pctl.multi_playlist.index(playlist))
			return {"deleted": playlist.title, "tracks": len(playlist.playlist_ids)}

		result = self.between_frames(delete)
		self.pctl.shuffle_pools.pop(playlist_id, None)
		return {**result, "lost_from_library": len(before.keys() - self.visible_tracks().keys())}

	def refresh_views(self, playlist_id: int) -> None:
		self.pctl.shuffle_pools.pop(playlist_id, None)
		self.tauon.tree_view_box.clear_target_pl(0, playlist_id)
		self.tauon.reload()

	# Smart playlists ----------------------------------------------------------

	def check_rules(self, rules: str, auto_update: bool) -> str:
		"""Generator code for the rules, or raise saying what is wrong with them."""
		tokens, open_quote = gen.tokenize(" ".join(rules.split()))
		if open_quote:
			raise ToolError("A quote is left open.")
		tokens = [t for t in tokens if t != "auto"]
		if not tokens:
			raise ToolError("rules is empty")
		steps = [gen.parse_step(t) for t in tokens]
		if problem := gen.problem(steps):
			raise ToolError(problem)
		for step in steps:
			if not gen.is_local(step):
				raise ToolError(f"{step.token} can't be used here. Only rules on the local library are allowed.")
			if step.kind and step.kind.id in ("playlist", "not_in"):
				self.check_playlist_name(step.values.get("v", ""))
			if step.kind and step.kind.id == "sort_column":
				self.check_column(step.values.get("v", ""))
		if auto_update:
			tokens.append("auto")
		return gen.join(tokens)

	def check_column(self, name: str) -> None:
		# Regenerating skips a column it doesn't know without saying so
		columns = self.tauon.column_names
		if not {name.lower(), _(name).lower()} & {column.lower() for column in columns}:
			raise ToolError(f"There is no column named {name}. Columns: {', '.join(columns)}")

	def check_playlist_name(self, name: str) -> None:
		# Matched the way generators do, by whole title and then by its start
		titles = [(pl.title.lower(), pl.private) for pl in self.pctl.multi_playlist]
		match = next((t for t in titles if t[0] == name.lower()), None) \
			or next((t for t in titles if t[0].startswith(name.lower())), None)
		if match is None or match[1]:
			raise ToolError(f"There is no playlist named {name}.")

	def fill(self, playlist: TauonPlaylist) -> dict[str, Any]:
		"""Run a smart playlist's rules and describe the outcome."""
		pctl = self.pctl
		deadline = time.monotonic() + REGEN_WAIT_S
		while pctl.regen_in_progress and time.monotonic() < deadline:
			time.sleep(0.05)
		if pctl.regen_in_progress:
			# Leave it to the worker thread
			if playlist.uuid_int not in self.gui.regen_queue:
				self.gui.regen_queue.append(playlist.uuid_int)
			self.tauon.thread_manager.ready("worker")
			return {**self.playlist_info(playlist), "note": "Another playlist is being refreshed. This one fills after it."}

		self.tauon.regenerate_playlist(silent=True, id=playlist.uuid_int)
		pctl.shuffle_pools.pop(playlist.uuid_int, None)
		info = self.playlist_info(playlist)
		if not playlist.playlist_ids:
			info["note"] = "The rules match no tracks."
		return info

	def create_smart_playlist(
		self, name: str, rules: str, auto_update: bool = True, play: bool = False,
	) -> dict[str, Any]:
		if play:
			self.refuse_lockdown()
		playlist = self.add_playlist(name, [], self.check_rules(rules, auto_update))
		info = self.fill(playlist)
		if play and playlist.playlist_ids:
			self.between_frames(lambda: self.play_row(playlist, 0))
		return info

	def update_smart_playlist(self, playlist_id: int, rules: str, auto_update: bool | None = None) -> dict[str, Any]:
		def set_rules(_playlist: TauonPlaylist) -> None:
			codes = self.pctl.gen_codes
			auto = "auto" in gen.tokenize(codes[playlist_id])[0] if auto_update is None else auto_update
			codes[playlist_id] = self.check_rules(rules, auto)

		return self.fill(self.change_playlist(playlist_id, smart=True, change=set_rules))

	def refresh_smart_playlist(self, playlist_id: int) -> dict[str, Any]:
		return self.fill(self.change_playlist(playlist_id, smart=True))


def handle_message(tools: PlayerTools, version: str, message: object) -> dict[str, Any] | None:
	"""Answer one JSON-RPC message. None for a notification, which gets no answer."""

	def error(code: int, text: str) -> dict[str, Any]:
		return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": text}}

	message_id = None
	if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
		return error(INVALID_REQUEST, "Expected a single JSON-RPC 2.0 message")
	if "id" not in message or "method" not in message:
		return None
	message_id = message["id"]
	method = message["method"]
	params = message.get("params") or {}
	if not isinstance(params, dict):
		return error(INVALID_PARAMS, "params must be an object")

	if method == "initialize":
		asked = params.get("protocolVersion")
		result: dict[str, Any] = {
			"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
			"capabilities": {"tools": {}},
			"serverInfo": {"name": "tauon", "title": "Tauon", "version": version},
			"instructions": INSTRUCTIONS,
		}
	elif method == "ping":
		result = {}
	elif method == "tools/list":
		result = {"tools": [tool.listing() for tool in tools.tools.values()]}
	elif method == "tools/call":
		name = params.get("name")
		args = params.get("arguments") or {}
		if not isinstance(name, str) or name not in tools.tools:
			return error(INVALID_PARAMS, f"Unknown tool: {name}")
		if not isinstance(args, dict):
			return error(INVALID_PARAMS, "arguments must be an object")
		failed = False
		try:
			text = json.dumps(tools.call(name, args), ensure_ascii=False)
		except ToolError as e:
			failed = True
			text = str(e)
		except Exception:
			logging.exception("MCP tool %s failed", name)
			failed = True
			text = "Something went wrong in Tauon. Its log has the details."
		result = {"content": [{"type": "text", "text": text}], "isError": failed}
	else:
		return error(METHOD_NOT_FOUND, f"Unknown method: {method}")
	return {"jsonrpc": "2.0", "id": message_id, "result": result}


class LoopbackHTTPServer(ThreadingHTTPServer):
	# On Windows this would let another program take over the port
	allow_reuse_address = os.name != "nt"

	def server_bind(self) -> None:
		# HTTPServer looks up the host's name here, which can stall for seconds
		TCPServer.server_bind(self)
		self.server_name = "127.0.0.1"
		self.server_port = self.server_address[1]


class MCPServer:
	"""Runs the HTTP endpoint, which can be started and stopped at any time."""

	# Seconds between checks for a stop request, so the longest stop() can take
	poll_interval = 0.5

	def __init__(self, tauon: Tauon, port: int = MCP_PORT) -> None:
		self.tauon = tauon
		self.port = port
		self.tools = PlayerTools(tauon)
		self.httpd: LoopbackHTTPServer | None = None

	@property
	def running(self) -> bool:
		return self.httpd is not None

	def start(self) -> bool:
		if self.httpd is not None:
			return True
		try:
			self.httpd = LoopbackHTTPServer(("127.0.0.1", self.port), self._handler())
		except OSError:
			logging.exception("Failed to start the MCP server")
			return False
		self.port = self.httpd.server_address[1]
		threading.Thread(
			target=self.httpd.serve_forever, args=(self.poll_interval,), name="mcp-server", daemon=True).start()
		logging.info("MCP server listening on 127.0.0.1:%s", self.port)
		return True

	def stop(self) -> None:
		httpd, self.httpd = self.httpd, None
		if httpd is not None:
			httpd.shutdown()
			httpd.server_close()

	def refusal(self, handler: BaseHTTPRequestHandler) -> tuple[int, str] | None:
		"""Status and reason to turn a request away with, or None to accept it."""
		headers = handler.headers
		# Web pages send an Origin, and one using DNS rebinding sends its own Host
		if headers.get("Origin") is not None:
			return 403, "Requests from web pages are not allowed"
		if headers.get("Host", "").lower() not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
			return 403, "Unexpected Host"
		if handler.path.split("?", 1)[0] != MCP_PATH:
			return 404, "Not found"
		scheme, _sep, given = headers.get("Authorization", "").partition(" ")
		token = self.tauon.prefs.mcp_token
		if not token or scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), token.encode()):
			return 401, "Missing or wrong token"
		if handler.command != "POST":
			return 405, "Only POST is supported"
		if headers.get_content_type() != "application/json":
			return 415, "Content-Type must be application/json"
		version = headers.get("MCP-Protocol-Version")
		if version is not None and version not in PROTOCOL_VERSIONS:
			return 400, "Unsupported MCP-Protocol-Version"
		return None

	def _handler(self) -> type[BaseHTTPRequestHandler]:
		server = self

		class Handler(BaseHTTPRequestHandler):
			timeout = 30

			def log_message(self, format: str, *args: object) -> None:  # noqa: A002
				logging.debug("MCP: %s", format % args)

			def reply(self, status: int, data: object = None) -> None:
				body = b"" if data is None else json.dumps(data, ensure_ascii=False).encode()
				self.send_response(status)
				if data is not None:
					self.send_header("Content-Type", "application/json")
				if status == 405:
					self.send_header("Allow", "POST")
				if status == 401:
					self.send_header("WWW-Authenticate", 'Bearer realm="Tauon"')
				self.send_header("Content-Length", str(len(body)))
				self.end_headers()
				self.wfile.write(body)

			def handle_request_message(self) -> None:
				length = self.headers.get("Content-Length", "")
				if refused := server.refusal(self):
					# Closing with the body unread can reset the connection before the reply arrives
					if length.isdecimal():
						self.rfile.read(min(int(length), MAX_BODY))
					self.reply(refused[0], {"error": refused[1]})
					return
				if not length.isdecimal():
					self.reply(411, {"error": "Content-Length is required"})
					return
				if int(length) > MAX_BODY:
					self.reply(413, {"error": "Request too large"})
					return
				try:
					message = json.loads(self.rfile.read(int(length)))
				except (ValueError, RecursionError):
					self.reply(400, {
						"jsonrpc": "2.0", "id": None, "error": {"code": PARSE_ERROR, "message": "Parse error"}})
					return
				answer = handle_message(server.tools, server.tauon.n_version, message)
				if answer is None:
					self.reply(202)
				else:
					self.reply(400 if answer.get("error", {}).get("code") == INVALID_REQUEST else 200, answer)

			do_GET = do_POST = do_DELETE = do_OPTIONS = handle_request_message  # noqa: N815

		return Handler
