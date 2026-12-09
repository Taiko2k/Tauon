"""Tauon Music Box - Web interface module"""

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

import contextlib
import hashlib
import html
import io
import json
import logging
import os
import socket
import struct
import subprocess
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import TYPE_CHECKING

import mutagen
import requests
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from tauon.t_modules.t_cast_audio import audio_mime_type
from tauon.t_modules.t_enums import Backend, PlayingState, StopMode
from tauon.t_modules.t_extra import Timer, ffmpeg_input_format
from tauon.t_modules.t_tagsave import reading
from tauon.t_modules.t_tidal import is_manifest

try:
	from zeroconf import ServiceInfo, Zeroconf
except ModuleNotFoundError:
	ServiceInfo = None
	Zeroconf = None
except Exception:
	logging.exception("Failed to import zeroconf, remote API discovery will be disabled.")
	ServiceInfo = None
	Zeroconf = None

if TYPE_CHECKING:
	from collections.abc import Callable
	from typing import Any

	from tauon.t_modules.t_main import AlbumArt, GuiVar, PlayerCtl, Prefs, Strings, Tauon, TrackClass


REMOTE_API_PORT = 7814
REMOTE_API_SERVICE_TYPE = "_tauon-remote._tcp.local."

# Bit rate used by the Opus transcode in /api1/fileopus/. A request that names
# no usable bit rate gets the default, which is what clients predating the
# bitrate parameter — any older release of the iOS app — always receive.
OPUS_DEFAULT_BITRATE_KBPS = 84
OPUS_MIN_BITRATE_KBPS = 32
# libopus refuses more than 256 kbps for a mono stream, so the ceiling is the
# same for every channel layout rather than only for stereo.
OPUS_MAX_BITRATE_KBPS = 256


def parse_opus_bitrate(raw: str | None) -> int | None:
	"""Read a requested Opus bit rate in kbps, or None to use the default.

	The endpoint is unauthenticated on the local network and the value ends up in
	an ffmpeg argument list, so anything but digits is discarded rather than
	rejected: a garbled request then behaves exactly as it did before the
	parameter existed.
	"""
	if not raw or not raw.isdigit():
		return None
	return max(OPUS_MIN_BITRATE_KBPS, min(OPUS_MAX_BITRATE_KBPS, int(raw)))


def get_local_ipv4_address() -> str | None:
	s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
	s.settimeout(0)
	try:
		# Doesn't need to be reachable, only needs to select the active local interface.
		s.connect(("10.255.255.255", 1))
		return s.getsockname()[0]
	except Exception:
		logging.exception("Failed to determine local IPv4 address for remote API discovery.")
		return None
	finally:
		s.close()


class RemoteAPIZeroconfPublisher:
	def __init__(self, port: int = REMOTE_API_PORT) -> None:
		self.port = port
		self.zeroconf: Zeroconf | None = None
		self.service_info: ServiceInfo | None = None

	def start(self) -> None:
		if Zeroconf is None or ServiceInfo is None:
			logging.info("zeroconf unavailable, skipping remote API discovery registration.")
			return

		address = get_local_ipv4_address()
		if address is None:
			logging.warning("Remote API discovery registration skipped because no local IPv4 address was available.")
			return

		host_name = socket.gethostname().split(".")[0].strip() or "Tauon"
		server_name = f"{host_name}.local."
		service_name = f"Tauon Remote ({host_name}).{REMOTE_API_SERVICE_TYPE}"
		properties = {
			"app": "Tauon",
			"path": "/api1",
			"version": "1",
		}

		self.zeroconf = Zeroconf()
		self.service_info = ServiceInfo(
			REMOTE_API_SERVICE_TYPE,
			service_name,
			addresses=[socket.inet_aton(address)],
			port=self.port,
			properties=properties,
			server=server_name,
		)
		try:
			self.zeroconf.register_service(self.service_info)
			logging.info(f"Registered Tauon remote API discovery on {address}:{self.port}")
		except Exception:
			logging.exception("Failed to register Tauon remote API discovery service.")
			self.stop()

	def stop(self) -> None:
		if self.zeroconf is None:
			return
		if self.service_info is not None:
			try:
				self.zeroconf.unregister_service(self.service_info)
			except Exception:
				logging.exception("Failed to unregister Tauon remote API discovery service.")
		try:
			self.zeroconf.close()
		except Exception:
			logging.exception("Failed to close zeroconf after remote API discovery shutdown.")
		finally:
			self.zeroconf = None
			self.service_info = None


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
	pass


class VorbisMonitor:
	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.reset()
		self.enable: bool = True
		self.synced: bool = False
		self.buffer = io.BytesIO()
		self.tries: int = 0

	def reset(self, tries: int = 0) -> None:
		self.enable = True
		self.synced = False
		self.buffer = io.BytesIO()
		self.tries = tries

	def input(self, data: bytes) -> None:
		if not self.enable:
			return

		b = self.buffer
		b.seek(0, io.SEEK_END)
		b.write(data)

		# Check there's enough data to decode header
		b.seek(0, io.SEEK_END)
		l = b.tell()
		if l < 128:
			logging.info("Not enough data to parse vorbis")
			return

		# Get page length
		b.seek(0, io.SEEK_SET)
		ogg = b.read(4)

		if ogg != b"OggS":
			f = data.find(b"OggS")
			self.reset(self.tries)
			if f > -1:
				logging.info("Ogg stream synced")
				data = data[f:]
				b = self.buffer
				b.write(data)
			else:
				self.tries += 1
				if self.tries > 100:
					logging.info("Giving up looking for OGG pages")
					self.enable = False
				return

			# self.enable = False
			# return

		b.seek(0, io.SEEK_SET)
		header = struct.unpack("<4sBBqIIiB", b.read(27))
		segment_count = header[7]

		# Ensure we can read the segment table
		seg_bytes = b.read(segment_count)
		if len(seg_bytes) < segment_count:
			return  # wait for more data

		segs = seg_bytes

		length = 0
		for s in segs:
			length += s

		length += 27 + header[7]

		if l > length:
			h = b.read(7)
			# logging.info(h)
			if h in {b"\x03vorbis", b"OpusTag"}:
				if h == b"OpusTag":
					b.seek(1, io.SEEK_CUR)

				vendor_length = int.from_bytes(b.read(4), byteorder="little")
				vendor = int.from_bytes(b.read(vendor_length), byteorder="little")
				comment_list_length = int.from_bytes(b.read(4), byteorder="little")

				found_tags = {}
				for i in range(comment_list_length):
					comment_length = int.from_bytes(b.read(4), byteorder="little")
					comment = b.read(comment_length)

					key, value = comment.decode().split("=", 1)

					if key == "title":
						found_tags["title"] = value
					if key == "artist":
						found_tags["artist"] = value
					if key == "year":
						found_tags["year"] = value
					if key == "album":
						found_tags["album"] = value

				line = ""
				if "title" in found_tags:
					line += found_tags["title"]
					if "artist" in found_tags:
						line = found_tags["artist"] + " - " + line

				if self.tauon.radiobox.parse_vorbis_okay():
					self.tauon.pctl.found_tags = found_tags
					self.tauon.pctl.tag_meta = line

				logging.info("Found vorbis comment")
				logging.info(line)

			# Consume page from buffer
			b.seek(length, io.SEEK_SET)
			new = io.BytesIO()
			new.write(b.read())
			self.buffer = new


def send_file(path: str, mime: str, server) -> None:
	range_req = False
	start = 0
	end = None
	range_header = server.headers.get("Range")

	try:
		with open(path, "rb") as f:
			f.seek(0, 2)
			length = f.tell()

			if range_header:
				try:
					unit, value = range_header.split("=", 1)
					if unit.strip().lower() != "bytes" or "," in value:
						raise ValueError
					start_str, end_str = value.split("-", 1)
					if not start_str and not end_str:
						raise ValueError
					if start_str:
						start = int(start_str)
						if start < 0:
							raise ValueError
						end = int(end_str) if end_str else length - 1
						if end < 0:
							raise ValueError
					else:
						# Suffix ranges: bytes=-500 means last 500 bytes
						suffix_length = int(end_str)
						if suffix_length <= 0:
							raise ValueError
						start = max(0, length - suffix_length)
						end = length - 1
					range_req = True
				except (IndexError, ValueError):
					range_req = False
					start = 0
					end = None

			if range_req:
				if start >= length or end is None or end < start:
					server.send_response(416)
					server.send_header("Accept-Ranges", "bytes")
					server.send_header("Content-Range", f"bytes */{length}")
					server.end_headers()
					return
				if end >= length:
					end = length - 1
				chunk_length = end - start + 1
				server.send_response(206)
				server.send_header("Accept-Ranges", "bytes")
				server.send_header("Content-Range", f"bytes {start}-{end}/{length}")
				server.send_header("Content-Length", str(chunk_length))
				server.send_header("Content-Type", mime)
				f.seek(start)
			else:
				server.send_response(200)
				server.send_header("Accept-Ranges", "bytes")
				server.send_header("Content-Type", mime)
				server.send_header("Content-Length", str(length))
				f.seek(0)

			server.end_headers()

			remaining = end - start + 1 if range_req else None
			while True:
				read_size = 65536 if remaining is None else min(65536, remaining)
				if read_size <= 0:
					break
				data = f.read(read_size)
				if not data:
					break
				server.wfile.write(data)
				if remaining is not None:
					remaining -= len(data)
	except OSError:
		server.send_response(404)
		server.end_headers()


def cached_audio_mime_type(path: str, track: TrackClass) -> str:
	"""Identify extensionless downloads and remuxed or transcoded cache files."""
	try:
		audio = mutagen.File(path)
		if audio is not None:
			return audio.mime[0]
	except (OSError, mutagen.MutagenError):
		logging.warning("Could not identify cached Listen Along audio")
	return audio_mime_type(track.container or track.file_ext)


def stage_network_track(track: TrackClass, tauon: Tauon) -> tuple[str | None, bool]:
	"""Download a remote track to a file of its own, for transcoding.

	Returns the path, and whether the caller should fall back to the playback
	cache: the provider handed back a multipart stream, and remuxing one is
	something only the cache knows how to do.

	The provider URL and its credentials never leave this function, and the
	file it writes holds audio the provider sent, never anything of the host's.
	"""
	try:
		url, params = tauon.pctl.get_url(track)
	except Exception:
		logging.exception("Could not resolve remote audio")
		return None, False

	if is_manifest(url):
		return None, True
	if isinstance(url, (list, tuple)):
		if len(url) > 1:
			return None, True
		url = url[0] if url else None

	if not isinstance(url, str) or not url.startswith(("http://", "https://")):
		return None, False

	path: str | None = None
	try:
		with requests.get(
			url, params=params, headers={"Accept-Encoding": "identity"}, stream=True, timeout=(5, 30),
		) as response:
			if response.status_code not in (200, 206):
				logging.error("Remote audio download returned HTTP %s", response.status_code)
				return None, False
			handle = tempfile.NamedTemporaryFile(prefix="tauon-remote-", delete=False)  # noqa: SIM115
			path = handle.name
			with handle:
				for chunk in response.raw.stream(65536, decode_content=False):
					handle.write(chunk)
		if os.path.getsize(path) == 0:
			logging.error("Remote audio download was empty")
			discard_staged_track(path)
			return None, False
	except (requests.RequestException, Urllib3HTTPError, OSError):
		logging.error("Could not download remote audio")  # noqa: TRY400
		discard_staged_track(path)
		return None, False
	return path, False


def discard_staged_track(path: str | None) -> None:
	if path:
		with contextlib.suppress(OSError):
			os.remove(path)


def send_network_audio(
	track: TrackClass,
	tauon: Tauon,
	server: BaseHTTPRequestHandler,
	*,
	current_only: bool = True,
	transcode: Callable[[str], None] | None = None,
) -> None:
	"""Serve remote audio without exposing provider URLs or credentials."""
	pctl = tauon.pctl
	cache = tauon.cachement

	def send_cached_audio(path: str) -> None:
		if transcode is not None:
			transcode(path)
		else:
			send_file(path, cached_audio_mime_type(path, track), server)

	path = cache.get_local_instant(track)
	if path:
		if current_only and pctl.playing_object() is not track:
			server.send_error(403)
			return
		send_cached_audio(path)
		return

	url = None
	params = None
	if transcode is None:
		try:
			url, params = pctl.get_url(track)
		except Exception:  # noqa: BLE001
			logging.error("Could not resolve remote audio")  # noqa: TRY400
			server.send_error(502)
			return

	if current_only and pctl.playing_object() is not track:
		server.send_error(403)
		return
	if transcode is not None or is_manifest(url) or (isinstance(url, (list, tuple)) and len(url) > 1):
		# The playback cache downloads network audio and remuxes segmented streams.
		status, path = cache.get_file(track)
		deadline = time.monotonic() + 120
		while status == 1 and time.monotonic() < deadline:
			if current_only and pctl.playing_object() is not track:
				server.send_error(403)
				return
			if cache.error == track:
				status = 2
				break
			path = cache.get_local_instant(track)
			if path:
				status = 0
				break
			time.sleep(0.1)
		if current_only and pctl.playing_object() is not track:
			server.send_error(403)
			return
		if status == 0 and path:
			send_cached_audio(path)
		else:
			server.send_error(503 if status == 1 else 502)
		return
	if isinstance(url, (list, tuple)) and len(url) == 1:
		url = url[0]

	if not isinstance(url, str) or not url.startswith(("http://", "https://")):
		server.send_error(502)
		return

	headers = {"Accept-Encoding": "identity"}
	if server.headers.get("Range"):
		headers["Range"] = server.headers["Range"]
	response_started = False
	try:
		with requests.get(url, params=params, headers=headers, stream=True, timeout=(5, 30)) as response:
			if current_only and pctl.playing_object() is not track:
				server.send_error(403)
				return
			if response.status_code not in (200, 206, 416):
				server.send_error(404 if response.status_code == 404 else 502)
				return
			if response.status_code == 416:
				server.send_response(416)
				if "Content-Range" in response.headers:
					server.send_header("Content-Range", response.headers["Content-Range"])
				server.send_header("Content-Length", "0")
				server.end_headers()
				return
			server.send_response(response.status_code)
			server.send_header(
				"Content-Type",
				response.headers.get("Content-Type") or audio_mime_type(track.container or track.file_ext),
			)
			for name in ("Content-Length", "Content-Range", "Accept-Ranges", "Content-Encoding"):
				if name in response.headers:
					server.send_header(name, response.headers[name])
			server.send_header("Connection", "close")
			server.end_headers()
			server.close_connection = True
			response_started = True
			for chunk in response.raw.stream(65536, decode_content=False):
				server.wfile.write(chunk)
	except (BrokenPipeError, ConnectionResetError):
		pass
	except (requests.RequestException, Urllib3HTTPError, OSError):
		logging.error("Could not stream remote audio")  # noqa: TRY400
		if not response_started:
			server.send_error(502)
		server.close_connection = True


def webserve(
	pctl: PlayerCtl,
	prefs: Prefs,
	gui: GuiVar,
	album_art_gen: AlbumArt,
	install_directory: str,
	strings: Strings,
	tauon: Tauon,
) -> int | None:
	if prefs.enable_web is False:
		return 0

	gui.web_running = True

	class Server(BaseHTTPRequestHandler):
		def log_message(self, format: str, *args) -> None:
			logging.info(format % args)

		def send_file(self, path: str, mime: str) -> None:
			self.send_response(200)
			self.send_header("Content-type", mime)
			self.end_headers()

			with open(path, "rb") as f:
				self.wfile.write(f.read())

		def get_track_id(self, track: TrackClass) -> str:
			return hashlib.md5((str(track.index) + track.title + track.artist).encode()).hexdigest()

		def do_GET(self) -> None:
			path = self.path

			# logging.info(self.headers)
			# logging.info(path)

			if path == "/listenalong/":
				self.send_response(302)
				self.send_header("Location", "/listenalong")
				self.end_headers()

			elif path == "/listenalong":
				self.send_file(install_directory + "/templates/radio.html", "text/html")
			elif path == "/favicon.png":
				self.send_file(install_directory + "/assets/icon-64.png", "image/png")
			elif path == "/listenalong/play.svg":
				self.send_file(install_directory + "/templates/play.svg", "image/svg+xml")
			elif path == "/listenalong/pause.svg":
				self.send_file(install_directory + "/templates/pause.svg", "image/svg+xml")
			elif path == "/listenalong/stop.svg":
				self.send_file(install_directory + "/templates/stop.svg", "image/svg+xml")
			elif path == "/radio/radio.js":
				self.send_file(install_directory + "/templates/radio.js", "application/javascript")
			elif path == "/radio/theme.css":
				self.send_file(install_directory + "/templates/theme.css", "text/css")
			elif path == "/radio/logo-bg.png":
				self.send_file(install_directory + "/templates/logo-bg.png", "image/png")

			elif path.startswith("/llapi/audiofile/"):
				value = path[17:]
				track = pctl.playing_object()
				if not track:
					self.send_response(403)
					self.end_headers()
					return
				sid = self.get_track_id(track)
				if sid != value:
					self.send_response(403)
					self.end_headers()
					return
				if track.is_network:
					send_network_audio(track, tauon, self)
					return
				if not track.fullpath or not os.path.isfile(track.fullpath):
					self.send_response(404)
					self.end_headers()
					return
				with reading(tauon, track.fullpath):
					send_file(track.fullpath, audio_mime_type(track.file_ext), self)

			elif path == "/llapi/poll":
				self.send_response(200)
				self.send_header("Content-type", "application/json")

				ip = self.client_address[0]
				timer = tauon.listen_alongers.get(ip)
				if not timer:
					tauon.listen_alongers[ip] = Timer()
				else:
					timer.set()

				track = pctl.playing_object()
				if track is None:
					data = {"status": 0}
				else:
					data = {
						"status": pctl.playing_state,
						"id": self.get_track_id(track),
						"position": pctl.playing_time,
						"duration": track.length,
						"title": track.title,
						"artist": track.artist,
					}
				self.end_headers()
				data = json.dumps(data).encode()
				self.wfile.write(data)

			elif path.startswith("/llapi/picture/"):
				value = path[15:]
				track = pctl.playing_object()
				if not track:
					self.send_response(403)
					self.end_headers()
					return
				sid = self.get_track_id(track)
				if sid != value:
					self.send_response(403)
					self.end_headers()
					return

				try:
					base64 = album_art_gen.get_base64(track, (300, 300)).decode()
					data = {"image_data": base64}
				except Exception:
					logging.exception("No image data")
					data = {"image_data": "None"}

				lyrics = tauon.synced_to_static_lyrics.get(track)
				lyrics = html.escape(lyrics).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
				data["lyrics"] = lyrics

				data = json.dumps(data).encode()
				self.send_response(200)
				self.send_header("Content-type", "application/json")
				self.send_header("Content-length", str(len(data)))
				self.end_headers()
				self.wfile.write(data)

			else:
				self.send_response(404)
				self.end_headers()
				self.wfile.write(b"404 Not found")

	try:
		httpd = ThreadedHTTPServer(("0.0.0.0", prefs.metadata_page_port), Server)
		tauon.radio_server = httpd
		httpd.serve_forever()
		httpd.server_close()
	except OSError as e:
		if str(e) == "[Errno 98] Address already in use":
			logging.error("Not starting radio page server, is another Tauon instance already running?")  # noqa: TRY400
		else:
			logging.exception("Unknown OSError starting radio page server!")
	except Exception:
		logging.exception("Failed starting radio page server!")


def webserve2(pctl: PlayerCtl, album_art_gen: AlbumArt, tauon: Tauon) -> None:
	play_timer = Timer()
	discovery_publisher = RemoteAPIZeroconfPublisher()

	class Server(BaseHTTPRequestHandler):
		def log_message(self, format: str, *args) -> None:
			logging.info(format % args)

		def run_command(self, callback) -> None:
			self.send_response(200)
			# self.send_header("Content-type", "application/json")
			self.end_headers()
			callback()
			self.wfile.write(b"OK")

		def stream_opus_file(
			self,
			track: TrackClass,
			source_path: str | None = None,
			*,
			bitrate: int | None = None,
		) -> None:
			self.stream_transcoded_file(track, source_path, bitrate=bitrate)

		def stream_network_opus_file(self, track: TrackClass, *, bitrate: int | None = None) -> None:
			"""Transcode a remote track without waiting on the playback cache.

			That cache holds one track at a time, for the one that is playing, so
			several downloads at once would overwrite each other's slot and wait
			out the deadline having never been fetched. A download stages its own
			copy instead, which also keeps the API off the cache the player is
			using. Anything already in the cache is still used as it is.
			"""
			cached_path = tauon.cachement.get_local_instant(track)
			if cached_path:
				self.stream_opus_file(track, cached_path, bitrate=bitrate)
				return

			staged_path, needs_cache = stage_network_track(track, tauon)
			if needs_cache:
				send_network_audio(
					track,
					tauon,
					self,
					current_only=False,
					transcode=lambda source: self.stream_opus_file(track, source, bitrate=bitrate),
				)
				return
			if staged_path is None:
				self.send_error(502)
				return

			try:
				self.stream_opus_file(track, staged_path, bitrate=bitrate)
			finally:
				discard_staged_track(staged_path)

		def stream_transcoded_file(
			self,
			track: TrackClass,
			source_path: str | None = None,
			*,
			lossless: bool = False,
			bitrate: int | None = None,
		) -> None:
			if track.is_network and source_path is None:
				self.send_error(404)
				return
			if track.is_cue and track.length <= 0:
				self.send_error(422)
				return
			ffmpeg_path = tauon.get_ffmpeg()
			if ffmpeg_path is None:
				self.send_response(503)
				self.end_headers()
				self.wfile.write(b"ffmpeg unavailable")
				return

			command = [str(ffmpeg_path), "-v", "error"]
			if track.start_time:
				command.extend(["-ss", str(track.start_time)])
			source = source_path if source_path is not None else track.fullpath
			command.extend(ffmpeg_input_format(source))
			command.extend(["-i", source])
			if (track.is_cue or track.start_time) and track.length > 0:
				command.extend(["-t", str(track.length)])
			command.append("-vn")
			if lossless:
				command.extend(["-c:a", "flac", "-f", "flac", "-"])
			else:
				kbps = bitrate or OPUS_DEFAULT_BITRATE_KBPS
				command.extend(["-c:a", "libopus", "-b:a", f"{kbps}k", "-f", "ogg", "-"])

			# Tag saves wait while FFmpeg reads the file
			with reading(tauon, source):
				try:
					encoder = subprocess.Popen(
						command,
						stdin=subprocess.DEVNULL,
						stdout=subprocess.PIPE,
						stderr=subprocess.DEVNULL,
					)
				except OSError:
					logging.exception("Failed to start ffmpeg for API audio transcode")
					self.send_response(500)
					self.end_headers()
					self.wfile.write(b"Transcode start failed")
					return

				if encoder.stdout is None:
					self.send_response(500)
					self.end_headers()
					self.wfile.write(b"Transcode stream unavailable")
					return

				self.send_response(200)
				self.send_header("Content-type", "audio/flac" if lossless else "audio/ogg")
				self.send_header(
					"Content-Disposition",
					'attachment; filename="track.flac"' if lossless else 'attachment; filename="track.opus"',
				)
				self.send_header("Connection", "close")
				self.end_headers()
				self.close_connection = True

				try:
					while True:
						data = encoder.stdout.read(65536)
						if not data:
							break
						self.wfile.write(data)
				except (BrokenPipeError, ConnectionResetError):
					pass
				finally:
					encoder.stdout.close()
					if encoder.poll() is None:
						encoder.terminate()
						try:
							encoder.wait(timeout=1)
						except subprocess.TimeoutExpired:
							encoder.kill()
							encoder.wait(timeout=1)

		def toggle_album_shuffle(self) -> None:
			pctl.album_shuffle_mode ^= True
			tauon.gui.request_frame()

		def parse_trail(self, text: str) -> tuple[list[str], dict[str, str]]:
			params: dict[str, str] = {}
			both = text.split("?")
			levels = both[0].split("/")
			if len(both) > 1:
				pairs = both[1].split("&")
				for p in pairs:
					if "=" not in p:
						continue
					aa, bb = p.split("=", 1)
					params[aa] = bb

			return levels, params

		def get_track(
			self,
			track_position: int,
			playlist_index: int | None = None,
			track: TrackClass | None = None,
			album_id: int = -1,
		) -> dict[str, int | str | bool]:
			if track is None:
				if playlist_index is None:
					playlist = pctl.multi_playlist[pctl.active_playlist_playing].playlist_ids
				else:
					playlist = pctl.multi_playlist[playlist_index].playlist_ids
				track_id = playlist[track_position]
				track = pctl.get_track(track_id)

			data: dict[str, int | str | bool] = {}
			data["title"] = track.title
			data["artist"] = track.artist
			data["album"] = track.album
			data["album_artist"] = track.album_artist
			if not track.album_artist:
				data["album_artist"] = track.artist
			data["duration"] = int(track.length * 1000)
			data["id"] = track.index
			data["position"] = track_position
			data["path"] = track.fullpath
			data["album_id"] = album_id
			data["has_lyrics"] = track.lyrics != ""
			data["track_number"] = str(track.track_number).lstrip("0")
			data["can_download"] = not track.is_cue or track.length > 0

			return data

		def do_GET(self) -> None:
			path = self.path
			# logging.info(self.headers)
			if tauon.remote_limited and not tauon.chrome_mode:
				self.send_response(404)
				self.end_headers()
				self.wfile.write(b"404 Not found")
				return
			if tauon.remote_limited and (
				not path.startswith("/api1/pic/medium/")
				and not path.startswith("/api1/file/")
				and not path.startswith("/api1/fileopus")
				and not path.startswith("/api1/cast/")
			):
				self.send_response(404)
				self.end_headers()
				self.wfile.write(b"404 Not found")
				return

			if path.startswith("/api1/pic/small/"):
				value = path[16:]
				if value.isdigit() and int(value) in pctl.master_library:
					track = pctl.get_track(int(value))
					raw = album_art_gen.save_thumb(track, (75, 75), "")
					if raw:
						self.send_response(200)
						self.send_header("Content-type", "image/jpg")
						self.end_headers()
						self.wfile.write(raw.read())
					else:
						self.send_response(404)
						self.end_headers()
						self.wfile.write(b"No image found")

				else:
					self.send_response(404)
					self.end_headers()
					self.wfile.write(b"Invalid parameter")

			elif path.startswith("/api1/pic/medium/"):
				value = path[17:]
				logging.info(value)
				if value.isdigit() and int(value) in pctl.master_library:
					track = pctl.get_track(int(value))
					raw = album_art_gen.save_thumb(track, (1000, 1000), "")
					if raw:
						self.send_response(200)
						self.send_header("Content-type", "image/jpg")
						self.end_headers()
						self.wfile.write(raw.read())
					else:
						self.send_response(404)
						self.end_headers()
						self.wfile.write(b"No image found")

				else:
					self.send_response(404)
					self.end_headers()
					self.wfile.write(b"Invalid parameter")

			elif path.startswith("/api1/lyrics/"):
				value = path[13:]
				if value.isdigit() and int(value) in pctl.master_library:
					track = pctl.get_track(int(value))
					data = {}
					data["track_id"] = track.index
					data["lyrics_text"] = track.lyrics

					self.send_response(200)
					self.send_header("Content-type", "application/json")
					self.end_headers()
					data = json.dumps(data).encode()
					self.wfile.write(data)
				else:
					self.send_response(404)
					self.end_headers()
					self.wfile.write(b"Invalid parameter")

			# elif path.startswith("/api1/stream/"):
			# param = path[13:]
			#
			# if param.isdigit() and int(param) in pctl.master_library:
			# 	track = pctl.master_library[int(param)]
			# 	mime = "audio/mpeg"
			# 	#mime = "audio/ogg"
			# 	self.send_response(200)
			# 	self.send_header("Content-type", mime)
			# 	self.end_headers()
			#
			# 	cmd = ["ffmpeg", "-i", track.fullpath, "-c:a", "libopus", "-f", "ogg", "-"]
			# 	#cmd = ["ffmpeg", "-i", track.fullpath, "-c:a", "libvorbis", "-f", "ogg", "-"]
			# 	#cmd = ["ffmpeg", "-i", track.fullpath, "-c:a", "libmp3lame", "-f", "mp3", "-"]
			# 	encoder = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
			# 	while True:
			# 		data = encoder.stdout.read(1024)
			# 		if data:
			# 			self.wfile.write(data)
			elif path.startswith("/api1/playinghit/"):
				param = path[17:]
				if param.isdigit() and int(param) in pctl.master_library:
					t = play_timer.hit()
					if 0 < t < 5:
						tauon.star_store.add(int(param), t)

				self.send_response(200)
				self.send_header("Content-type", "text/plain")
				self.end_headers()
				self.wfile.write(b"OK")

			elif path.startswith("/api1/cast/"):
				param = path[11:]
				chrome = tauon.chrome
				cache = chrome.audio_cache if chrome else None
				cast_file = cache.get(int(param)) if cache and param.isdigit() else None
				if cast_file and cast_file.is_file():
					play_timer.hit()
					send_file(str(cast_file), "audio/flac", self)
				else:
					self.send_response(404)
					self.end_headers()
					self.wfile.write(b"Cast file unavailable")

			elif path.startswith("/api1/file/"):
				param = path[11:]

				# logging.info(self.headers)
				play_timer.hit()

				if param.isdigit() and int(param) in pctl.master_library:
					track = pctl.master_library[int(param)]
					if track.is_network:
						transcode = (
							(lambda path: self.stream_transcoded_file(track, path, lossless=True))
							if track.is_cue
							else None
						)
						send_network_audio(track, tauon, self, current_only=False, transcode=transcode)
					elif not track.fullpath or not os.path.isfile(track.fullpath):
						self.send_response(404)
						self.end_headers()
						self.wfile.write(b"File unavailable")
					elif track.is_cue:
						self.stream_transcoded_file(track, lossless=True)
					else:
						with reading(tauon, track.fullpath):
							send_file(track.fullpath, audio_mime_type(track.file_ext), self)
				else:
					self.send_response(404)
					self.end_headers()
					self.wfile.write(b"Invalid parameter")

			elif path.startswith("/api1/fileopus/"):
				levels, params = self.parse_trail(path)
				param = levels[3] if len(levels) == 4 else ""
				bitrate = parse_opus_bitrate(params.get("bitrate"))

				play_timer.hit()

				if param.isdigit() and int(param) in pctl.master_library:
					track = pctl.master_library[int(param)]
					if track.is_network:
						self.stream_network_opus_file(track, bitrate=bitrate)
					elif not track.fullpath or not os.path.isfile(track.fullpath):
						self.send_response(404)
						self.end_headers()
						self.wfile.write(b"File unavailable")
					else:
						self.stream_opus_file(track, bitrate=bitrate)
				else:
					self.send_response(404)
					self.end_headers()
					self.wfile.write(b"Invalid parameter")

			elif path.startswith("/api1/start/"):
				levels, _params = self.parse_trail(path)
				if len(levels) == 5:
					playlist = levels[3]
					position = levels[4]
					if playlist.isdigit() and position.isdigit():
						position = int(position)
						playlist = int(playlist)
						pl = tauon.id_to_pl(int(playlist))
						if pl is not None and pl < len(pctl.multi_playlist):
							playlist = pctl.multi_playlist[pl].playlist_ids
							if position < len(playlist):
								tauon.switch_playlist(pl, cycle=False, quiet=True)
								pctl.jump(playlist[position], position)

				self.send_response(200)
				self.send_header("Content-type", "text/plain")
				self.end_headers()
				self.wfile.write(b"OK")

			elif path == "/api1/play":
				self.run_command(tauon.pctl.play)
			elif path == "/api1/pause":
				self.run_command(tauon.pctl.pause_only)
			elif path == "/api1/stop":
				self.run_command(tauon.pctl.stop)
			elif path == "/api1/next":
				self.run_command(tauon.pctl.advance)
			elif path == "/api1/back":
				self.run_command(tauon.pctl.back)
			elif path == "/api1/shuffle":
				self.run_command(tauon.toggle_random)
			elif path == "/api1/album-shuffle":
				self.run_command(self.toggle_album_shuffle)
			elif path == "/api1/repeat":
				self.run_command(tauon.toggle_repeat)
			elif path == "/api1/auto-stop":
				if tauon.pctl.stop_mode == StopMode.OFF:
					tauon.pctl.stop_mode = StopMode.TRACK
				else:
					tauon.pctl.stop_mode = StopMode.OFF
				tauon.gui.request_frame()
			elif path == "/api1/version":
				data = {"version": 1}
				self.send_response(200)
				self.send_header("Content-type", "application/json")
				self.end_headers()
				data = json.dumps(data).encode()
				self.wfile.write(data)

			elif path == "/api1/playlists":
				l = []
				for item in pctl.multi_playlist:
					p = {}
					p["name"] = item.title
					p["id"] = str(item.uuid_int)
					p["count"] = len(item.playlist_ids)
					l.append(p)
				data = {"playlists": l}
				self.send_response(200)
				self.send_header("Content-type", "application/json")
				self.end_headers()
				data = json.dumps(data).encode()
				self.wfile.write(data)

			elif path.startswith("/api1/albumtracks/"):
				# Get tracks that appear in an album /albumtracks/plid/albumid
				levels, _params = self.parse_trail(path)
				l = []
				if len(levels) == 5 and levels[3].isdigit() and levels[4].isdigit():
					pl = tauon.id_to_pl(int(levels[3]))
					if pl is not None:
						_playing, album, _select = tauon.get_album_info(int(levels[4]), pl)
						# logging.info(album)
						for p in album:
							l.append(self.get_track(p, pl, album_id=int(levels[4])))

				data = {"tracks": l}
				self.send_response(200)
				self.send_header("Content-type", "application/json")
				self.end_headers()
				data = json.dumps(data).encode()
				self.wfile.write(data)

			elif path.startswith("/api1/trackposition/"):
				# get track /trackposition/plid/playlistposition
				levels, _params = self.parse_trail(path)
				if len(levels) == 5 and levels[3].isdigit() and levels[4].isdigit():
					pl = tauon.id_to_pl(int(levels[3]))
					if pl is not None:
						data = self.get_track(int(levels[4]), pl)

						playlist = pctl.multi_playlist[pl].playlist_ids
						p = int(levels[4])
						if p < len(playlist):
							track = pctl.get_track(playlist[p])
							while True:
								if p < 0 or pctl.get_track(playlist[p]).parent_folder_path != track.parent_folder_path:
									p += 1
									break
								p -= 1
							data["album_id"] = p

							self.send_response(200)
							self.send_header("Content-type", "application/json")
							self.end_headers()
							data = json.dumps(data).encode()
							self.wfile.write(data)
						else:
							self.send_response(404)
							self.send_header("Content-type", "text/plain")
							self.end_headers()
							self.wfile.write(b"404 invalid track position")
					else:
						self.send_response(404)
						self.send_header("Content-type", "text/plain")
						self.end_headers()
						self.wfile.write(b"404 playlist not found")
				else:
					self.send_response(404)
					self.send_header("Content-type", "text/plain")
					self.end_headers()
					self.wfile.write(b"404 invalid track")

			elif path.startswith("/api1/setvolume/"):
				key = path[16:]
				if key.isdigit() and not tauon.prefs.volume_locked:
					volume = int(key)
					volume = max(volume, 0)
					volume = min(volume, 100)
					pctl.player_volume = volume
					pctl.set_volume()

				self.send_response(200)
				self.send_header("Content-type", "text/plain")
				self.end_headers()
				self.wfile.write(b"OK")

			elif path.startswith("/api1/setvolumerel/"):
				key = path[19:]
				if key.lstrip("-").isdigit() and key.count("-") < 2 and not tauon.prefs.volume_locked:
					volume = pctl.player_volume + int(key)
					volume = max(volume, 0)
					volume = min(volume, 100)
					pctl.player_volume = volume
					pctl.set_volume()

				self.send_response(200)
				self.send_header("Content-type", "text/plain")
				self.end_headers()
				self.wfile.write(b"OK")

			elif path.startswith("/api1/seek1k/"):
				key = path[13:]
				if key.isdigit():
					pctl.seek_decimal(int(key) / 1000)

				self.send_response(200)
				self.send_header("Content-type", "text/plain")
				self.end_headers()
				self.wfile.write(b"OK")

			elif path.startswith("/api1/seek/"):
				key = path[11:]
				if key.isdigit():
					pctl.seek_time(int(key) / 1000)

				self.send_response(200)
				self.send_header("Content-type", "text/plain")
				self.end_headers()
				self.wfile.write(b"OK")

			elif path.startswith("/api1/tracklist/"):
				# Return all tracks in a playlist /tracklist/plid
				key = path[16:]
				l = []
				if key.isdigit():
					pl = tauon.id_to_pl(int(key))
					if pl is not None and pl < len(pctl.multi_playlist):
						playlist = pctl.multi_playlist[pl].playlist_ids
						parent = ""
						album_id = 0
						for i, id in enumerate(playlist):
							tr = pctl.get_track(id)
							if i == 0:
								parent = tr.parent_folder_path
							elif parent != tr.parent_folder_path:
								parent = tr.parent_folder_path
								album_id = i

							l.append(self.get_track(i, pl, album_id=album_id))

				data = {"tracks": l}
				self.send_response(200)
				self.send_header("Content-type", "application/json")
				self.end_headers()
				data = json.dumps(data).encode()
				self.wfile.write(data)

			elif path.startswith("/api1/albums/"):
				# Returns lists of tracks that are start of albums /albums/plid
				key = path[13:]
				l = []
				if key.isdigit():
					pl = tauon.id_to_pl(int(key))
					if pl is not None:
						dex = tauon.reload_albums(True, pl)
						# logging.info(dex)
						for a in dex:
							l.append(self.get_track(a, pl, album_id=a))

				data = {"albums": l}
				self.send_response(200)
				self.send_header("Content-type", "application/json")
				self.end_headers()
				data = json.dumps(data).encode()
				self.wfile.write(data)

			elif path == "/api1/status":
				self.send_response(200)
				self.send_header("Content-type", "application/json")
				self.end_headers()
				data = {
					"status": "stopped",
					"inc": pctl.db_inc,
					"shuffle": pctl.random_mode is True,
					"album_shuffle": pctl.album_shuffle_mode is True,
					"repeat": pctl.repeat_mode is True,
					"progress": 0,
					"auto_stop": tauon.pctl.stop_mode != StopMode.OFF,
					"volume": pctl.output_volume,
					"playlist": str(tauon.get_playing_playlist_id()),
					"playlist_length": len(pctl.multi_playlist[pctl.active_playlist_playing].playlist_ids),
				}
				if pctl.playing_state == PlayingState.PLAYING:
					data["status"] = "playing"
				if pctl.playing_state == PlayingState.PAUSED:
					data["status"] = "paused"
				track = pctl.playing_object()
				if track:
					data["id"] = track.index
					data["title"] = track.title
					data["artist"] = track.artist
					data["album"] = track.album
					data["progress"] = round(pctl.playing_time * 1000)
					data["track"] = self.get_track(0, 0, track)

				p = pctl.playlist_playing_position
				data["position"] = p
				data["album_id"] = 0
				playlist = pctl.playing_playlist()

				if track is not None and p < len(playlist):
					while True:
						if p < 0 or pctl.get_track(playlist[p]).parent_folder_path != track.parent_folder_path:
							p += 1
							break
						p -= 1
					data["album_id"] = p

				data = json.dumps(data).encode()
				self.wfile.write(data)

			else:
				self.send_response(404)
				self.end_headers()
				self.wfile.write(b"404 Not found")
			tauon.wake()

	try:
		logging.info("Starting remote control server")
		httpd = ThreadedHTTPServer(("0.0.0.0", REMOTE_API_PORT), Server)
		discovery_publisher.start()
		httpd.serve_forever()
		httpd.server_close()
	except OSError as e:
		if str(e) == "[Errno 98] Address already in use":
			logging.error("Not starting web api server, is another Tauon instance already running?")  # noqa: TRY400
		else:
			logging.exception("Unknown OSError starting web api server!")
	except Exception:
		logging.exception("Failed starting web api server!")
	finally:
		discovery_publisher.stop()


def remote_command_handler(tauon: Tauon) -> Callable[[str, str | None], bool]:
	"""Handler for commands the native launcher forwards from other invocations"""

	def reload_theme() -> None:
		tauon.gui.reload_theme = True
		tauon.gui.request_frame()

	commands: dict[str, Callable[[], object]] = {
		"raise": tauon.request_raise,
		"reloadtheme": reload_theme,
		"playpause": tauon.pctl.play_pause,
		"play": tauon.pctl.play,
		"pause": tauon.pctl.pause_only,
		"stop": tauon.pctl.stop,
		"next": tauon.pctl.advance,
		"previous": tauon.pctl.back,
		"shuffle": tauon.toggle_random,
		"randomalbum": tauon.random_album,
		"togglerandomalbums": tauon.toggle_album_random,
		"repeat": tauon.toggle_repeat,
	}

	def handle(command: str, argument: str | None) -> bool:
		logging.info(f"Remote command: {command}")
		if command == "open" and argument:
			tauon.open_uri(argument)
		elif command in commands and argument is None:
			commands[command]()
		else:
			logging.warning(f"Ignoring unknown remote command: {command}")
			return False
		tauon.wake()
		return True

	return handle


def authserve(tauon: Tauon) -> None:
	class Server(BaseHTTPRequestHandler):
		def log_message(self, format: str, *args) -> None:
			logging.info(format % args)

		def do_GET(self) -> None:
			path = self.path
			# if path.startswith("/tidalredir"):
			# 	self.send_response(200)
			# 	self.send_header("Content-type", "text/plain")
			# 	self.end_headers()
			#
			# 	tauon.tidal.login2(path)
			# 	self.wfile.write(b"You can close this now and return to Tauon Music Box")

			self.send_response(400)
			self.end_headers()

	httpd = HTTPServer(("127.0.0.1", 7811), Server)
	httpd.serve_forever()
	httpd.server_close()


def stream_proxy(tauon: Tauon) -> None:
	class Server(BaseHTTPRequestHandler):
		def log_message(self, format: str, *args: Any) -> None:
			logging.info(format % args)

		def do_GET(self) -> None:
			self.send_response(200)
			self.send_header("Content-type", "audio/ogg")
			self.end_headers()

			position = 0
			tauon.vb.reset()

			while True:
				if not tauon.stream_proxy.download_running:
					return

				while position < tauon.stream_proxy.c:
					if position not in tauon.stream_proxy.chunks:
						logging.info("The buffer was deleted too soon!")
						return

					self.wfile.write(tauon.stream_proxy.chunks[position])

					if tauon.prefs.backend == Backend.PHAZOR:
						tauon.vb.input(tauon.stream_proxy.chunks[position])

					position += 1

				time.sleep(0.01)

	httpd = HTTPServer(("127.0.0.1", 7812), Server)
	httpd.serve_forever()
	httpd.server_close()
