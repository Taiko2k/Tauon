# Copyright © 2026, Tauon contributors

"""Loopback HTTP API for local MCP (Model Context Protocol) clients.

Binds to 127.0.0.1 only with no auth: anything running as this user can drive the player.
A stdio MCP server (tools/tauon-mcp.py) wraps these endpoints for LLM agents.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import TYPE_CHECKING

if TYPE_CHECKING:
	from tauon.t_modules.t_main import PlayerCtl, Tauon

# ponytail: fixed port, env override for tests or conflicts
MCP_PORT = int(os.environ.get("TAUON_MCP_PORT", "7813"))


class _Server(ThreadingMixIn, HTTPServer):
	daemon_threads = True


def mcpserve(pctl: PlayerCtl, tauon: Tauon, port: int = MCP_PORT) -> None:
	class Server(BaseHTTPRequestHandler):
		def log_message(self, format: str, *args) -> None:
			logging.info(format % args)

		# ------------------------------------------------------------- helpers
		def send_json(self, data: object, status: int = 200) -> None:
			body = json.dumps(data).encode()
			self.send_response(status)
			self.send_header("Content-type", "application/json")
			self.send_header("Content-Length", str(len(body)))
			self.end_headers()
			self.wfile.write(body)

		def read_json(self) -> dict | None:
			length = int(self.headers.get("Content-Length") or 0)
			if length <= 0 or length > 1_000_000:
				return None
			try:
				data = json.loads(self.rfile.read(length))
			except (ValueError, UnicodeDecodeError):
				return None
			return data if isinstance(data, dict) else None

		def track_json(self, track_id: int) -> dict:
			track = pctl.master_library[track_id]
			record = pctl.star_store.db.get(pctl.star_store.object_key(track))
			playtime = record.playtime if record else 0.0
			rating = record.rating if record else 0
			return {
				"id": track_id,
				"title": track.title,
				"artist": track.artist,
				"album": track.album,
				"length": round(track.length),
				"plays": round(playtime / track.length) if track.length > 1 else 0,
				"playtime_seconds": round(playtime),
				"rating": rating,
			}

		# ------------------------------------------------------------- GET
		def do_GET(self) -> None:
			path = self.path.split("?", 1)[0]
			try:
				if path == "/state":
					self.send_json(self.state_json())
				elif path == "/library":
					self.send_json({"tracks": self.library_json(self.path)})
				elif path == "/smart":
					self.smart_list_json()
				else:
					self.send_json({"error": "not found"}, status=404)
			except Exception as e:  # noqa: BLE001
				logging.exception("MCP GET %s failed", self.path)
				self.send_json({"error": f"{type(e).__name__}: {e}"}, status=500)

		def state_json(self) -> dict:
			from tauon.t_modules.t_main import PlayingState

			track = pctl.playing_object()
			state = {
				"playing": pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM),
				"position": round(pctl.playing_time or 0),
				"shuffle": bool(pctl.random_mode),
				"repeat": bool(pctl.repeat_mode),
				"queue_length": len(pctl.track_queue),
				"track": None,
			}
			if track is not None:
				state["track"] = self.track_json(track.index)
			return state

		def library_json(self, full_path: str) -> list[dict]:
			from urllib.parse import parse_qs, urlparse

			params = parse_qs(urlparse(full_path).query)
			query = (params.get("q", [""])[0] or "").lower()
			min_rating = int(params.get("min_rating", ["0"])[0] or 0)
			sort = params.get("sort", ["plays"])[0]
			limit = min(int(params.get("limit", ["50"])[0] or 50), 200)

			tracks: list[dict] = []
			for track_id in pctl.master_library:
				data = self.track_json(track_id)
				if data["rating"] < min_rating:
					continue
				if query:
					haystack = f"{data['title']} {data['artist']} {data['album']}".lower()
					if query not in haystack:
						continue
				tracks.append(data)

			if sort == "rating":
				tracks.sort(key=lambda t: (t["rating"], t["plays"]), reverse=True)
			elif sort == "title":
				tracks.sort(key=lambda t: (t["artist"], t["album"], t["title"]))
			else:
				tracks.sort(key=lambda t: t["plays"], reverse=True)
			return tracks[:limit]

		# ------------------------------------------------------------- POST
		def do_POST(self) -> None:
			path = self.path.split("?", 1)[0]
			try:
				data = self.read_json()
				if data is None:
					self.send_json({"error": "invalid json"}, status=400)
					return

				if path == "/command":
					self.command_json(data)
				elif path == "/playlist":
					self.playlist_json(data)
				elif path == "/smart_playlist":
					self.smart_playlist_json(data)
				elif path == "/rating":
					self.rating_json(data)
				else:
					self.send_json({"error": "not found"}, status=404)
			except Exception as e:  # noqa: BLE001
				logging.exception("MCP POST %s failed", self.path)
				self.send_json({"error": f"{type(e).__name__}: {e}"}, status=500)

		def command_json(self, data: dict) -> None:
			from tauon.t_modules.t_webserve import remote_command_handler

			cmd = str(data.get("cmd", ""))
			okay = remote_command_handler(tauon)(cmd, None)
			self.send_json({"okay": okay})

		def playlist_json(self, data: dict) -> None:
			name = str(data.get("name", "")).strip()
			ids = [i for i in data.get("ids", []) if isinstance(i, int)]
			if not name or not ids:
				self.send_json({"error": "name and non-empty integer ids required"}, status=400)
				return

			valid = [i for i in ids if i in pctl.master_library]
			known = {pl.title for pl in pctl.multi_playlist}
			if name in known:
				# Replace the existing playlist's contents so re-generating is idempotent
				pl_index = next(i for i, pl in enumerate(pctl.multi_playlist) if pl.title == name)
			else:
				title = tauon.gen_unique_pl_title(name)
				pctl.multi_playlist.append(tauon.pl_gen(title=title))
				pl_index = len(pctl.multi_playlist) - 1

			playlist = pctl.multi_playlist[pl_index]
			playlist.playlist_ids = valid
			tauon.pctl.after_import_flag = True
			tauon.pctl.notify_database_changed()
			tauon.pctl.update_shuffle_pool(tauon.pctl.pl_to_id(pl_index))

			result: dict = {"okay": True, "title": playlist.title, "tracks": len(valid), "dropped": len(ids) - len(valid)}
			if data.get("play"):
				pctl.switch_playlist(pl_index)
				pctl.play()
				result["playing"] = True
			tauon.wake()
			self.send_json(result)

		def smart_list_json(self) -> None:
			playlists = [
				{"title": pl.title, "code": code, "tracks": len(pl.playlist_ids)}
				for pl in pctl.multi_playlist
				if (code := pctl.gen_codes.get(pl.uuid_int))
			]
			self.send_json({"playlists": playlists})

		def smart_playlist_json(self, data: dict) -> None:
			from tauon.t_modules import t_generator as gen

			name = str(data.get("name", "")).strip()
			code = str(data.get("code", "")).strip()
			if not name or not code:
				self.send_json({"error": "name and code required"}, status=400)
				return

			problem = gen.problem(gen.parse(code))
			if problem:
				self.send_json({"okay": False, "error": f"invalid generator code: {problem}"})
				return

			# Never attach a generator to a playlist with content: it would be wiped on regen
			pl_index = next(
				(i for i, pl in enumerate(pctl.multi_playlist)
				 if pl.title == name and (not pl.playlist_ids or pl.uuid_int in pctl.gen_codes)),
				None,
			)
			if pl_index is None:
				pctl.multi_playlist.append(tauon.pl_gen(title=tauon.gen_unique_pl_title(name)))
				pl_index = len(pctl.multi_playlist) - 1

			playlist = pctl.multi_playlist[pl_index]
			auto_added = "auto" not in code.split()
			if auto_added:
				code += " auto"
			pctl.gen_codes[playlist.uuid_int] = code
			pctl.notify_database_changed()
			pctl.switch_playlist(pl_index)

			# Regeneration runs on the main loop, like the generator editor does
			if playlist.uuid_int not in tauon.gui.regen_queue:
				tauon.gui.regen_queue.append(playlist.uuid_int)
			tauon.gui.request_frame()
			tauon.thread_manager.ready("worker")
			tauon.wake()

			result: dict = {"okay": True, "title": playlist.title, "code": code}
			if auto_added:
				result["auto_added"] = True
			self.send_json(result)

		def rating_json(self, data: dict) -> None:
			track_id = data.get("id")
			rating = data.get("rating")
			if not isinstance(track_id, int) or track_id not in pctl.master_library:
				self.send_json({"error": "unknown track id"}, status=404)
				return
			if not isinstance(rating, (int, float)) or not 0 <= rating <= 10:
				self.send_json({"error": "rating must be 0-10"}, status=400)
				return
			pctl.star_store.set_rating(track_id, int(rating))
			tauon.wake()
			self.send_json({"okay": True, "id": track_id, "rating": int(rating)})

	httpd = _Server(("127.0.0.1", port), Server)
	logging.info(f"MCP API listening on 127.0.0.1:{port}")
	httpd.serve_forever()
