"""Tauon Music Box - Phazor audio backend module"""

# Copyright © 2020, Taiko2k captain(dot)gxj(at)gmail.com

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

import ctypes
import logging
import sys
from http import HTTPStatus

if sys.platform == "win32":
	from ctypes import WINFUNCTYPE
import hashlib
import importlib.machinery
import math
import os.path
import re
import shutil
import subprocess
import sysconfig
import tempfile
import threading
import time
from contextlib import suppress
from ctypes import CFUNCTYPE, POINTER, c_char, c_char_p, c_int, c_void_p, cast
from pathlib import Path
from typing import TYPE_CHECKING

import requests
from requests.models import PreparedRequest

import tauon as tauon_package
from tauon.t_modules.t_enums import PlayerState, PlayingState
from tauon.t_modules.t_extra import Timer, describe_error, describe_http_status, ffmpeg_input_format, is_cdda_image, shooter, tmp_cache_dir
from tauon.t_modules.t_replaygain import replaygain_multiplier
from tauon.t_modules.t_tagsave import OpenFiles
from tauon.t_modules.t_tidal import is_manifest

if TYPE_CHECKING:
	from ctypes import CDLL

	from tauon.t_modules.t_main import GuiVar, PlayerCtl, Tauon, TrackClass
	from tauon.t_modules.t_prefs import Prefs
	from tauon.t_modules.t_waveform import WaveformStream

# Containers that can be handed to the device as raw DSD instead of being
# decoded to PCM. Only checked when the direct DSD preference is on.
DSD_FORMATS = {"dsf", "dff"}

# PHAzOR pcm_speaker order, shared with get_channel_status()
PCM_SPEAKER_NAMES = ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR", "RC")
PCM_MONO = 10
PCM_LFE = 3


def pcm_mask(*speakers: str) -> int:
	return sum(1 << PCM_SPEAKER_NAMES.index(s) for s in speakers)


# Segments in the level meter; a peak of 1.0 lights all of them
LEVEL_METER_SEGMENTS = 12

# Following the backend's position (see track() in player4): share of the gap
# closed per tick, the most moved per tick, the gap treated as a jump, and how
# long a jump is given to show up in the output before the clock takes it
SYNC_GAIN = 0.15
SYNC_STEP = 0.02
SYNC_SNAP = 0.3
SYNC_SETTLE = 0.6


class ClockFollow:
	"""Keeps the player's wall-clock time on the backend's position.

	Small differences are eased out over a few ticks. A large one is usually a
	seek that hasn't reached the output yet, so it gets a moment to show up
	before the clock jumps to it.
	"""

	def __init__(self) -> None:
		self.off = False
		self.timer = Timer()

	def step(self, clock: float, target: float | None) -> float:
		"""The clock after one tick toward target (None: nothing to follow)."""
		if target is None or target < 0:
			return clock
		error = target - clock
		if abs(error) < SYNC_SNAP:
			self.off = False
			return clock + max(-SYNC_STEP, min(SYNC_STEP, error * SYNC_GAIN))
		if not self.off:
			self.off = True
			self.timer.set()
		elif self.timer.get() > SYNC_SETTLE:
			self.off = False
			return target
		return clock


def meter_level(peak: float) -> float:
	"""Scale a PHAzOR peak to meter segments.

	The meter holds its highest reading and decays it slowly, so a single
	non-finite or out of range peak would leave a channel lit until restart.
	"""
	if not math.isfinite(peak):
		return 0.0
	return min(abs(peak), 1.0) * LEVEL_METER_SEGMENTS


def metadata_extent(buf: bytes | bytearray) -> tuple[int, bool]:
	"""How far an ID3v2 tag and FLAC metadata at the start of buf are known to
	reach, and whether that is where they end."""
	pos = 0
	if buf[:3] == b"ID3":
		if len(buf) < 10:
			return len(buf), False
		size = (buf[6] & 0x7F) << 21 | (buf[7] & 0x7F) << 14 | (buf[8] & 0x7F) << 7 | (buf[9] & 0x7F)
		pos = 10 + size + (10 if buf[5] & 0x10 else 0)
	if len(buf) < pos + 4:
		return pos, False
	if buf[pos:pos + 4] != b"fLaC":
		return pos, True
	pos += 4
	while True:
		if len(buf) < pos + 4:
			return pos, False
		last = buf[pos] & 0x80
		pos += 4 + int.from_bytes(buf[pos + 1:pos + 4], "big")
		if last:
			return pos, True


def audio_data_offset(buf: bytes | bytearray) -> int | None:
	"""Where audio frames start, past an ID3v2 tag and FLAC metadata (cover
	art can be megabytes). None if buf is too short to tell, 0 if unknown."""
	pos, complete = metadata_extent(buf)
	return pos if complete else None


# FFmpeg's standard layouts that PHAzOR can place, by FFmpeg name. FFmpeg is
# limited to these and downmixes anything else to the closest one. phazor.c's
# ffmpeg_layout_kept() lists the same names.
PCM_LAYOUTS = {
	"stereo": pcm_mask("FL", "FR"),
	"2.1": pcm_mask("FL", "FR", "LFE"),
	"3.0": pcm_mask("FL", "FR", "FC"),
	"3.0(back)": pcm_mask("FL", "FR", "RC"),
	"4.0": pcm_mask("FL", "FR", "FC", "RC"),
	"quad": pcm_mask("FL", "FR", "RL", "RR"),
	"quad(side)": pcm_mask("FL", "FR", "SL", "SR"),
	"3.1": pcm_mask("FL", "FR", "FC", "LFE"),
	"5.0": pcm_mask("FL", "FR", "FC", "RL", "RR"),
	"5.0(side)": pcm_mask("FL", "FR", "FC", "SL", "SR"),
	"4.1": pcm_mask("FL", "FR", "FC", "LFE", "RC"),
	"5.1": pcm_mask("FL", "FR", "FC", "LFE", "RL", "RR"),
	"5.1(side)": pcm_mask("FL", "FR", "FC", "LFE", "SL", "SR"),
	"6.0": pcm_mask("FL", "FR", "FC", "RC", "SL", "SR"),
	"hexagonal": pcm_mask("FL", "FR", "FC", "RL", "RR", "RC"),
	"6.1": pcm_mask("FL", "FR", "FC", "LFE", "RC", "SL", "SR"),
	"6.1(back)": pcm_mask("FL", "FR", "FC", "LFE", "RL", "RR", "RC"),
	"7.0": pcm_mask("FL", "FR", "FC", "RL", "RR", "SL", "SR"),
	"7.1": pcm_mask("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"),
	"octagonal": pcm_mask("FL", "FR", "FC", "RL", "RR", "RC", "SL", "SR"),
}
PCM_LAYOUT_NAMES = {mask: name for name, mask in PCM_LAYOUTS.items()}
FFMPEG_LAYOUT_FILTER = "aformat=channel_layouts=" + "|".join(["mono", *PCM_LAYOUTS])


class FFRun:
	def __init__(self, tauon: Tauon) -> None:
		self.tauon: Tauon = tauon
		self.decoder = None

	def close(self) -> None:
		if self.decoder:
			self.decoder.terminate()
			if self.decoder.stdin:
				logging.debug("Closing STDIN in FFrun")
				self.decoder.stdin.close()
			if self.decoder.stdout:
				logging.debug("Closing STDOUT in FFrun")
				self.decoder.stdout.close()
			if self.decoder.stderr:
				logging.debug("Closing STDERR in FFrun")
				self.decoder.stderr.close()
			self.decoder.wait()  # Ensure the process fully terminates
		self.decoder = None

	def start(self, uri: bytes, start_ms: int, samplerate: int) -> int:
		self.close()
		ffmpeg_path = self.tauon.get_ffmpeg()
		if ffmpeg_path is None:
			self.tauon.test_ffmpeg()
			return 1
		path = str(ffmpeg_path)
		cmd = [path, "-hide_banner", "-nostats", "-loglevel", "info"]
		if uri.endswith(b".mpd"):
			# A local DASH manifest whose segments are on the web, as TIDAL's hi-res is
			cmd += ["-protocol_whitelist", "file,http,https,tcp,tls,crypto"]
		if start_ms > 0:
			cmd += ["-ss", f"{start_ms}ms"]
		# float32 out: PHAzOR's mixing buffers are float, so this avoids a quantisation
		# step and keeps sources deeper than 16 bit (DSD, 24 bit FLAC, hi-res ALAC) intact.
		# WAV carries the channel layout FFmpeg settles on.
		cmd += ffmpeg_input_format(uri.decode())
		cmd += [
			"-i", uri.decode(), "-vn", "-sn", "-dn", "-af", FFMPEG_LAYOUT_FILTER,
			"-acodec", "pcm_f32le", "-f", "wav"]
		# 0 keeps the source's rate, when PHAzOR is avoiding resampling
		if samplerate > 0:
			cmd += ["-ar", f"{samplerate}"]
		cmd += ["-"]
		startupinfo = None
		if sys.platform == "win32":
			startupinfo = subprocess.STARTUPINFO()
			startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
		try:
			self.decoder = subprocess.Popen(
				cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, startupinfo=startupinfo)
		except Exception:
			logging.exception("Failed to start FFmpeg")
			return 1
		threading.Thread(target=self.watch_log, args=(self.decoder,), daemon=True).start()
		# A stream handed to FFmpeg stops feeding the waveform tee
		try:
			self.tauon.waveforms.stream_handed_off(uri.decode())
		except Exception:
			logging.exception("Waveform: stream handoff failed")
		return 0

	@staticmethod
	def parse_stream(details: str) -> tuple[str, str, int, int, bool]:
		"""Codec, layout, rate, bit depth and float from an FFmpeg stream description.

		For example "flac, 44100 Hz, 5.1, s32 (24 bit)". The depth is 0 where it
		says nothing about the source, as with the float output of a lossy decoder.
		"""
		parts = [p.strip() for p in details.split(",")]
		codec = parts[0].split(" ")[0]
		hz = next((i for i, p in enumerate(parts) if p.endswith(" Hz")), None)
		if hz is None:
			return codec, "", 0, 0, False
		rate = int(parts[hz][:-3]) if parts[hz][:-3].isdigit() else 0
		layout = parts[hz + 1] if hz + 1 < len(parts) else ""
		sample_format = parts[hz + 2] if hz + 2 < len(parts) else ""
		bits = 0
		is_float = False
		match = re.search(r"\((\d+) bit\)", sample_format)
		name = sample_format.split(" ")[0].rstrip("p")
		if codec.startswith("dsd"):
			bits = 1
		elif match:
			bits = int(match.group(1))
		elif re.fullmatch(r"[su]\d+", name):
			bits = int(name[1:])
		elif name in ("flt", "dbl") and (codec.startswith("pcm_") or codec == "wavpack"):
			bits = 32 if name == "flt" else 64
			is_float = True
		return codec, layout, rate, bits, is_float

	def watch_log(self, decoder: subprocess.Popen) -> None:
		"""Report the source's format from FFmpeg's log, and keep draining it"""
		inputs: dict[int, tuple[str, str, int, int, bool]] = {}
		mapping = False
		reported = False
		try:
			for raw in decoder.stderr:
				if reported:
					continue
				line = raw.decode(errors="replace").strip()
				if line.startswith("Stream mapping:"):
					mapping = True
					continue
				if not mapping:
					# Stream #0:1(eng): Audio: truehd, 48000 Hz, 7.1, s32 (24 bit)
					match = re.match(r"Stream #0:(\d+)[^:]*: Audio: (.*)", line)
					if match:
						inputs[int(match.group(1))] = self.parse_stream(match.group(2))
					continue
				match = re.match(r"Stream #0:(\d+) -> #0:0", line)
				if match and int(match.group(1)) in inputs and self.decoder is decoder:
					codec, layout, rate, bits, is_float = inputs[int(match.group(1))]
					self.tauon.aud.set_source_format(codec.encode(), layout.encode(), rate, bits, int(is_float))
					reported = True
		except (OSError, ValueError):
			pass

	def read(self, buffer: int, maximum: int) -> int:
		if self.decoder:
			data = self.decoder.stdout.read(maximum)
			p = cast(buffer, POINTER(c_char * maximum))
			p.contents.value = data
			return len(data)
		return 0


class StreamFeeder:
	"""Feeds network audio data into the PHAzOR in-memory stream buffer.

	Implements the producer half of phazor's network byte stream. Polls the
	library for the wanted byte offset, performs HTTP range requests and
	pushes data in as it becomes available. When the decoder seeks outside
	the buffered window, phazor requests a new offset and the feeder
	responds with a new range request.
	"""

	def __init__(self, tauon: Tauon, aud: CDLL) -> None:
		self.tauon = tauon
		self.pctl = tauon.pctl
		self.aud = aud
		self.session = requests.Session()
		self.enabled = True
		self.speed = 0.0  # measured download rate in bytes/sec, 0 when not downloading
		# A stream that has started rides out connection trouble for this long, as
		# there may be minutes of it buffered. One that hasn't gives up after
		# start_attempts, so the player can fall back or report it promptly.
		self.retry_window = 30.0
		self.start_attempts = 3
		self.retry_pause = 0.25  # grows with each failed try, up to 1 s
		# Whether the last stream given up on failed for lack of a connection,
		# rather than something about the stream itself
		self.last_failure_transient = False
		# The response the feeder is blocked reading, for the watchdog to abandon
		# when the player moves on: (response, generation, offset, since)
		self._read_lock = threading.Lock()
		self._reading: tuple[requests.Response, int, int, float] | None = None
		self._interrupted = False
		# Set while a read may be blocked, so the watchdog only wakes then
		self._read_active = threading.Event()
		# Whether the next track given to PHAzOR is a network stream, and a wake
		# for the feeder, which otherwise waits idle while no stream is open
		self._net_expected = False
		self._net_wake = threading.Event()
		# Absent on PHAzOR builds that don't take the download rate
		self._set_rate = getattr(aud, "net_set_rate", None)
		self._speed_bytes = 0
		self._speed_t0 = time.monotonic()
		# Pending request to also save a fully-streamed track to either
		# - the disk cache
		# - tee requests (e.g. piping to the waveform generation)
		# matched to the next opened stream by URL
		self._request_lock = threading.Lock()
		self._cache_request: tuple[TrackClass, str] | None = None
		self._sink_request: tuple[str, WaveformStream] | None = None
		# Prefetch of the upcoming track's start, so skipping to it plays at once
		self.prefetch_seconds = 10  # audio to fetch
		self.prefetch_trigger_ahead = 10.0  # current track buffered this far ahead first
		self.prefetch_fallback_bytes = 3 * 1000 * 1000  # when the bitrate is unknown
		self.prefetch_max_bytes = 32 * 1000 * 1000
		self.prefetch_max_age = 20 * 60  # signed stream URLs may expire
		self._prefetch_session = requests.Session()  # separate from the main loop's
		self._prefetch_lock = threading.Lock()
		self._prefetch_target: TrackClass | None = None  # track to prefetch
		self._prefetch_url: str | None = None  # url of the held prefetch data
		self._prefetch_data: bytes = b""
		self._prefetch_size: int = -1  # full file size if known
		self._prefetch_time = 0.0
		self._prefetch_done: bool = False
		self._prefetching: bool = False
		# (generation, bytes fed, size) of the stream last fed, for current_audio_buffered()
		self.fed_state: tuple[int, int, int] = (-1, 0, -1)
		# Claimed prefetch (url, data, size, title) waiting for its stream to open
		self._inject: tuple[str, bytes, int, str] | None = None
		try:
			aud.net_generation.restype = ctypes.c_int
			aud.net_get_url.restype = ctypes.c_char_p
			aud.net_want.restype = ctypes.c_longlong
			aud.net_want.argtypes = (ctypes.c_int,)
			aud.net_feed.restype = ctypes.c_int
			aud.net_feed.argtypes = (ctypes.c_int, ctypes.c_longlong, ctypes.c_char_p, ctypes.c_int)
			aud.net_set_size.restype = None
			aud.net_set_size.argtypes = (ctypes.c_int, ctypes.c_longlong)
			aud.net_eof.restype = None
			aud.net_eof.argtypes = (ctypes.c_int,)
			aud.net_fail.restype = None
			aud.net_fail.argtypes = (ctypes.c_int,)
			aud.net_set_seekable.restype = None
			aud.net_set_seekable.argtypes = (ctypes.c_int, ctypes.c_int)
			aud.set_load_net.restype = None
			aud.set_load_net.argtypes = (ctypes.c_int,)
			if hasattr(aud, "net_set_rate"):
				aud.net_set_rate.restype = None
				aud.net_set_rate.argtypes = (ctypes.c_int, ctypes.c_longlong)
		except AttributeError:
			logging.warning("This PHAzOR build does not support network streaming")
			self.enabled = False
			return
		shoot = threading.Thread(target=self._run)
		shoot.daemon = True
		shoot.start()
		watch = threading.Thread(target=self._watch, daemon=True)
		watch.start()

	# A read blocked this long, while the player wants something else, is abandoned
	READ_ABANDON_S = 0.3
	# Size of the first request after a seek
	PROBE_BYTES = 65536
	# Most left of a probe that's read to keep its connection, rather than closing it
	REUSE_DRAIN_MAX = 65536

	def _watch(self) -> None:
		"""Abandon a blocked read once the player has moved on.

		On a stalled connection a read only returns at the read timeout, so a
		skip or a seek would otherwise wait that long for its data.
		"""
		aud = self.aud
		# Never set: an Event wait, unlike time.sleep, isn't swapped out by tests that patch it
		tick = threading.Event()
		while True:
			self._read_active.wait()
			tick.wait(0.1)
			try:
				with self._read_lock:
					reading = self._reading
					if reading is None:
						# Cleared under the lock, so a read starting now still sets it
						self._read_active.clear()
						continue
				resp, gen, offset, since = reading
				if time.monotonic() - since < self.READ_ABANDON_S:
					continue
				g = aud.net_generation()
				# A new stream, or a seek outside what's buffered
				moved = g != gen or aud.net_want(gen) not in (offset, -1)
				if not moved:
					continue
				with self._read_lock:
					if self._reading is not reading:
						continue
					self._interrupted = True
				logging.debug(f"Stream: abandoning a blocked read at byte {offset}")
				shutdown = getattr(resp.raw, "shutdown", None)
				if shutdown is not None:
					shutdown()
				else:
					resp.close()
			except Exception:
				logging.exception("Stream watchdog error")

	def expect_net(self, net: bool) -> None:
		"""Note whether the next track given to PHAzOR is a network stream."""
		self._net_expected = net
		if net:
			self._net_wake.set()

	def _read_some(self, resp: requests.Response, gen: int, offset: int, n: int) -> bytes:
		"""Read what has arrived of the body, up to n bytes, without waiting for all n."""
		with self._read_lock:
			self._reading = (resp, gen, offset, time.monotonic())
			self._interrupted = False
			self._read_active.set()
		try:
			read1 = getattr(resp.raw, "read1", None)
			return read1(n) if read1 is not None else resp.raw.read(n)
		finally:
			with self._read_lock:
				self._reading = None

	def _take_interrupt(self) -> bool:
		"""Whether the last read was abandoned by the watchdog, clearing it."""
		with self._read_lock:
			interrupted = self._interrupted
			self._interrupted = False
		return interrupted

	def _speed_tick(self, n: int, gen: int = -1) -> None:
		"""Account n downloaded bytes towards the measured rate"""
		now = time.monotonic()
		self._speed_bytes += n
		elapsed = now - self._speed_t0
		if elapsed >= 0.5:
			self.speed = self._speed_bytes / elapsed
			self._speed_bytes = 0
			self._speed_t0 = now
			# Only while data is flowing: waiting on a full buffer says nothing about the link
			if n and gen >= 0 and self.speed > 0 and self._set_rate is not None:
				self._set_rate(gen, int(self.speed))

	def _speed_idle(self) -> None:
		"""Not downloading; the rate is meaningless right now"""
		self.speed = 0.0
		self._speed_bytes = 0
		self._speed_t0 = time.monotonic()

	def request_cache(self, track: TrackClass, url: str) -> None:
		"""Ask the feeder to also save this stream to the disk cache if it
		downloads fully and contiguously. Matched to the stream by URL."""
		with self._request_lock:
			self._cache_request = (track, url)

	def tee_stream(self, url: str, sink: WaveformStream) -> None:
		"""Tee contiguous bytes from the start of the matching stream to sink."""
		with self._request_lock:
			old = self._sink_request
			self._sink_request = (url, sink)
		if old is not None:
			old[1].close()

	def set_prefetch(self, track: TrackClass | None) -> None:
		"""Set the upcoming track whose start should be prefetched once the
		current stream finishes downloading. Passing a different track (or
		None) discards any previously prefetched data."""
		with self._prefetch_lock:
			if track is self._prefetch_target:
				return
			self._prefetch_target = track
			self._prefetch_url = None
			self._prefetch_data = b""
			self._prefetch_size = -1
			self._prefetch_done = False

	def claim_prefetch(self, track: TrackClass) -> str | None:
		"""If track's start is prefetched, hold it for the stream about to open
		and return the URL it came from. Streaming from that same URL keeps the
		bytes in line (Subsonic URLs carry a random salt, for one)."""
		with self._prefetch_lock:
			if self._prefetch_target is not track or not self._prefetch_done or not self._prefetch_data:
				return None
			if time.monotonic() - self._prefetch_time > self.prefetch_max_age:
				return None
			title = getattr(track, "title", None) or getattr(track, "filename", "?")
			url = self._prefetch_url
			self._inject = (url, self._prefetch_data, self._prefetch_size, title)
			self._prefetch_target = None
			self._prefetch_url = None
			self._prefetch_data = b""
			self._prefetch_size = -1
			self._prefetch_done = False
			return url

	def _buffered_ahead(self, offset: int, size: int) -> float:
		"""Rough seconds of the current stream buffered past the playhead"""
		length = self.pctl.playing_length
		if size <= 0 or length <= 0:
			return 0.0
		return offset / size * length - self.pctl.decode_time

	def _resolve_stream_url(self, track: TrackClass) -> str | None:
		"""Resolve a track to a single streamable http(s) URL, or None"""
		try:
			network_url, params = self.pctl.get_url(track)
		except Exception:
			logging.exception("Prefetch: failed to resolve URL")
			return None
		if not isinstance(network_url, str) or not network_url.startswith("http"):
			return None
		if params:
			req = PreparedRequest()
			req.prepare_url(network_url, params)
			return req.url
		return network_url

	def _prefetch_worker(self, track: TrackClass) -> None:
		"""Fetch the first prefetch_seconds of the upcoming track into memory"""
		title = getattr(track, "title", None) or getattr(track, "filename", "?")
		url = None
		data = b""
		size = -1
		try:
			# Skip if it is already fully cached on disk
			cachement = self.tauon.cachement
			if cachement is not None and cachement.get_local_instant(track) is not None:
				logging.info(f"Prefetch: skip '{title}' (already cached)")
				return
			url = self._resolve_stream_url(track)
			if not url:
				logging.info(f"Prefetch: skip '{title}' (no streamable URL)")
				return
			logging.info(f"Prefetch: start '{title}' ({self.prefetch_seconds}s)")
			length = getattr(track, "length", 0) or 0
			bitrate = getattr(track, "bitrate", 0) or 0

			def estimate(start: int, file_size: int) -> int:
				"""Rough bytes for prefetch_seconds of audio after a header ending at start"""
				if file_size > start and length > 0:
					rate = (file_size - start) / length
				else:
					rate = bitrate * 125  # kbps to bytes/s
				want = start + int(rate * self.prefetch_seconds) + 65536 if rate > 0 else self.prefetch_fallback_bytes
				return min(want, self.prefetch_max_bytes)

			# Each request is bounded and read to its end, so the connection is kept for the
			# next one. The first goes by the track's own size, or is a short probe when that
			# isn't known; the header found decides whether more is needed.
			track_size = getattr(track, "size", 0) or 0
			known = (track_size > 0 and length > 0) or bitrate > 0
			want = estimate(0, track_size) if known else self.PROBE_BYTES
			buf = bytearray()
			for _attempt in range(8):
				have = len(buf)
				resp = self._prefetch_session.get(
					url, headers={"Range": f"bytes={have}-{want - 1}", "Accept-Encoding": "identity"},
					stream=True, timeout=(5, 30))
				try:
					if resp.status_code != HTTPStatus.PARTIAL_CONTENT:
						# Without range support we cannot resume after the prefetch,
						# so prefetching would not help
						if not have:
							logging.info(f"Prefetch: skip '{title}' (no range support, status {resp.status_code})")
							return
						break
					total = resp.headers.get("Content-Range", "").rpartition("/")[2]
					if total.isdigit():
						size = int(total)
					for chunk in resp.iter_content(65536):
						# Abandon if the target changed (queue edit / skip)
						with self._prefetch_lock:
							if self._prefetch_target is not track:
								logging.info(f"Prefetch: abort '{title}' (target changed) after {len(buf) // 1000} KB")
								return
						buf += chunk
						if len(buf) > want:
							# The server ignored the end of the range
							break
				finally:
					resp.close()
				if len(buf) == have or (size > 0 and len(buf) >= size):
					break
				start, complete = metadata_extent(buf)
				if not complete:
					# The header runs past what's here
					start = max(start, len(buf))
				want = estimate(start, size)
				if size > 0:
					want = min(want, size)
				if len(buf) >= want:
					break
			data = bytes(buf)
		except Exception:
			logging.exception(f"Prefetch: download failed for '{title}'")
			return
		finally:
			with self._prefetch_lock:
				if self._prefetch_target is track and url and data:
					self._prefetch_url = url
					self._prefetch_data = data
					self._prefetch_size = size
					self._prefetch_time = time.monotonic()
					self._prefetch_done = True
					logging.info(f"Prefetch: ready '{title}' ({len(data) // 1000} KB of {size // 1000 if size > 0 else '?'} KB)")
				self._prefetching = False

	def _maybe_start_prefetch(self) -> None:
		"""Kick off a background prefetch of the upcoming track if pending"""
		with self._prefetch_lock:
			if self._prefetch_done and time.monotonic() - self._prefetch_time > self.prefetch_max_age:
				# Its URL may have expired; fetch it again
				self._prefetch_url = None
				self._prefetch_data = b""
				self._prefetch_size = -1
				self._prefetch_done = False
			if self._prefetching or self._prefetch_done:
				return
			track = self._prefetch_target
			if track is None or not getattr(track, "is_network", False):
				return
			# Would start a conversion on the server, and these aren't streamed anyway
			if self.pctl.transcode_bitrate(track):
				return
			self._prefetching = True
		shoot = threading.Thread(target=self._prefetch_worker, args=(track,))
		shoot.daemon = True
		shoot.start()

	def _cache_open(self, track: TrackClass):  # noqa: ANN202 - returns (file, temp, final) or None
		"""Open a temp file in the cache dir for teeing a stream to disk"""
		try:
			cachement = self.tauon.cachement
			if cachement is None:
				return None
			key = cachement.get_key(track)
			if key in cachement.files:
				return None  # already cached
			final_path = os.path.join(cachement.direc, key)
			if os.path.isfile(final_path):
				return None
			fd, temp = tempfile.mkstemp(dir=cachement.direc, suffix=".part")
			return os.fdopen(fd, "wb"), temp, final_path
		except Exception:
			logging.exception("Stream cache: could not open temp file")
			return None

	def _cache_commit(self, track: TrackClass, temp_path: str, final_path: str, size: int) -> None:
		"""Move a completed temp file into the cache and register it with Cachement"""
		try:
			cachement = self.tauon.cachement
			os.replace(temp_path, final_path)
			key = os.path.basename(final_path)
			if key not in cachement.files:
				cachement.files.append(key)
			if key not in cachement.list:
				cachement.list.append(key)
			cachement.trim_cache()
			logging.info(f"Cached streamed track to disk ({size} bytes)")
		except Exception:
			logging.exception("Stream cache: finalize failed")
			try:
				os.remove(temp_path)
			except OSError:
				pass

	def _run(self) -> None:
		aud = self.aud
		gen = -1
		resp = None
		offset = 0
		size = -1
		pending = b""
		no_range = False
		# Last byte of a probe request, the short first request after a seek
		probe_end: int | None = None
		# The next request carries on from a finished probe, so asks for the rest
		after_probe = False
		# The player refused data because it moved, so the next request follows a seek
		refused = False
		attempts = 0  # failed tries in a row
		fail_since = 0.0
		fed_any = False  # the player has taken some of this stream

		# Disk-cache tee state for the current stream
		cache_file = None
		cache_temp = None
		cache_final = None
		cache_track = None
		cache_offset = 0  # contiguous bytes written from offset 0
		cache_ok = False

		# Tee state (e.g. waveform scan) for the current stream
		sink: WaveformStream | None = None
		sink_offset = 0

		def close_response(reuse: bool = False) -> None:
			"""Close the response. reuse: the player moved on, so if only a little of a
			probe is left, read it so the connection can serve the next request."""
			nonlocal resp, pending, probe_end
			if resp is not None:
				try:
					if reuse and probe_end is not None:
						left = probe_end + 1 - (offset + len(pending))
						# Only where reading it is quicker than setting up a new connection.
						# Read like any other read, so the watchdog can abandon it if it stalls.
						if 0 < left <= min(self.REUSE_DRAIN_MAX, self.speed * 0.02):
							with suppress(Exception):
								while left > 0:
									got = self._read_some(resp, gen, offset, left)
									if not got:
										break
									left -= len(got)
							self._take_interrupt()
					resp.close()
				except Exception:
					logging.exception("Stream: error closing response")
				resp = None
			pending = b""
			probe_end = None

		def connection_failed() -> None:
			"""Note a failed try, then wait a moment or give up on the stream."""
			nonlocal attempts, fail_since
			now = time.monotonic()
			if attempts == 0:
				fail_since = now
			attempts += 1
			if fed_any:
				give_up = now - fail_since > self.retry_window
			else:
				give_up = attempts > self.start_attempts
			if give_up:
				logging.error(f"Stream: giving up after {attempts} failed tries")
				self.last_failure_transient = True
				aud.net_fail(gen)
				attempts = 0
			else:
				time.sleep(min(1.0, self.retry_pause * attempts))

		def cache_reset() -> None:
			nonlocal cache_file, cache_temp, cache_final, cache_track, cache_offset, cache_ok
			cache_file = None
			cache_temp = None
			cache_final = None
			cache_track = None
			cache_offset = 0
			cache_ok = False

		def cache_discard() -> None:
			# Abandon an incomplete tee and delete its temp file
			nonlocal cache_file, cache_temp
			if cache_file is not None:
				try:
					cache_file.close()
				except Exception:
					logging.exception("Stream cache: close error")
				if cache_temp:
					try:
						os.remove(cache_temp)
					except OSError:
						pass
			cache_reset()

		def cache_commit() -> None:
			# The whole file was streamed contiguously; persist it
			nonlocal cache_file
			if cache_file is None:
				return
			try:
				cache_file.close()
			except Exception:
				logging.exception("Stream cache: close error")
			self._cache_commit(cache_track, cache_temp, cache_final, cache_offset)
			cache_reset()

		def tee_bytes(at: int, data: bytes) -> None:
			nonlocal cache_offset, sink_offset
			# forward contiguous bytes from offset 0; seeking abandons the disk cache
			# the sink skips out-of-order probes and resumes if playback returns to sink_offset
			if sink is not None and at <= sink_offset < at + len(data):
				sink.write(data[sink_offset - at:])
				sink_offset = at + len(data)
			if cache_file is not None and cache_ok:
				if at == cache_offset:
					try:
						cache_file.write(data)
						cache_offset += len(data)
					except Exception:
						logging.exception("Stream cache: write error")
						cache_discard()
				else:
					cache_discard()

		def close_sink(complete: bool = False) -> None:
			nonlocal sink
			if sink is not None:
				sink.close(complete)
				sink = None

		while True:
			try:
				g = aud.net_generation()
				if g == -1:
					close_response()
					cache_discard()
					close_sink()
					gen = -1
					self._speed_idle()
					if self._net_expected:
						time.sleep(0.04)
					else:
						# A stream only opens after expect_net(True); the timeout is a backstop
						self._net_wake.wait(1.0)
						self._net_wake.clear()
					continue
				if g != gen:
					# A new stream was opened
					close_response()
					cache_discard()
					close_sink()
					gen = g
					size = -1
					no_range = False
					after_probe = refused = False
					attempts = 0
					fed_any = False
					self.last_failure_transient = False
					# Adopt pending cache/sink requests if they match this stream
					with self._request_lock:
						req = self._cache_request
						self._cache_request = None
						sink_req = self._sink_request
						self._sink_request = None
					try:
						url0 = aud.net_get_url().decode()
					except Exception:
						url0 = ""
					if req is not None and req[1] == url0:
						opened = self._cache_open(req[0])
						if opened is not None:
							cache_file, cache_temp, cache_final = opened
							cache_track = req[0]
							cache_offset = 0
							cache_ok = True
					if sink_req is not None:
						if sink_req[0] == url0:
							sink = sink_req[1]
							sink_offset = 0
						else:
							sink_req[1].close()

					# Inject the claimed prefetch if it's for this stream; any
					# other claim is stale now
					with self._prefetch_lock:
						inj = self._inject
						self._inject = None
					if inj is not None and inj[0] != url0:
						inj = None
					if inj is not None:
						_url, pdata, psize, inj_title = inj
						if psize > 0:
							aud.net_set_size(gen, psize)
							size = psize
						fpos = 0
						while fpos < len(pdata):
							fed0 = aud.net_feed(gen, fpos, pdata[fpos:], len(pdata) - fpos)
							if fed0 <= 0:
								break
							tee_bytes(fpos, pdata[fpos:fpos + fed0])
							fpos += fed0
						offset = fpos
						fed_any = offset > 0
						if offset > 0:
							logging.info(f"Prefetch: used '{inj_title}' (injected {offset // 1000} KB into the stream)")

				want = aud.net_want(gen)
				if want == -2:
					close_response()
					continue
				if want == -1:
					# Buffered through to end of file. If the whole file came
					# down contiguously, persist it to the disk cache.
					close_response()
					self._speed_idle()
					if cache_file is not None and cache_ok and size > 0 and cache_offset >= size:
						cache_commit()
					# Only when the tee reached the end: reaching it by a seek (Ogg reads
					# the last page for the length) leaves the decoder to come back
					if 0 < size <= sink_offset:
						close_sink(complete=True)
					# Current track is fully buffered; prefetch the next one
					self._maybe_start_prefetch()
					time.sleep(0.05)
					continue

				if pending and offset == want:
					pass  # previous chunk is still waiting to be accepted
				elif resp is None or offset != want:
					# (Re)open the request at the wanted offset
					moved = resp is not None or refused
					refused = False
					if resp is not None:
						logging.debug(f"Stream: player moved from byte {offset} to {want}, reopening")
					close_response(reuse=moved)
					if no_range and want > 0:
						logging.error("Stream: server does not support range requests")
						aud.net_fail(gen)
						continue
					url = aud.net_get_url().decode()
					# A seek is often a decoder looking for its place, reading a little and moving
					# on. Asking for a little at first lets that request finish, so the next one
					# reuses the connection rather than setting up another.
					probe = moved and want > 0 and not after_probe
					after_probe = False
					byte_range = f"bytes={want}-{want + self.PROBE_BYTES - 1}" if probe else f"bytes={want}-"
					try:
						# Read raw below, so the bytes must come as they are in the file
						resp = self.session.get(
							url, headers={"Range": byte_range, "Accept-Encoding": "identity"},
							stream=True, timeout=(5, 30))
					except Exception as e:
						logging.warning(f"Stream: request failed: {e}")
						connection_failed()
						continue
					code = resp.status_code
					if code == HTTPStatus.PARTIAL_CONTENT:
						span, _sep, total = resp.headers.get("Content-Range", "").rpartition("/")
						if total.isdigit():
							size = int(total)
							aud.net_set_size(gen, size)
						# Where this response ends, if short of the file's end
						last = span.rpartition("-")[2]
						probe_end = int(last) if probe and last.isdigit() and (size < 0 or int(last) < size - 1) else None
					elif code == HTTPStatus.OK and want == 0:
						# Server ignored the range header; play linearly
						no_range = True
						aud.net_set_seekable(gen, 0)
						cl = resp.headers.get("Content-Length", "")
						if cl.isdigit():
							size = int(cl)
							aud.net_set_size(gen, size)
					elif code in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS) or code >= 500:
						# The server is busy or restarting
						logging.warning(f"Stream: server returned status {code}")
						close_response()
						connection_failed()
						continue
					else:
						logging.error(f"Stream: server returned status {code}")
						close_response()
						aud.net_fail(gen)
						continue
					offset = want
					# Don't tee files larger than the cache limit to disk
					if cache_file is not None and size > 0:
						limit_b = max(self.tauon.prefs.cache_limit, 0) * 1000 * 1000
						if limit_b and size > limit_b:
							cache_discard()

				if not pending:
					try:
						chunk = self._read_some(resp, gen, offset, 65536)
					except Exception as e:
						close_response()
						if self._take_interrupt():
							# The player moved on; not a connection problem
							continue
						logging.warning(f"Stream: read failed at byte {offset}: {e}")
						connection_failed()
						continue
					if self._take_interrupt():
						close_response()
						continue
					if not chunk and probe_end is not None and offset > probe_end:
						# The probe is done and the player still wants more: carry on from here
						close_response()
						after_probe = True
						continue
					if not chunk:
						# End of response body
						if size < 0 or offset >= size:
							logging.debug(f"Stream: server finished at byte {offset}")
						else:
							logging.debug(f"Stream: server ended the response early at byte {offset} of {size}")
						close_response()
						if size < 0 or offset >= size:
							aud.net_eof(gen)
							# Whole file streamed contiguously, persist it
							if cache_file is not None and cache_ok and cache_offset == offset:
								cache_commit()
							else:
								cache_discard()
							# As above, a gap may still be filled when the decoder comes back
							if sink_offset == offset:
								close_sink(complete=True)
						else:
							# Connection ended early, resume from current offset
							connection_failed()
						continue
					attempts = 0
					pending = chunk

				fed = aud.net_feed(gen, offset, pending, len(pending))
				if fed in (-1, -2):
					# Stream gone, or a seek redirected the wanted offset
					logging.debug(f"Stream: player refused byte {offset} ({fed}), closing")
					close_response(reuse=True)
					# -1 is a new stream, which starts from its own beginning
					refused = fed == -2
					continue
				if fed == 0:
					# Buffer is full, wait for the player to consume some
					self._speed_tick(0)
					self._maybe_start_prefetch()
					time.sleep(0.05)
					continue
				tee_bytes(offset, pending[:fed])
				offset += fed
				fed_any = True
				self._speed_tick(fed, gen)
				pending = pending[fed:] if fed < len(pending) else b""
				if size > 0:
					self.pctl.buffering_percent = min(100, int(offset * 100 / size))
				self.fed_state = (gen, offset, size)
				# Enough of this track is safe; fetch the next one's start alongside
				if self._buffered_ahead(offset, size) >= self.prefetch_trigger_ahead:
					self._maybe_start_prefetch()
			except Exception:
				logging.exception("Stream feeder error")
				close_response()
				time.sleep(0.5)


class Cachement:
	def __init__(self, tauon: Tauon) -> None:
		# fmt:off
		self.tauon        = tauon
		self.gui          = tauon.gui
		self.pctl         = tauon.pctl
		self.prefs        = tauon.prefs
		self.show_message = tauon.show_message
		self.audio_cache  = tauon.cache_directory / "network-audio1"
		self.audio_cache2 = tauon.cache_directory / "audio-cache"
		# fmt:on
		self.direc = str(self.audio_cache2)
		if self.prefs.tmp_cache:
			self.direc = os.path.join(tmp_cache_dir(), "audio-cache")
		if not Path(self.direc).exists():
			os.makedirs(self.direc)
		self.list: list[str] = self.prefs.cache_list
		self.files = os.listdir(self.direc)
		self.get_now = None
		self.running = False
		self.ready = None
		self.error = None
		# Track whose download is in flight. The player waits at the end of
		# what's on disk for this one rather than taking it as the end of the track.
		self.downloading: TrackClass | None = None
		# Track whose download last gave up partway, for the player to stop at the end of it
		self.failed_download: TrackClass | None = None

	def get_key(self, track: TrackClass) -> str:
		if track.is_network:
			name = str(track.index) + track.url_key
			key = hashlib.sha256(name.encode()).hexdigest()
			bitrate = self.pctl.transcode_bitrate(track)
			# Each quality is cached apart, but an original copy is always better
			if bitrate and key not in self.files:
				return hashlib.sha256(f"{name}|{self.pctl.transcode_format(track)}|{bitrate}".encode()).hexdigest()
			return key
		return hashlib.sha256(track.fullpath.encode()).hexdigest()

	def get_file_cached_only(self, track: TrackClass) -> str | None:
		key = self.get_key(track)
		if key in self.files:
			path = Path(self.direc) / key
			if path.is_file():
				return str(path)
		return None

	def get_local_instant(self, track: TrackClass) -> str | None:
		"""Return a complete cached file or existing transcode for this track, if any"""
		path = self.get_file_cached_only(track)
		if path:
			return path
		for codec in (".opus", ".ogg", ".flac", ".mp3"):
			idea = (
				os.path.join(
					self.prefs.encoder_output, self.tauon.encode_folder_name(track), self.tauon.encode_track_name(track)
				)
				+ codec
			)
			if os.path.isfile(idea):
				return idea
		return None

	def get_file(self, track: TrackClass) -> tuple[int, str | None]:
		# 0: file ready
		# 1: file downloading
		# 2: file not found
		if self.error == track:
			# Reported once, so playing the track again retries the download
			self.error = None
			return 2, None

		key = self.get_key(track)
		path = os.path.join(self.direc, key)

		if self.running and self.get_now == track:
			return 1, path

		if key in self.files and os.path.isfile(path):
			logging.info("Got cached file")
			self.files.remove(key)
			self.files.append(key)  # bump to top of list
			# The order of this one decides what trim_cache removes first
			if key in self.list:
				self.list.remove(key)
				self.list.append(key)
			self.get_now = None
			if not self.running:
				shoot_dl = threading.Thread(target=self.run)
				shoot_dl.daemon = True
				shoot_dl.start()
			return 0, path

		# disable me for debugging
		for codec in (".opus", ".ogg", ".flac", ".mp3"):
			idea = (
				os.path.join(
					self.prefs.encoder_output, self.tauon.encode_folder_name(track), self.tauon.encode_track_name(track)
				)
				+ codec
			)
			if os.path.isfile(idea):
				logging.info("Found transcode")
				return 0, idea

		# Left over from another download of this track, such as at another quality
		if self.ready == track:
			self.ready = None
		self.get_now = track
		if not self.running:
			shoot_dl = threading.Thread(target=self.run)
			shoot_dl.daemon = True
			shoot_dl.start()
		return 1, path

	def run(self) -> None:
		self.running = True
		try:
			self._run()
		except Exception:
			logging.exception("Network audio cache error")
		finally:
			# Left set, no download would ever start again
			self.running = False

	def _run(self) -> None:
		now = self.get_now
		self.get_now = None
		if now is not None:
			error = self.dl_file(now)
			if error:
				self.error = now
				self.running = False
				return

		if self.get_now is None:
			i = 0
			while i < 10:
				time.sleep(0.1)
				i += 1
				if self.get_now is not None:
					self.running = False
					return
			logging.info("Precache next track")
			next_track = self.pctl.advance(dry=True)
			if next_track is not None:
				self.dl_file(self.pctl.get_track(next_track))

		self.trim_cache()
		self.running = False
		return

	def trim_cache(self) -> None:
		# Remove untracked items
		for item in list(self.files):
			t = os.path.join(self.direc, item)
			if os.path.isfile(t) and item not in self.list:
				# May be open, or already gone
				with suppress(OSError):
					os.remove(t)
			# A key left here would pass for cached, see get_file
			if not os.path.isfile(t):
				with suppress(ValueError):
					self.files.remove(item)

		# Check total size
		limit = self.prefs.cache_limit
		if self.prefs.tmp_cache:
			limit = 10
		while True:
			s = 0
			for item in list(self.list):
				t = os.path.join(self.direc, item)
				if not os.path.exists(t):
					self.list.remove(item)
					continue
				s += os.path.getsize(t)
			# Removed oldest items if over limit
			if s > limit * 1000 * 1000 and len(self.list) > 3:
				t = os.path.join(self.direc, self.list[0])
				with suppress(OSError):
					os.remove(t)
				if not os.path.isfile(t):
					with suppress(ValueError):
						self.files.remove(self.list[0])
				del self.list[0]
			else:
				break

	def dl_file(self, track: TrackClass) -> int | None:
		self.downloading = track
		self.failed_download = None
		try:
			result = self._dl_file(track)
			if result:
				self.failed_download = track
			return result
		finally:
			self.downloading = None

	def _remux_manifest(self, track: TrackClass, manifest: str, path: str, key: str) -> int | None:
		"""Save a segmented stream whole, from its DASH manifest, for the cache and Listen Along.

		The player doesn't wait on this: it plays the manifest itself.
		"""
		ffmpeg = self.tauon.get_ffmpeg()
		if ffmpeg is None:
			return 1
		# FLAC is encoded again, losslessly: a copy keeps the stream's header, which has no
		# length, and libFLAC can't seek a file without one
		if (track.container or "").upper().startswith("FLAC"):
			output = ["-c:a", "flac", "-f", "flac"]
		else:
			output = ["-c:a", "copy", "-f", "mp4"]
		fd, temp = tempfile.mkstemp(dir=self.direc, suffix=".part")
		os.close(fd)
		cmd = [
			str(ffmpeg), "-hide_banner", "-nostats", "-loglevel", "error", "-y",
			"-protocol_whitelist", "file,http,https,tcp,tls,crypto",
			"-i", manifest, "-vn", *output, temp]
		startupinfo = None
		if sys.platform == "win32":
			startupinfo = subprocess.STARTUPINFO()
			startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
		logging.info("Saving a segmented stream")
		try:
			process = subprocess.Popen(
				cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
				startupinfo=startupinfo)
			while process.poll() is None:
				if self.get_now is not None and self.get_now != track:
					logging.info("Aborted saving track")
					process.kill()
					process.wait()
					with suppress(OSError):
						os.remove(temp)
					return None
				time.sleep(0.1)
			if process.returncode != 0 or os.path.getsize(temp) == 0:
				logging.error(f"FFmpeg could not save the stream ({process.returncode})")
				with suppress(OSError):
					os.remove(temp)
				return 1
			os.replace(temp, path)
		except OSError:
			logging.exception("Failed saving a segmented stream")
			with suppress(OSError):
				os.remove(temp)
			return 1
		logging.info("Done saving track")
		self.ready = track
		if key not in self.files:
			self.files.append(key)
		if key not in self.list:
			self.list.append(key)
		return 0

	def _dl_file(self, track: TrackClass) -> int | None:
		self.pctl.buffering_percent = 0
		key = self.get_key(track)
		path = Path(self.direc) / key
		if path.exists():
			if not path.is_file():
				return 1
			if key in self.list:
				# get_file only takes keys listed here
				if key not in self.files:
					self.files.append(key)
				return 0
			path.unlink()
		if not track.is_network:
			if not Path(track.fullpath).is_file():
				self.error = track
				self.running = False
				return 1

			logging.info("Start transfer")
			timer = Timer()
			# Copy beside it and move into place when whole, so get_file never
			# hands the player a file still being written (#2454)
			fd, temp = tempfile.mkstemp(dir=self.direc, suffix=".part")
			try:
				with os.fdopen(fd, "wb") as target, Path(track.fullpath).open("rb") as source:
					while True:
						data = source.read(128000)
						if not data:
							break
						logging.info(f"Caching file @ {int(len(data) / timer.hit() / 1000)} kbps")
						target.write(data)
				os.replace(temp, path)
			except Exception:
				logging.exception("Transfer failed.")
				with suppress(OSError):
					os.remove(temp)
				return 1
			logging.info("got file")
			if key not in self.files:
				self.files.append(key)
			if key not in self.list:
				self.list.append(key)
			return 0

		bitrate = self.pctl.transcode_bitrate(track)
		try:
			logging.info("Download file")

			network_url, params = self.pctl.get_url(track, transcode=True)
			if not network_url:
				logging.info("No URL")
				return 1
			if is_manifest(network_url):
				return self._remux_manifest(track, network_url, str(path), key)

			part = requests.get(network_url, stream=True, params=params, timeout=(3, 10))

			if part.status_code == HTTPStatus.NOT_FOUND:
				self.show_message(_("Couldn't load the track"), _("The server no longer has this file."), mode="error")
				self.error = track
				return 1
			# Subsonic reports errors, such as a track it can't convert, in a normal response
			is_error = part.headers.get("Content-Type", "").startswith(("application/json", "text/xml", "application/xml"))
			if part.status_code != HTTPStatus.OK or is_error:
				if bitrate:
					self.show_message(
						_("The server could not transcode this track"),
						_("Try setting Stream format to Original in this server's settings."), mode="error")
				else:
					self.show_message(_("Couldn't load the track"), describe_http_status(part.status_code), mode="error")
				self.error = track
				return 1

		except Exception as e:
			logging.exception("Download failed!")
			self.show_message(_("Couldn't load the track"), describe_error(e), mode="error")
			self.error = track
			return 1

		a = 0
		length = 0
		cl = part.headers.get("Content-Length")
		if cl:
			length = int(cl)
			self.gui.buffering_text = "0%"
		elif bitrate:
			# A live transcode has no length. Seeking waits on this estimate.
			length = bitrate * 125 * int(track.length)
		# Enough to start playing: about 10 seconds of a transcode
		start_kb = bitrate * 125 * 10 // 1024 if bitrate else 3000

		timer = Timer()
		try:
			with path.open("wb") as f:
				for chunk in part.iter_content(chunk_size=1024):
					if chunk:  # filter out keep-alive new chunks
						a += 1
						if a == start_kb and self.prefs.jump_start:  # kilobyes~
							self.ready = track
						if a % 32 == 0:
							# time.sleep(0.03)
							# logging.info(f"Downloading file @ {round(32 / timer.hit())} kbps")
							if length:
								self.gui.request_frame()
								self.pctl.buffering_percent = min(round(a * 1000 / length * 100), 100)
								self.gui.buffering_text = f"{self.pctl.buffering_percent}%"

						if self.get_now is not None and self.get_now != track:
							logging.warning("Aborted loading track!")
							return None

						# if self.cancel is True:
						# 	self.part.close()
						# 	self.status = "failed"
						# 	logging.info("Abort download")
						# 	return

						f.write(chunk)
			logging.info("Done loading track")
			self.ready = track
			self.files.append(key)
			self.list.append(key)
		except Exception:
			logging.exception("Download failed!")
			return 1
		return 0


def find_library(libname: str) -> Path | None:
	"""Search for 'libname.extension' in various formats.

	Return library Path loadable with ctypes.CDLL, otherwise return None
	"""
	# Can look like ~/Projects/Tauon/t_modules
	base_path = Path(__file__).parent
	search_paths: list[Path] = []
	so_extensions = importlib.machinery.EXTENSION_SUFFIXES
	site_packages_path = sysconfig.get_path("purelib")

	# Used to be lib but Slackware uses that for 32-bit,
	# all other distros seem to symlink lib64 to lib, so just use lib64
	libdir = "lib64"

	# Try looking in site-packages of the current environment, pwd and ../pwd
	for extension in so_extensions:
		# fmt:off
		search_paths += [
			(Path(site_packages_path)                        / (libname + extension)).resolve(),
			(Path(base_path)          / ".."                 / (libname + extension)).resolve(),
			(Path(base_path)          / ".." / ".."          / (libname + extension)).resolve(),
			# Compat with old way to store .so files
			(Path(base_path)          / ".." / ".." / libdir / (libname + ".so")).resolve(),
		]
		# fmt:on

	for path in search_paths:
		if path.exists():
			logging.debug(f"Lib {libname} found in {path!s}")
			return path

	# raise OSError(f"Can't find library '{libname}'. Searched at:\n" + "\n".join(str(p) for p in search_paths))
	return None


def get_phazor_path(pctl: PlayerCtl) -> Path:
	"""Locate the PHaZOR library.

	The CMake build installs lib<name>.so, .dll or .dylib into the tauon package.
	Editable installs keep it beside the installed package files, which the package path
	also lists. find_library covers builds that ship Phazor as an extension module,
	such as the Android recipe.

	:param pctl: PlayerCtl object containing installation details
	:return: Path to the library file
	:raises Exception: If no library is found
	"""
	lib_name = "phazor-pw" if (not pctl.windows and not pctl.tauon.macos) and pctl.prefs.pipewire else "phazor"

	for package_directory in tauon_package.__path__:
		for ext in (".so", ".dll", ".dylib"):
			lib_path = Path(package_directory) / f"lib{lib_name}{ext}"
			if lib_path.is_file():
				return lib_path

	lib_path = find_library(lib_name)
	if lib_path:
		return Path(lib_path)

	raise Exception(f"Failed to load PHaZOR library ({lib_name})")


def phazor_exists(pctl: PlayerCtl) -> bool:
	"""Check for the existence of the PHaZOR library on the FS"""
	return get_phazor_path(pctl).exists()


_consecutive_load_failures: int = 0
_load_failure_timer: Timer = Timer()
MAX_CONSECUTIVE_LOAD_FAILURES: int = 5
LOAD_FAILURE_WINDOW: float = 3.0


def player4(tauon: Tauon) -> None:
	global _consecutive_load_failures

	def _handle_load_failure() -> bool:
		global _consecutive_load_failures
		if _load_failure_timer.get() > LOAD_FAILURE_WINDOW:
			_consecutive_load_failures = 0
		_consecutive_load_failures += 1
		_load_failure_timer.set()
		if _consecutive_load_failures >= MAX_CONSECUTIVE_LOAD_FAILURES:
			pctl.stop(run=True)
			if not gui.message_box:
				tauon.show_message(_("Multiple tracks could not be loaded"), mode="warning")
			_consecutive_load_failures = 0
			return True
		return False

	def scan_device() -> None:
		n = aud.scan_devices()
		devices = ["Default"]
		if n:
			for d in range(n):
				st = aud.get_device(d).decode()
				devices.append(st)
		prefs.phazor_devices = devices
		if prefs.phazor_device_selected not in devices:
			prefs.phazor_device_selected = devices[0]

	def pause_when_device_unavailable() -> None:
		pctl.pause_only()

	replaygain_live_controls = False

	def equalizer_compressor_wanted() -> bool:
		if not prefs.use_eq or prefs.bit_perfect:
			return False
		try:
			return any(float(gain) > 0.01 for gain in (getattr(prefs, "eq", []) or []))
		except (TypeError, ValueError):
			return False

	def output_compressor_wanted() -> bool:
		return (
			replaygain_live_controls
			and not prefs.bit_perfect
			and prefs.replay_allow_compression
			and (
				prefs.replay_gain != 0
				or prefs.replay_preamp > 0
				or equalizer_compressor_wanted()
			)
		)

	def set_replaygain_status(gain_db: float | None, multiplier: float, source: str = "") -> None:
		pctl.active_replaygain = gain_db if gain_db is not None and math.isfinite(gain_db) else 0
		pctl.active_replaygain_gain_db = 20 * math.log10(multiplier) if multiplier > 0 else 0
		pctl.replaygain_applied = bool(source) or prefs.replay_preamp != 0
		pctl.replaygain_source = source
		# The peak tag caps the gain when compression is not allowed
		pctl.replaygain_peak_limited = (
			pctl.active_replaygain_gain_db < pctl.active_replaygain + prefs.replay_preamp - 0.005)

	def calc_rg(track: TrackClass | None, *, update_status: bool = True) -> float:
		allow_compression = output_compressor_wanted()
		if prefs.bit_perfect:
			if update_status:
				set_replaygain_status(None, 1.0)
			return 1.0
		if prefs.replay_gain == 0 or track is None:
			multiplier = replaygain_multiplier(
				None,
				None,
				prefs.replay_preamp,
				allow_compression=allow_compression,
			)
			if update_status:
				set_replaygain_status(None, multiplier)
			return multiplier

		g: float | None = None
		p: float | None = None
		source = ""

		tg = track.replaygain_track_gain
		tp = track.replaygain_track_peak
		ag = track.replaygain_album_gain
		ap = track.replaygain_album_peak

		if prefs.replay_gain == 3 and tg is not None and ag is not None:
			gens = pctl.gen_codes.get(tauon.pl_to_id(pctl.active_playlist_playing))
			if pctl.random_mode or (gens and ("st" in gens or "rt" in gens or "r" in gens)):
				g, p, source = tg, tp, "track"
			else:
				g, p, source = ag, ap, "album"
		elif (prefs.replay_gain == 1 and tg is not None) or (
			prefs.replay_gain == 2 and ag is None and tg is not None
		):
			g, p, source = tg, tp, "track"
		elif ag is not None:
			g, p, source = ag, ap, "album"
		elif tg is not None:
			g, p, source = tg, tp, "track"

		if g is None or not math.isfinite(g):
			logging.debug("No usable ReplayGain tag detected")
			multiplier = replaygain_multiplier(
				None,
				None,
				prefs.replay_preamp,
				allow_compression=allow_compression,
			)
			if update_status:
				set_replaygain_status(None, multiplier)
			return multiplier

		logging.debug("Detected ReplayGain")
		logging.debug("GAIN: " + str(g))
		logging.debug("PEAK: " + str(p))
		multiplier = replaygain_multiplier(
			g,
			p,
			prefs.replay_preamp,
			allow_compression=allow_compression,
		)
		logging.debug("FINAL: " + str(multiplier))
		if p is not None and (not math.isfinite(p) or p <= 0):
			logging.warning("Ignoring invalid ReplayGain peak: %s", p)
		if update_status:
			set_replaygain_status(g, multiplier, source)
		return multiplier

	def set_config(set_device: bool = False) -> None:
		# 0 lets the backend pick
		aud.config_set_dev_buffer(prefs.device_buffer if prefs.device_buffer_custom else 0)
		aud.config_set_fade_duration(prefs.cross_fade_time)
		if hasattr(aud, "config_set_pre_roll"):
			aud.config_set_pre_roll(prefs.pre_roll_time if prefs.use_pre_roll else 0)
		st = prefs.phazor_device_selected.encode()
		aud.config_set_dev_name(st)
		if hasattr(aud, "config_set_force_stereo"):
			aud.config_set_force_stereo(int(prefs.force_stereo_output))
		if set_device:
			# Reopen the device with the new config. RESUME restarts any PAUSED
			# output, so only resume what was playing; otherwise the next play
			# reconnects. (phazor has no wait(); aud.wait is libc's and blocks.)
			resume_after = tauon.player4_state in (PlayerState.PLAYING, PlayerState.URL_STREAM)
			aud.pause()
			aud.wait_for_command()
			aud.stop_out()
			if resume_after:
				aud.resume()
		if prefs.always_ffmpeg:
			aud.config_set_always_ffmpeg(1)
		if prefs.volume_power < 0 or prefs.volume_power > 10:
			prefs.volume_power = 2
		aud.config_set_volume_power(prefs.volume_power)
		aud.config_set_resample(0 if prefs.avoid_resampling or prefs.bit_perfect else 1)
		if hasattr(aud, "config_set_bit_perfect"):
			aud.config_set_bit_perfect(int(prefs.bit_perfect))
		if hasattr(aud, "config_set_stream_buffer"):
			aud.config_set_stream_buffer(prefs.stream_buffer)
		if hasattr(aud, "config_set_dsd_direct"):
			aud.config_set_dsd_direct(int(prefs.dsd_direct))
		apply_eq_settings()
		apply_bs2b_settings()

	def normalise_eq_bands() -> list[float]:
		try:
			bands = list(getattr(prefs, "eq", []) or [])
		except TypeError:
			bands = []
		if len(bands) < 10:
			bands.extend([0.0] * (10 - len(bands)))
		elif len(bands) > 10:
			bands = bands[:10]
		out: list[float] = []
		for v in bands:
			try:
				fv = float(v)
			except (TypeError, ValueError):
				fv = 0.0
			out.append(float(max(min(fv, 12.0), -12.0)))
		bands = out
		prefs.eq = bands
		return bands

	def apply_eq_settings() -> None:
		if not hasattr(aud, "eq_set_enable") or not hasattr(aud, "eq_set_band"):
			return
		aud.eq_set_enable(1 if prefs.use_eq and not prefs.bit_perfect else 0)
		for i, gain in enumerate(normalise_eq_bands()):
			aud.eq_set_band(i, ctypes.c_float(gain))

	def apply_bs2b_settings() -> None:
		if not hasattr(aud, "bs2b_set_enable") or not hasattr(aud, "bs2b_set_params"):
			return
		fcut = max(300, min(2000, int(getattr(prefs, "bs2b_fcut", 700))))
		try:
			feed_db = float(getattr(prefs, "bs2b_feed_db", 4.5))
		except (TypeError, ValueError):
			feed_db = 4.5
		if not math.isfinite(feed_db):
			feed_db = 4.5
		feed_db = max(1.0, min(15.0, feed_db))
		prefs.bs2b_fcut = fcut
		prefs.bs2b_feed_db = feed_db
		aud.bs2b_set_params(fcut, ctypes.c_float(feed_db))
		aud.bs2b_set_enable(1 if prefs.use_bs2b and not prefs.bit_perfect else 0)

	def run_vis() -> None:
		# Nothing can be seen while the window is out of sight, so skip the FFTs
		if gui.lowered:
			return
		if gui.turbo:  # and pctl.playing_time > 0.5:
			if gui.vis == 2:
				p_spec: list[float] = []
				aud.get_spectrum(24, bins1)
				bias = 1
				for b in list(bins1):
					p_spec.append(int(b * 1.7 * bias))
					bias += 0.04
				gui.spec = p_spec
				gui.level_update = True
				if pctl.playing_time > 0.5 and (pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM)):
					gui.update_spec = 1
			elif gui.vis == 4:
				p_spec: list[float] = []
				aud.get_spectrum(45, bins2)
				bias = 1
				for b in list(bins2):
					p_spec.append(int(b * 2.0 * bias))
					bias += 0.01
				gui.spec4_array = p_spec
				gui.level_update = True
				if pctl.playing_time > 0.5 and (pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM)):
					gui.update_spec = 1

			# The glass spectrum (side panel, or its Custom Layout widget) shares
			# the 24-band data of the top-panel spectrum
			if gui.glass_spec_wanted:
				bands = gui.glass_spec_bands
				if gui.vis == 2 and bands == 24:
					gui.glass_spec = gui.spec
				else:
					buffer = glass_bins.get(bands)
					if buffer is None:
						buffer = glass_bins[bands] = (ctypes.c_float * bands)()
					aud.get_spectrum(bands, buffer)
					# Treble lifted as for 24 bands, whatever the count
					lift = 0.96 / bands
					gui.glass_spec = [int(b * 1.7 * (1 + lift * i)) for i, b in enumerate(buffer)]

			# Spectrogram widget: fed independently of gui.vis (own FFT buffers)
			# so it can run alongside the bar visualiser above. Raw log-spaced
			# spectrum columns, queued for SpectrogramWidget (t_custom) to
			# colourise and scroll. Frozen while paused/stopped.
			if gui.spectrogram_in_widget \
					and pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM):
				get_spectrum_spectrogram(len(bins3), bins3)
				gui.spectrogram_buffers.append(list(bins3))
				if len(gui.spectrogram_buffers) > 60:  # UI stalled; drop oldest
					del gui.spectrogram_buffers[0]
				gui.level_update = True
				if pctl.playing_time > 0.5:
					gui.update_spec = 1

	def run_levels() -> None:
		if replaygain_live_controls:
			pctl.output_compression_active = bool(aud.replaygain_get_compressor_active())
			pctl.output_compression_reduction_db = aud.replaygain_get_compressor_reduction_db()
		if (tauon.player4_state in (PlayerState.PLAYING, PlayerState.URL_STREAM)) and gui.vis == 1 \
				and not gui.lowered:
			l = meter_level(aud.get_level_peak_l())
			r = meter_level(aud.get_level_peak_r())

			tauon.level_train.append((0, l, r))
			gui.level_update = True

	clock_follow = ClockFollow()
	# Set once phazor is loaded, below
	get_heard = None
	get_latency = None
	get_played_out = None

	def backend_position() -> float | None:
		"""Track position the backend has handed to the output, or None.

		Heard position plus latency moves smoothly between output callbacks,
		where get_position_ms steps once per callback.
		"""
		if get_heard is not None:
			heard = get_heard()
			if heard >= 0:
				return (heard + max(0.0, pctl.output_latency * 1000)) / 1000 - pctl.start_time_target
		position = aud.get_position_ms()
		return position / 1000 - pctl.start_time_target if position > 0 else None

	def backend_finished() -> bool:
		"""Whether PHAzOR has stopped by itself after playing all the audio it had."""
		if get_played_out is not None:
			return bool(get_played_out())
		return aud.get_status() == 2 and aud.get_result() == 1

	def playback_cut_short() -> bool:
		"""Whether the audio ran out because a stream or download failed, not at the track's end."""
		return bool(
			(loaded_track_streamed and stream_failed is not None and stream_failed())
			or (loaded_track_growing and download_failed))

	def output_delay() -> float:
		"""Seconds from handing audio to the device to hearing it, 0 if unknown."""
		if get_latency is not None:
			latency = get_latency()
			if latency >= 0:
				return latency / 1000
		return 0.0

	def read_heard_time() -> float | None:
		"""Track position the listener hears now, or None when phazor can't say.

		Called from the main thread for lyrics.
		"""
		if get_heard is None or tauon.chrome_mode or pctl.playing_state != PlayingState.PLAYING:
			return None
		heard = get_heard()
		if heard < 0:
			return None
		heard = heard / 1000 - pctl.start_time_target
		# Just after a seek or track change the output still plays what came before
		if not -max(1.0, 2 * pctl.output_latency) <= heard - pctl.playing_time <= 0.25:
			return None
		return max(0.0, heard)

	def track(end: bool = True) -> None:
		# run_vis() is now driven once per loop iteration in the main player
		# loop (before command processing), so commands can't starve it.

		if end and loaded_track and loaded_track.is_network and pctl.playing_time < 7 and aud.get_result() == 2:
			logging.info("STALL, RETRY")
			time.sleep(0.5)
			pctl.playerCommandReady = True
			pctl.playerCommand = "open"

		add_time = player_timer.hit()
		if add_time > 2:
			add_time = 2
		elif add_time < 0:
			add_time = 0

		# Don't advance the clock while a network stream is (re)buffering, e.g.
		# waiting on a seek's byte range — output is silent until it fills.
		# player_timer was still hit above, so the gap isn't counted later.
		# Or waiting on a seek, which shows as a ramp-down until the new position has data
		if (loaded_track_streamed or loaded_track_growing) and (aud.is_buffering() or aud.get_status() == 3):
			add_time = 0
		pre_roll_status = getattr(aud, "is_pre_roll", None)
		pre_rolling = pre_roll_status is not None and pre_roll_status()
		if pre_rolling:
			add_time = 0

		pctl.total_playtime += add_time
		position_time = add_time * applied_rate

		pctl.playing_time += position_time
		if get_latency is not None:
			latency = get_latency()
			pctl.output_latency = latency / 1000 if latency >= 0 else 0.0
		finished = backend_finished()
		if not pre_rolling:
			# Once it has stopped its position is frozen, and following that would hold
			# the clock short of the track's length forever
			pctl.playing_time = clock_follow.step(pctl.playing_time, None if finished else backend_position())
		pctl.decode_time = pctl.playing_time

		pctl.a_time += add_time

		tauon.lfm_scrobbler.update(add_time)

		if len(pctl.track_queue) > 0 and 2 > add_time > 0:
			tauon.star_store.add(pctl.track_queue[pctl.queue_step], add_time)
		# The audio can end well before the stated length, such as in a truncated file
		pctl.backend_ended = (
			end and finished and not pctl.playerCommandReady and not playback_cut_short()
			and not pctl.ab_repeat_b > pctl.ab_repeat_a >= 0)  # an A-B loop seeks back instead
		if end and pctl.playing_time > 1:
			pctl.test_progress()

	def chrome_start(track_id: int, enqueue: bool = False, t: int = 0) -> bool:
		track = pctl.get_track(track_id)
		# if track.is_cue:
		# 	logging.error("CUE cast not supported")
		# 	return False
		if track.is_network:
			if track.file_ext == "SPTY":
				logging.error("Unsupported network source for cast")
				tauon.chrome.end()
				return False
			network_url, params = pctl.get_url(track)
			if not isinstance(network_url, str) or not network_url.startswith("http"):
				logging.error("This track can't be cast")
				tauon.chrome.end()
				return False
			if params:
				req = PreparedRequest()
				req.prepare_url(network_url, params)
				network_url = req.url

			started = tauon.chrome.start(track.index, enqueue=enqueue, url=network_url, t=t)
		else:
			started = tauon.chrome.start(track.index, enqueue=enqueue, t=t)
		if not started:
			tauon.chrome.end()
		return started

	# fmt:off
	gui   = tauon.gui
	pctl  = tauon.pctl
	prefs = tauon.prefs
	# fmt:on
	logging.debug("Starting PHAzOR backend…")

	# Startup step times, to find what delays the first track after launch.
	# Wall time far above this thread's CPU time means it was waiting (I/O, a lock or the GIL).
	startup_wall = time.monotonic()
	startup_cpu = time.thread_time()
	startup_steps: list[str] = []

	def startup_step(name: str) -> None:
		wall = (time.monotonic() - startup_wall) * 1000
		cpu = (time.thread_time() - startup_cpu) * 1000
		startup_steps.append(f"{name} {wall:.0f} ms (cpu {cpu:.0f})")

	player_timer = Timer()
	loaded_track = None
	fade_time = 400

	# What PHAzOR has open, so lyric and rating saves wait for it (t_tagsave)
	open_files = getattr(tauon, "open_files", None)
	player_paths: tuple[str, ...] = ()

	def note_open(*paths: str) -> None:
		"""Before PHAzOR opens these files, and with none once it stops. Waits for a tag save in progress."""
		nonlocal player_paths
		player_paths = paths
		if isinstance(open_files, OpenFiles):
			open_files.set_player(*paths)

	aud = tauon.aud

	aud.config_set_dev_name(prefs.phazor_device_selected.encode())

	aud.init()
	startup_step("init")
	set_speed = getattr(aud, "set_playback_speed", None)
	pctl.playback_speed_supported = set_speed is not None
	applied_speed = 1.0
	if set_speed is not None:
		set_speed.argtypes = (ctypes.c_float,)
		set_speed.restype = ctypes.c_int
		set_speed(1.0)
	set_tempo = getattr(aud, "set_playback_tempo", None)
	pctl.playback_tempo_supported = set_tempo is not None
	applied_tempo = 1.0
	# Track time passed per second of real time
	applied_rate = 1.0
	if set_tempo is not None:
		set_tempo.argtypes = (ctypes.c_float,)
		set_tempo.restype = ctypes.c_int
		set_tempo(1.0)

	def apply_playback_speed() -> None:
		nonlocal applied_speed, applied_tempo, applied_rate
		wanted = 1.0 if tauon.chrome_mode or prefs.bit_perfect else pctl.playback_speed
		if set_speed is not None and wanted != applied_speed:
			if set_speed(wanted):
				applied_speed = wanted
			else:
				pctl.set_playback_speed(applied_speed)
		wanted = 1.0 if tauon.chrome_mode or prefs.bit_perfect else pctl.playback_tempo
		if set_tempo is not None and wanted != applied_tempo:
			if set_tempo(wanted):
				applied_tempo = wanted
			else:
				pctl.set_playback_tempo(applied_tempo)
		applied_rate = applied_speed * applied_tempo

	aud.get_device.restype = ctypes.c_char_p

	# Audible position and output latency, on phazor builds that report them
	get_heard = getattr(aud, "get_heard_position_ms", None)
	get_latency = getattr(aud, "get_output_latency_ms", None)
	get_played_out = getattr(aud, "get_played_out", None)
	for function in (get_heard, get_latency):
		if function is not None:
			function.argtypes = ()
			function.restype = ctypes.c_double
	pctl.read_heard_time = read_heard_time

	aud.feed_raw.argtypes = (ctypes.c_int, ctypes.c_char_p)
	aud.feed_raw.restype = None
	aud.set_volume(int(pctl.output_volume))

	try:
		aud.eq_set_enable.argtypes = (ctypes.c_int,)
		aud.eq_set_enable.restype = None
		aud.eq_set_band.argtypes = (ctypes.c_int, ctypes.c_float)
		aud.eq_set_band.restype = None
	except AttributeError:
		logging.warning("PHAzOR build does not expose EQ controls")

	try:
		aud.bs2b_set_enable.argtypes = (ctypes.c_int,)
		aud.bs2b_set_enable.restype = None
		aud.bs2b_set_params.argtypes = (ctypes.c_int, ctypes.c_float)
		aud.bs2b_set_params.restype = None
	except AttributeError:
		logging.warning("PHAzOR build does not expose bs2b crossfeed controls")

	replaygain_live_controls = True
	try:
		aud.replaygain_set_live.argtypes = (ctypes.c_float,)
		aud.replaygain_set_live.restype = None
		aud.replaygain_set_pending.argtypes = (ctypes.c_float,)
		aud.replaygain_set_pending.restype = None
		aud.replaygain_set_compressor.argtypes = (ctypes.c_int,)
		aud.replaygain_set_compressor.restype = None
		aud.replaygain_get_compressor_active.restype = ctypes.c_int
		aud.replaygain_get_compressor_reduction_db.restype = ctypes.c_float
	except AttributeError:
		logging.warning("PHAzOR build does not expose live ReplayGain controls")
		replaygain_live_controls = False

	bins1 = (ctypes.c_float * 24)()
	glass_bins: dict[int, ctypes.Array] = {}  # the glass spectrum's, by band count
	bins2 = (ctypes.c_float * 45)()
	bins3 = (ctypes.c_float * gui.spectrogram_bins)()  # spectrogram widget columns
	try:
		# Doubled (4096-sample) analysis window, own C-side buffers — the
		# standard get_spectrum path the other visualisers use is untouched.
		get_spectrum_spectrogram = aud.get_spectrum_hires
	except AttributeError:  # older libphazor build
		get_spectrum_spectrogram = aud.get_spectrum

	aud.get_level_peak_l.restype = ctypes.c_float
	aud.get_level_peak_r.restype = ctypes.c_float

	active_timer = Timer()
	startup_step("bindings")

	scan_device()
	startup_step("scan_device")
	ff_run = FFRun(tauon)
	startup_step("FFRun")

	if sys.platform == "win32":
		FUNCTYPE = WINFUNCTYPE
	else:
		FUNCTYPE = CFUNCTYPE
	start_callback = FUNCTYPE(c_int, c_char_p, c_int, c_int)(ff_run.start)
	read_callback = FUNCTYPE(c_int, c_void_p, c_int)(ff_run.read)
	close_callback = FUNCTYPE(c_void_p)(ff_run.close)
	device_unavailable_callback = FUNCTYPE(c_void_p)(pause_when_device_unavailable)
	aud.set_callbacks(start_callback, read_callback, close_callback, device_unavailable_callback)
	startup_step("set_callbacks")

	cachement = tauon.cachement
	feeder = StreamFeeder(tauon, aud)
	startup_step("StreamFeeder")
	tauon.stream_feeder = feeder  # the console graph reads download stats from here
	stream_unsupported: set[int] = set()  # tracks that failed direct streaming this session
	# Track whose stream failed for lack of a connection: its next open goes
	# through the download path, which reports the problem, and later ones stream again
	stream_skip_once: int | None = None
	loaded_track_streamed = False
	# The loaded track plays from a DASH manifest through FFmpeg, which seeks itself
	loaded_track_manifest = False
	# The loaded file was still downloading when it was opened, so playback can
	# catch up with the download and wait for it, as a stream does
	loaded_track_growing = False
	# PHAzOR hasn't been told yet that the download has finished
	growing_unfinished = False
	# The download the loaded file was growing from gave up before the end
	download_failed = False
	# Paused where the connection was lost, with PHAzOR stopped. This thread has to
	# stay around for the play command that picks it up again.
	holding_place = False
	lost_connection_title = _("Lost the connection to the server")
	# Absent on PHAzOR builds that can't say a stream was given up
	stream_failed = getattr(aud, "stream_failed", None)
	if stream_failed is not None:
		stream_failed.restype = ctypes.c_int
		stream_failed.argtypes = ()
	# Absent on PHAzOR builds that take the end of a partial file as the end of the track
	set_growing = getattr(aud, "set_load_growing", None)
	set_file_complete = getattr(aud, "set_file_complete", None)
	if set_growing is not None and set_file_complete is not None:
		set_growing.restype = None
		set_growing.argtypes = (ctypes.c_int,)
		set_file_complete.restype = None
		set_file_complete.argtypes = ()
	else:
		set_growing = None

	set_kbps = getattr(aud, "set_load_kbps", None)
	if set_kbps is not None:
		set_kbps.restype = None
		set_kbps.argtypes = (ctypes.c_int,)

	def set_load_net(n: int, growing: bool = False, kbps: int = 0) -> bool:
		"""Say how the next file given to PHAzOR is to be read: as a network
		stream (at kbps, if known), or as a local file that is still
		downloading. Returns whether PHAzOR will treat it as still downloading."""
		if feeder.enabled:
			aud.set_load_net(n)
			feeder.expect_net(bool(n))
		if set_kbps is not None:
			set_kbps(int(kbps or 0) if n else 0)
		if set_growing is None:
			return False
		set_growing(1 if growing else 0)
		return growing

	# How much decoded audio phazor holds back before starting, in frames.
	# Radio gets a bigger cushion than the default: a live stream can't be
	# re-read, so an underrun is a dropout rather than a moment's wait.
	default_min_buffer = 30000
	min_buffer_frames = default_min_buffer

	def set_min_buffer(frames: int) -> None:
		nonlocal min_buffer_frames
		if frames != min_buffer_frames:
			min_buffer_frames = frames
			aud.config_set_min_buffer(frames)

	def radio_ended() -> None:
		"""Stop a station that stopped sending audio, saying why."""
		started = pctl.playing_time > 3
		pctl.stop()
		if not gui.message_box:
			if started:
				tauon.show_message(
					_("The station stopped streaming"), _("The connection may have dropped. Press play to try again."),
					mode="warning")
			else:
				tauon.show_message(
					_("Couldn't play the station"), _("Check the address and your connection."), mode="warning")

	def update_prefetch_target(opening: TrackClass | None = None) -> None:
		"""Point the feeder and the network art at the track after the current one.
		Before a gapless handover completes the queue hasn't moved on, so the track
		after the current one can be the one opening; its audio is never worth
		prefetching, but its art is wanted soon."""
		feeding = feeder.enabled and prefs.network_stream
		net_art = getattr(getattr(tauon, "album_art_gen", None), "net_art", None)
		if not feeding and net_art is None:
			return
		try:
			nxt = pctl.advance(dry=True)
			track = pctl.get_track(nxt) if nxt is not None else None
			if net_art is not None:
				net_art.set_prefetch(track, needed=(pctl.playing_object(), opening))
			if feeding:
				feeder.set_prefetch(None if track is opening else track)
		except Exception:
			logging.exception("Failed to set prefetch target")

	def current_audio_buffered() -> bool:
		"""Whether the loaded track's audio is safe enough to download other things
		alongside: local or complete, or buffered as far ahead as the audio prefetch waits for"""
		if loaded_track is None:
			return False
		if not loaded_track.is_network:
			return True
		ahead = feeder.prefetch_trigger_ahead
		if loaded_track_streamed:
			gen, offset, size = feeder.fed_state
			if gen != aud.net_generation():
				return False
			return (size > 0 and offset >= size) or feeder._buffered_ahead(offset, size) >= ahead
		if growing_unfinished:
			percent = pctl.buffering_percent
			return percent >= 100 or percent / 100 * pctl.playing_length - pctl.decode_time >= ahead
		return True

	def set_native_output_compressor() -> None:
		compressor_wanted = output_compressor_wanted()
		pctl.output_compression_enabled = compressor_wanted
		if replaygain_live_controls:
			aud.replaygain_set_compressor(1 if compressor_wanted else 0)
		if not compressor_wanted:
			pctl.output_compression_active = False
			pctl.output_compression_reduction_db = 0

	def apply_live_replaygain(track_object: TrackClass | None) -> None:
		multiplier = calc_rg(track_object)
		if not replaygain_live_controls:
			return
		# Enable protection before raising gain; lower gain before disabling it.
		if output_compressor_wanted():
			set_native_output_compressor()
			aud.replaygain_set_live(ctypes.c_float(multiplier))
		else:
			aud.replaygain_set_live(ctypes.c_float(multiplier))
			set_native_output_compressor()

	def prepare_replaygain(track_object: TrackClass | None) -> float:
		set_native_output_compressor()
		return calc_rg(track_object)

	# aud.config_set_samplerate(prefs.samplerate)
	aud.config_set_resample_quality(prefs.resample)

	set_config()
	set_native_output_compressor()
	startup_step("set_config")
	logging.debug(f"PHAzOR startup: {', '.join(startup_steps)}")
	# Loop passes until the first command, reported with it
	startup_passes: int | None = 0

	stall_timer = Timer()
	wall_timer = Timer()
	radio_dry_timer = Timer()

	chrome_update = 0
	chrome_cool_timer = Timer()
	chrome_mode = False

	# Absent on PHAzOR builds without direct DSD support
	dsd_direct_failed = getattr(aud, "get_dsd_direct_failed", None)
	dsd_direct_active = getattr(aud, "get_dsd_direct_active", None)

	while True:
		# logging.error(aud.print_status())
		time.sleep(0.016)
		if startup_passes is not None:
			startup_passes += 1
		if tauon.player4_state == PlayerState.PAUSED:
			time.sleep(0.05)
		if tauon.player4_state != PlayerState.STOPPED or tauon.chrome_mode or holding_place:
			active_timer.set()
		if active_timer.get() > 7:
			aud.stop()
			note_open()
			aud.phazor_shutdown()
			break

		if growing_unfinished and cachement.downloading is not loaded_track:
			# Finished or given up: what's on disk is all there will be
			set_file_complete()
			growing_unfinished = False
			download_failed = cachement.failed_download is loaded_track

		# The next track's art downloads once this one's audio is safe
		net_art = getattr(getattr(tauon, "album_art_gen", None), "net_art", None)
		if net_art is not None and net_art.gate_waiting() and current_audio_buffered():
			net_art.open_gate()

		# Level meter
		apply_playback_speed()
		run_levels()

		# PHAzOR latches a flag if a device turned down a direct DSD stream. It
		# has already dropped the track back to PCM by then, so this is only to
		# say why, and it reports once rather than on every DSD track.
		if dsd_direct_failed is not None and dsd_direct_failed():
			tauon.show_message(
				_("This device does not accept direct DSD"),
				_("Playing as PCM instead. Turn the setting off and on again to retry."),
				mode="warning")

		if chrome_mode:
			if tauon.chrome is None:
				logging.critical("This should not happen, tauon.chrome was None")
				return
			if pctl.playerCommandReady:
				command = pctl.playerCommand
				# logging.info(command)
				subcommand = pctl.playerSubCommand
				pctl.playerSubCommand = ""
				pctl.playerCommandReady = False

				if command == "endchrome":
					chrome_mode = False
					tauon.player4_state = PlayerState.STOPPED
					pctl.playing_time = 0
					pctl.decode_time = 0
					pctl.stop()
					continue
				if command == "open":
					target_object = pctl.target_object
					if tauon.player4_state == PlayerState.PLAYING:
						t, pid, s, d = tauon.chrome.update()
						# logging.info((t, d))
						# logging.info(d - t)

						if d and t and 1 < d - t < 5:
							# logging.info("Enqueue next chromecast")
							if not chrome_start(target_object.index, enqueue=True, t=pctl.start_time_target):
								continue
							chrome_cool_timer.set()
							time.sleep(d - t)
							if pctl.commit:
								pctl.advance(quiet=True, end=True)
								pctl.commit = None
							continue

					if not chrome_start(target_object.index, t=pctl.start_time_target):
						continue
					chrome_cool_timer.set()
					if pctl.commit:
						pctl.advance(quiet=True, end=True)
						pctl.commit = None
					tauon.player4_state = PlayerState.PLAYING
				if command == "pauseon":
					tauon.chrome.pause()
					tauon.player4_state = PlayerState.PAUSED
				if command == "pauseoff":
					tauon.chrome.play()
					tauon.player4_state = PlayerState.PLAYING
				if command == "volume" and not prefs.volume_locked:
					tauon.chrome.volume(round(pctl.player_volume / 100, 3))
					tauon.player4_state = PlayerState.PLAYING
				if command == "seek":
					tauon.chrome.seek(float(round(pctl.new_time + pctl.start_time_target, 2)))
					chrome_cool_timer.set()
					pctl.playing_time = pctl.new_time
					pctl.decode_time = pctl.playing_time
				if command == "seteq":
					apply_eq_settings()
					set_native_output_compressor()
				if command == "setbs2b":
					apply_bs2b_settings()
				if command == "stop":
					tauon.player4_state = PlayerState.STOPPED
					tauon.chrome.stop()

			if tauon.player4_state == PlayerState.PLAYING:
				if chrome_update > 0.8 and chrome_cool_timer.get() > 2.5:
					t, pid, s, d = tauon.chrome.update()
					pctl.playing_time = t - pctl.start_time_target
					pctl.decode_time = t - pctl.start_time_target
					player_timer.hit()
					chrome_update = 0

				add_time = player_timer.hit()
				add_time = min(add_time, 2)
				chrome_update += add_time
				pctl.a_time += add_time
				tauon.lfm_scrobbler.update(add_time)
				pctl.total_playtime += add_time
				if len(pctl.track_queue) > 0 and 2 > add_time > 0:
					tauon.star_store.add(pctl.track_queue[pctl.queue_step], add_time)

				pctl.test_progress()

			time.sleep(0.1)
			continue

		# Feed the visualisers once per loop iteration, independent of command
		# handling. run_vis() used to run only in the play branch below (via
		# track() / the URL_STREAM path), so a burst of commands would keep
		# taking the command branch and starve it — most visibly, holding the
		# volume bar fires a "volume" command every frame, which froze the
		# spectrogram scroll. Chrome playback already returned above, so this
		# only covers local output.
		if tauon.player4_state in (PlayerState.PLAYING, PlayerState.URL_STREAM):
			run_vis()

		# Volume is handled before the command branch for the same reason the
		# visualisers are: dragging the volume bar queues a "volume" command
		# every frame, and taking the command branch for each of them means
		# the playback branch below never runs, so track() never advances
		# pctl.playing_time. The seek bar froze while the bar was held, and
		# since track() clamps a catch-up to 2s (and only resyncs to the real
		# position when it is out by less than 5s) the lost time was never
		# made up — the position stayed wrong for the rest of the track.
		if pctl.playerCommandReady and pctl.playerCommand == "volume":
			pctl.playerCommand = ""
			pctl.playerCommandReady = False
			aud.ramp_volume(int(pctl.output_volume), 750)

		# Command processing
		if pctl.playerCommandReady:
			command = pctl.playerCommand
			subcommand = pctl.playerSubCommand
			if startup_passes is not None:
				logging.debug(
					f"PHAzOR first command '{command}' at {(time.monotonic() - startup_wall) * 1000:.0f} ms "
					f"(cpu {(time.thread_time() - startup_cpu) * 1000:.0f}), after {startup_passes} loop passes")
				startup_passes = None
			if command in ("open", "pauseoff", "stop", "runstop", "url", "unload"):
				if holding_place and gui.message_box and gui.message_text == lost_connection_title:
					# Acted on, so it needn't stay up
					gui.message_box = False
				holding_place = False
			pctl.playerSubCommand = ""
			pctl.playerCommandReady = False
			# logging.info(command)

			if command == "startchrome":
				aud.stop()
				note_open()
				if tauon.player4_state == PlayerState.PLAYING:
					if not chrome_start(loaded_track.index, t=pctl.playing_time):
						chrome_mode = True
						continue
				chrome_mode = True

			if command == "reload":
				set_config()
				# Target bit-perfect may have changed the gain, speed or compressor
				apply_live_replaygain(loaded_track)
				apply_playback_speed()
				# and the volume, which fades to its new level rather than jumping
				aud.ramp_volume(int(pctl.output_volume), 750)
			if command == "set-device":
				set_config(set_device=True)
			if command == "replaygain":
				apply_live_replaygain(loaded_track)

			if command == "url":
				pctl.download_time = 0
				set_min_buffer(int(prefs.samplerate * 1.5))
				if not tauon.radiobox.run_proxy:
					set_load_net(0)
					note_open()
					aud.start(pctl.url.encode(), 0, 0, ctypes.c_float(prepare_replaygain(None)))
					tauon.player4_state = PlayerState.URL_STREAM
					player_timer.hit()
					radio_dry_timer.set()
				elif tauon.stream_proxy.wait_for_audio():
					aud.config_set_feed_samplerate(prefs.samplerate)
					set_load_net(0)
					note_open()
					aud.start(b"RAW FEED", 0, 0, ctypes.c_float(prepare_replaygain(None)))
					tauon.player4_state = PlayerState.URL_STREAM
					player_timer.hit()
					radio_dry_timer.set()
				else:
					logging.warning(f"Radio stream produced no audio: {tauon.stream_proxy.state_log()}")
					tauon.stream_proxy.stop()
					pctl.playerCommand = "stop"
					pctl.playerCommandReady = True

			if command == "open":
				download_failed = False
				set_min_buffer(default_min_buffer)
				if tauon.player4_state == PlayerState.PAUSED:
					aud.set_volume(int(pctl.output_volume))

				stall_timer.set()
				pctl.download_time = 0
				target_object = pctl.target_object
				if not target_object:
					logging.exception("This shouldn't happen, target_object was None")
					continue
				target_path = target_object.fullpath
				subtrack = target_object.subtrack
				aud.set_subtrack(subtrack)

				logging.info(
					f"Open - requested start was {(pctl.start_time_target + pctl.jump_time)} ({pctl.start_time_target})"
				)
				try:
					logging.info(f"Extension: {target_path.split('.')[-1]}")
				except Exception:
					logging.exception("Failed to get extension - maybe file name does not have any dots?")

				stream_url: str | None = None
				# A local DASH manifest that FFmpeg plays, fetching segments as it goes
				manifest_path: str | None = None
				# Whether the file is one still being downloaded
				target_growing = False
				if target_object.is_network:
					if target_object.file_ext == "SPTY":
						logging.warning("This network source is no longer supported")
						target_object.found = False
						pctl.playing_state = PlayingState.STOPPED
						pctl.jump_time = 0.0
						continue

					# Prefer an already complete local copy (cache or transcode)
					instant = cachement.get_local_instant(target_object)

					# Segmented TIDAL streams, such as hi-res, are neither streamed nor downloaded
					if instant is None and target_object.file_ext == "TIDAL":
						try:
							resolved, _params = pctl.get_url(target_object)
						except Exception:
							logging.exception("Failed to resolve track URL")
							resolved = None
						if is_manifest(resolved):
							manifest_path = resolved

					# A live transcode can't take range requests, so it's downloaded while playing
					skip_stream = stream_skip_once == target_object.index
					stream_skip_once = None
					if instant is None and manifest_path is None and feeder.enabled and prefs.network_stream \
							and target_object.index not in stream_unsupported and not skip_stream \
							and not pctl.transcode_bitrate(target_object):
						# Prefetched start: stream from its URL so it can be injected
						stream_url = feeder.claim_prefetch(target_object)
						network_url = None
						params = None
						if stream_url is None:
							try:
								network_url, params = pctl.get_url(target_object)
							except Exception:
								logging.exception("Failed to resolve track URL")
						if isinstance(network_url, str) and network_url.startswith("http"):
							if params:
								req = PreparedRequest()
								req.prepare_url(network_url, params)
								stream_url = req.url
							else:
								stream_url = network_url

					if instant:
						target_path = instant
					elif manifest_path:
						logging.info("Playing a segmented stream from its manifest")
						target_path = manifest_path
					elif stream_url:
						# Stream directly; phazor pulls the data through the feeder
						logging.info("Direct stream network track")
						target_path = stream_url
						# With the persistent cache enabled, also save the
						# stream to disk if it downloads fully (tmp_cache off
						# means the persistent cache is selected)
						if not prefs.tmp_cache:
							feeder.request_cache(target_object, stream_url)
						sink = tauon.waveforms.begin_stream(target_object, stream_url)
						if sink is not None:
							feeder.tee_stream(stream_url, sink)
					else:
						while True:
							status, path = cachement.get_file(target_object)

							if status in (0, 2):
								break
							# status 1: the track is uncached and downloading,
							# show buffering immediately
							if gui.buffering is False:
								gui.buffering_text = ""
								pctl.buffering_percent = 0
								gui.buffering = True
								gui.request_frame()
								tauon.wake()
							if cachement.ready == target_object and pctl.start_time_target + pctl.jump_time == 0.0:
								break
							time.sleep(0.05)
							# logging.info(status)

						gui.buffering = False
						gui.request_frame()
						tauon.wake()

						if status == 2:
							logging.info("Could not locate resource")
							target_object.found = False
							pctl.playing_state = PlayingState.STOPPED
							pctl.jump_time = 0.0
							# pctl.advance(inplace=True, play=True)
							continue
						target_path = path
						target_growing = status == 1 and cachement.downloading is target_object

				# A cached copy loses the .bin name FFmpeg needs to read a CD image raw
				elif prefs.precache and not is_cdda_image(target_object.fullpath):
					timer = Timer()
					timer.set()
					while True:
						status, path = cachement.get_file(target_object)
						if status in (0, 2):
							break
						if timer.get() > 0.25 and gui.buffering is False:
							gui.buffering_text = ""
							pctl.buffering_percent = 0
							gui.buffering = True
							gui.request_frame()
							tauon.wake()

						time.sleep(0.05)

					gui.buffering = False
					gui.request_frame()
					tauon.wake()

					if status == 2:
						target_object.found = False
						pctl.playing_state = PlayingState.STOPPED
						pctl.jump_time = 0.0
						if _handle_load_failure():
							continue
						pctl.advance(inplace=True, play=True)
						continue
					target_path = path

				if stream_url is None and not os.path.isfile(target_path):
					target_object.found = False
					if not target_object.is_network:
						pctl.playing_state = PlayingState.STOPPED
						pctl.jump_time = 0.0
						if _handle_load_failure():
							continue
						pctl.advance(inplace=True, play=True)
					continue
				_consecutive_load_failures = 0
				if not target_object.found:
					pctl.reset_missing_flags()

				# Tell the feeder which track to prefetch next, so its start
				# can be injected straight into the buffer when it plays
				update_prefetch_target(opening=target_object)

				length: float = 0
				remain: float = 0
				position: float = 0

				if target_path and target_object and stream_url is None and target_object.length == 0 and not target_object.is_cue:
					logging.info("Track has duration of 0, scanning file")
					temp = tauon.TrackClass()
					temp.fullpath = target_path
					tauon.tag_scan(temp)
					target_object.length = temp.length
					if pctl.playing_object() is target_object:
						pctl.playing_length = target_object.length
					del temp

				if (
					tauon.player4_state == PlayerState.PLAYING
					and not pctl.start_time_target
					and not pctl.jump_time
					and loaded_track
				):
					length = aud.get_length_ms() / 1000
					position = aud.get_position_ms() / 1000
					remain = length - position

					# TODO(Martin): The GUI logger does not support multiline
					# logging.info(f"{loaded_track.title} -> {target_object.title}\nlength: {length!s}\nposition: {position!s}\nWe are {remain!s} from end")
					logging.info(f"{loaded_track.title} -> {target_object.title}")
					logging.info(f" --- length: {length!s}")
					logging.info(f" --- position: {position!s}")
					logging.info(f" --- We are {remain!s} from end")

					# Directly streamed tracks report an accurate duration from
					# the decoder; the metadata fallback is for the legacy
					# cache path where the file may still be growing
					if (loaded_track.is_network and not loaded_track_streamed) or length == 0:
						logging.warning("Phazor did not respond with a duration")
						length = loaded_track.length
						remain = length - position

					# Nothing is left to join on to, whatever the stated length says
					if backend_finished():
						remain = 0

				fade = 0
				error = False
				target_gapless_ready = (
					not target_object.is_network
					or stream_url is not None
					or manifest_path is not None
					or cachement.get_file_cached_only(target_object) is not None
					or cachement.get_local_instant(target_object) is not None
				)
				# A gapless handover swaps decoders underneath a buffer that is
				# still playing. Raw DSD cannot cross one: the outgoing track's
				# 1 bit stream is still queued, and the device has to be
				# re-negotiated whenever DSD is on either side of the join. Send
				# those through the ordinary stop/start path instead.
				dsd_boundary = dsd_direct_active is not None and (
					bool(dsd_direct_active())
					or (prefs.dsd_direct and target_object.file_ext.lower() in DSD_FORMATS)
				)
				if (
					tauon.player4_state == PlayerState.PLAYING
					and length
					and position
					and not pctl.start_time_target
					and not pctl.jump_time
					and loaded_track
					and 0 < remain < 5.5
					and not loaded_track.is_cue
					and target_gapless_ready
					and not dsd_boundary
					and subcommand != "now"
				):
					logging.info("Transition gapless")

					transition_timer = Timer()
					transition_time = 0.0
					# remain counts to the end being handed to the device; the
					# listener reaches it output_delay() later. How far the new
					# track has been handed when the UI switches over.
					past_join = 0.0

					if loaded_track and loaded_track.file_ext.lower() in tauon.formats.GME:
						# GME formats dont have a physical end so we don't do gapless.
						# Stop once the end has been heard.
						while transition_time <= remain + output_delay() * applied_rate:
							apply_playback_speed()
							transition_time += transition_timer.hit() * applied_rate
							if pctl.commit:
								track(end=False)
							time.sleep(0.016)
							run_vis()
							run_levels()
						aud.stop()

					# Only complete files get this far, see target_gapless_ready
					set_load_net(1 if stream_url else 0, kbps=target_object.bitrate)
					note_open(*player_paths, target_path)
					aud.next(
						target_path.encode(),
						int((pctl.start_time_target + pctl.jump_time) * 1000),
						ctypes.c_float(prepare_replaygain(target_object)),
					)

					cont = False
					check_timer = Timer()
					check_timer.set()
					transition_timer.set()
					while True:
						apply_playback_speed()
						elapsed = transition_timer.hit()
						if tauon.player4_state != PlayerState.PAUSED:
							transition_time += elapsed * applied_rate
							# Switch over when the join is heard
							if transition_time > remain + output_delay() * applied_rate:
								past_join = transition_time - remain
								break
						if pctl.commit and tauon.player4_state == PlayerState.PLAYING:
							track(end=False)
						time.sleep(0.016)
						# Keep the visualisers fed while parked here for the
						# playout of the outgoing track — the top-of-loop
						# run_vis()/run_levels() calls don't run again until the
						# transition completes, which froze the spectrum and
						# starved the spectrogram queue for several seconds.
						run_vis()
						run_levels()
						if pctl.playerCommandReady and pctl.playerCommand in ("open", "stop"):
							logging.info("JANK")
							pctl.commit = None
							break
						if pctl.playerCommandReady and pctl.playerCommand == "seek":
							logging.info("Seek revert gapless")
							pctl.commit = None
							pctl.jump(loaded_track.index, jump=True)
							pctl.jump_time = pctl.new_time
							pctl.playing_time = pctl.new_time
							pctl.decode_time = pctl.new_time
							cont = True
							break
						if pctl.playerCommandReady and pctl.playerCommand == "pauseon":
							pctl.playerCommandReady = False
							tauon.player4_state = PlayerState.PAUSED
							pctl.playerCommand = ""
							aud.pause()
						if pctl.playerCommandReady and pctl.playerCommand == "pauseoff":
							pctl.playerCommandReady = False
							tauon.player4_state = PlayerState.PLAYING
							pctl.playerCommand = ""
							aud.resume()
							player_timer.set()
						if pctl.playerCommandReady and pctl.playerCommand == "volume":
							aud.ramp_volume(int(pctl.output_volume), 750)
							pctl.playerCommandReady = False
							pctl.playerCommand = ""
						if pctl.playerCommandReady and pctl.playerCommand == "replaygain":
							apply_live_replaygain(loaded_track)
							if replaygain_live_controls:
								pending_multiplier = calc_rg(target_object, update_status=False)
								aud.replaygain_set_pending(ctypes.c_float(pending_multiplier))
							pctl.playerCommandReady = False
							pctl.playerCommand = ""

						if tauon.player4_state == PlayerState.PLAYING and check_timer.get() > 0.5:
							check_timer.set()
							abort_gapless = False
							if pctl.stop_mode in (1, 3):
								abort_gapless = True
							elif pctl.stop_mode in (2, 4) and pctl.commit:
								tr = pctl.playing_object()
								tr2 = pctl.get_track(pctl.commit)
								if tr and tr2 and (tr.parent_folder_path, tr.album) != (tr2.parent_folder_path, tr2.album):
									abort_gapless = True

							queue_override = pctl.queue_plays_at_end()
							deterministic_next = queue_override or not pctl.random_mode
							if not abort_gapless and pctl.commit and deterministic_next:
								next_commit = pctl.advance(quiet=True, end=True, dry=True)
								repeat_self_commit = (
									subcommand == "repeat"
									and pctl.commit == loaded_track.index
									and target_object.index == loaded_track.index
									and not queue_override
								)
								if next_commit != pctl.commit and not repeat_self_commit:
									abort_gapless = True

							if abort_gapless:
								resume_time = pctl.playing_time
								logging.info("Queue or stop mode revert gapless")
								pctl.abort_gapless_transition(loaded_track, resume_time)
								cont = True
								break

					if cont:
						continue
					if pctl.commit is not None:
						pctl.playing_time = 0
						pctl.decode_time = 0
						match = pctl.commit
						if match == loaded_track.index and subcommand == "repeat":
							pctl.update_change()
						else:
							pctl.advance(quiet=True, end=True)
						pt = pctl.playing_object()
						if pt and pt.index != match:
							logging.info("MISSFIRE")
							pctl.play_target()
							continue
						if pctl.playerCommandReady and pctl.playerCommand == "open":
							pctl.playerCommandReady = False
							pctl.playerCommand = ""

					# The queue has moved on now, so the real next track is known
					update_prefetch_target()

					loaded_track = target_object
					loaded_track_streamed = stream_url is not None
					loaded_track_manifest = manifest_path is not None
					loaded_track_growing = growing_unfinished = False
					# The outgoing file was let go at the join
					note_open(target_path)
					# Where backend_position() has the new track by now
					pctl.playing_time = pctl.jump_time + past_join
				else:
					if pctl.commit and subcommand != "repeat":
						pctl.advance(quiet=True, end=True)
						pctl.commit = None
						continue

					if tauon.player4_state == PlayerState.PLAYING and prefs.use_jump_crossfade and not prefs.bit_perfect:
						fade = 1

					logging.info("Transition jump")
					# An uncached network stream isn't ready to play yet; show
					# buffering immediately and keep it until the play loop sees
					# the decoder has filled (is_buffering() clears).
					if stream_url and gui.buffering is False:
						gui.buffering = True
						gui.buffering_text = ""
						pctl.buffering_percent = 0
						gui.request_frame()
						tauon.wake()
					target_growing = set_load_net(
						1 if stream_url else 0, growing=target_growing, kbps=target_object.bitrate)
					note_open(target_path)
					aud.start(
						target_path.encode(errors="surrogateescape"),
						int((pctl.start_time_target + pctl.jump_time) * 1000),
						fade,
						ctypes.c_float(prepare_replaygain(target_object)),
					)
					loaded_track = target_object
					loaded_track_streamed = stream_url is not None
					loaded_track_manifest = manifest_path is not None
					loaded_track_growing = growing_unfinished = target_growing
					pctl.playing_time = pctl.jump_time
					if pctl.commit is not None and subcommand == "repeat":
						# A repeat restarting the track, as the gapless path reports it
						pctl.update_change()
					if pctl.jump_time:
						while aud.get_result() == 0:
							if stream_url and pctl.playerCommandReady and pctl.playerCommand in ("stop", "open"):
								break
							time.sleep(0.016)
							run_vis()
						aud.set_position_ms(int(pctl.jump_time * 1000))

					# Restart track is failed to load (for some network tracks) (broken with gapless loading)
					stream_fallback = False
					buff_timer = Timer()
					while True:
						r = aud.get_result()
						if r == 1:
							break
						if r == 2:
							if stream_url:
								# Direct streaming didn't work out; fall back
								# to the legacy download-to-cache path
								logging.warning("Direct stream failed, falling back to download")
								if feeder.last_failure_transient:
									stream_skip_once = target_object.index
								else:
									stream_unsupported.add(target_object.index)
								pctl.playerCommand = "open"
								pctl.playerCommandReady = True
								stream_fallback = True
								break
							if loaded_track.is_network:
								pctl.buffering_percent = 0
								gui.buffering = True
								gui.buffering_text = ""

								# while dm.request(loaded_track, whole=True) == "wait":
								# 	time.sleep(0.05)
								# 	if pctl.playerCommandReady:
								# 		break
								logging.info("Retry start file")
								loaded_track_growing = growing_unfinished = set_load_net(0, growing=target_growing)
								note_open(target_path)
								aud.start(
									target_path.encode(),
									int((pctl.start_time_target + pctl.jump_time) * 1000),
									fade,
									ctypes.c_float(prepare_replaygain(target_object)),
								)
								gui.buffering = False
								player_timer.set()
								break
							aud.stop()
							note_open()
							if not gui.message_box:
								tauon.show_message(_("Error loading track"), mode="warning")
							error = True
							break
						if stream_url:
							# Keep commands responsive if the network stalls during load
							if pctl.playerCommandReady and pctl.playerCommand in ("stop", "open"):
								logging.info("Command received while stream loading, cancel load")
								aud.stop()
								note_open()
								error = True
								break
							if buff_timer.get() > 0.25 and gui.buffering is False:
								gui.buffering_text = ""
								pctl.buffering_percent = 0
								gui.buffering = True
								gui.request_frame()
								tauon.wake()
						time.sleep(0.016)
						run_vis()

					# For a successful direct stream, the decoder has loaded but
					# the PCM buffer may still be filling; leave the buffering
					# flag for the play loop to clear once is_buffering() reports
					# ready. Clear now for non-streamed tracks (ready already) or
					# if the load errored/aborted (the play loop won't run).
					if gui.buffering and (error or not loaded_track_streamed):
						gui.buffering = False
						gui.request_frame()
						tauon.wake()
					if stream_fallback:
						continue

					tauon.player4_state = PlayerState.PLAYING
					if error:
						tauon.player4_state = PlayerState.STOPPED

				player_timer.set()
				pctl.jump_time = 0.0
				pctl.backend_ended = False
				if loaded_track.length == 0 or loaded_track.file_ext.lower() in tauon.formats.MOD:
					i = 0
					t = 0
					while t == 0:
						time.sleep(0.3)
						t = aud.get_length_ms() / 1000
						i += 1
						if i > 9:
							break
					loaded_track.length = t
					if loaded_track.length != 0:
						pctl.playing_length = loaded_track.length
						gui.request_tracklist_redraw()
					else:
						logging.warning("Could not get a duration, playing until the end of the file")

				pctl.commit = None
				stall_timer.set()
				wall_timer.force_set(3)

			if command == "seek":
				if tauon.player4_state != PlayerState.STOPPED:
					if loaded_track.is_network and loaded_track_manifest:
						# The segment links expire, so after a while this rewrites the manifest with fresh ones
						try:
							pctl.get_url(loaded_track)
						except Exception:
							logging.exception("Failed to refresh the stream manifest")
						aud.seek(int((pctl.new_time + pctl.start_time_target) * 1000), prefs.pa_fast_seek)
					elif loaded_track.is_network and loaded_track_streamed:
						# Direct streams seek natively; the decoder requests
						# the byte range it needs through the feeder. Show the
						# buffering state right away — the play loop freezes the
						# clock and clears this once the new position has filled.
						aud.seek(int((pctl.new_time + pctl.start_time_target) * 1000), prefs.pa_fast_seek)
						if gui.buffering is False:
							gui.buffering = True
							gui.buffering_text = ""
							gui.request_frame()
							tauon.wake()
					elif loaded_track.is_network:  # and loaded_track.fullpath.endswith(".ogg"):
						timer = Timer()
						timer.set()
						i = 0
						while True:
							status, path = cachement.get_file(loaded_track)
							if status == 1:
								per = (pctl.new_time / loaded_track.length) * 100
								if per < 1:
									break
								if pctl.buffering_percent - per > 5:
									break
							if status in (0, 2):
								break
							if timer.get() > 0.25 and gui.buffering is False:
								gui.buffering_text = ""
								pctl.buffering_percent = 0
								gui.buffering = True
								gui.request_frame()
								tauon.wake()
							if i * 0.05 > 2:
								aud.pause()
							if pctl.playerCommandReady:
								break

							time.sleep(0.05)
							i += 1

						gui.buffering = False
						gui.request_frame()
						tauon.wake()
						if pctl.playerCommandReady:
							continue

						if status == 2:
							loaded_track.found = False
							pctl.playing_state = PlayingState.STOPPED
							pctl.jump_time = 0.0
							pctl.stop()
							continue

						# The vorbis decoder doesn't like appended files
						loaded_track_growing = growing_unfinished = set_load_net(
							0, growing=status == 1 and cachement.downloading is loaded_track)
						download_failed = False
						note_open(path)
						aud.start(
							path.encode(),
							int((pctl.new_time + pctl.start_time_target) * 1000),
							0,
							ctypes.c_float(prepare_replaygain(loaded_track)),
						)
						while aud.get_result() == 0:
							time.sleep(0.01)
						# If the player was paused, keep the audio paused
						if tauon.player4_state == PlayerState.PAUSED:
							aud.pause()
					else:
						aud.seek(int((pctl.new_time + pctl.start_time_target) * 1000), prefs.pa_fast_seek)

					pctl.playing_time = pctl.new_time

				pctl.decode_time = pctl.playing_time
				wall_timer.set()
				player_timer.set()

			# "volume" is consumed before the command branch, see above.

			if command == "seteq":
				apply_eq_settings()
				set_native_output_compressor()
			if command == "setbs2b":
				apply_bs2b_settings()

			if command == "runstop":
				length = aud.get_length_ms() / 1000
				position = aud.get_position_ms() / 1000
				remain = length - position
				# logging.info("length: " + str(length))
				# logging.info("position: " + str(position))
				# logging.info("We are %s from end" % str(remain))
				time.sleep(3)
				command = "stop"

			if command == "stop":
				if prefs.use_pause_fade and tauon.player4_state != PlayerState.URL_STREAM:
					if pctl.output_volume > 5:
						speed = fade_time / (int(pctl.output_volume) / 100)
					else:
						speed = fade_time / (5 / 100)

					aud.ramp_volume(0, int(speed))
					time.sleep((fade_time + 100) / 1000)

				tauon.player4_state = PlayerState.STOPPED
				pctl.playing_time = 0
				pctl.replaygain_applied = False
				pctl.output_compression_active = False
				pctl.output_compression_reduction_db = 0
				aud.stop()
				note_open()
				time.sleep(0.1)
				aud.set_volume(int(pctl.output_volume))

				# Clear any buffering indicator; the play loop will not run now
				if gui.buffering:
					gui.buffering = False
					gui.request_frame()
					tauon.wake()

				if subcommand == "return":
					pctl.playerSubCommand = "stopped"
					# pctl.playerCommandReady = True

			if command == "pauseon":
				if prefs.use_pause_fade:
					if pctl.output_volume > 5:
						speed = fade_time / (int(pctl.output_volume) / 100)
					else:
						speed = fade_time / (5 / 100)

					aud.ramp_volume(0, int(speed))
					pctl.playing_time += (fade_time + 100) / 1000 * applied_rate
					time.sleep((fade_time + 100) / 1000)
				aud.pause()
				tauon.player4_state = PlayerState.PAUSED

			if command == "pauseoff":
				if tauon.player4_state == PlayerState.STOPPED:
					t = pctl.playing_time
					pctl.play_target()
					pctl.jump_time = t
					pctl.playing_time = t
					pctl.decode_time = t
				else:
					player_timer.set()
					if prefs.use_pause_fade:
						if pctl.output_volume > 5:
							speed = fade_time / (int(pctl.output_volume) / 100)
						else:
							speed = fade_time / (5 / 100)

						aud.ramp_volume(int(pctl.output_volume), int(speed))
					aud.resume()
					stall_timer.set()
					tauon.player4_state = PlayerState.PLAYING

			if command == "unload":
				if prefs.use_pause_fade:
					if pctl.output_volume > 5:
						speed = fade_time / (int(pctl.output_volume) / 100)
					else:
						speed = fade_time / (5 / 100)

					aud.ramp_volume(0, int(speed))
					time.sleep((fade_time + 100) / 1000)

				aud.stop()
				note_open()
				aud.phazor_shutdown()

				if cachement.audio_cache.exists():
					shutil.rmtree(cachement.audio_cache)

				pctl.playerCommand = "done"
				pctl.playerCommandReady = True
				break
		else:
			if tauon.player4_state == PlayerState.URL_STREAM:
				pctl.radio_progress()
				# run_vis() runs once per iteration at the top of the loop now.

				add_time = player_timer.hit()
				pctl.playing_time += add_time * applied_rate
				pctl.decode_time = pctl.playing_time

				buffering = aud.is_buffering()
				if gui.buffering != buffering:
					gui.buffering = buffering
					gui.request_frame()

				# A dropped station leaves nothing feeding the buffer, and
				# nothing signals the end of a raw feed the way a decoder
				# reaching the end of a track does. Left alone the player sits
				# there silently pretending to play, so stop once the stream
				# is gone and what was buffered has played out. Played
				# directly, FFmpeg ends and PHAzOR stops instead.
				if tauon.radiobox.load_connecting:
					# Changing station: the old stream has been stopped on purpose
					radio_dry_timer.set()
				elif tauon.radiobox.run_proxy:
					if aud.get_buffered_ms() > 0 or tauon.stream_proxy.download_running:
						radio_dry_timer.set()
					elif radio_dry_timer.get() > 1.5:
						logging.info(f"Radio stream ended: {tauon.stream_proxy.state_log()}")
						radio_ended()
				elif aud.get_result() == 0 or aud.get_status() != 2:
					# Still loading, or playing
					radio_dry_timer.set()
				elif radio_dry_timer.get() > 1.5:
					logging.info("Radio stream ended: FFmpeg stopped")
					radio_ended()

			if tauon.player4_state == PlayerState.PLAYING:
				if loaded_track_streamed or loaded_track_growing:
					# Surface buffering state if the network can't keep up, or a seek is waiting on it
					buffering = bool(aud.is_buffering()) or aud.get_status() == 3
					if gui.buffering != buffering:
						gui.buffering = buffering
						gui.buffering_text = ""
						gui.request_frame()
						tauon.wake()
				# PHAzOR stops once a stream is given up or a download fails, after playing what
				# it had. Left alone the clock would run on in silence to the track's nominal end.
				# Hold the place instead, so pressing play opens the track again from here.
				# Failures in the first seconds are retried by track().
				if (
					loaded_track is not None
					and not pctl.playerCommandReady
					and pctl.playing_time >= 7
					and aud.get_status() == 2
					and playback_cut_short()
				):
					logging.warning(f"Lost the connection {pctl.playing_time:.0f}s into the track")
					download_failed = False
					if cachement.error is loaded_track:
						# So that playing it again downloads it again
						cachement.error = None
					tauon.player4_state = PlayerState.STOPPED
					pctl.playing_state = PlayingState.PAUSED
					holding_place = True
					gui.buffering = False
					if not gui.message_box:
						tauon.show_message(lost_connection_title, _("Press play to carry on from here."), mode="warning")
					pctl.render_playlist()
					gui.request_frame()
					tauon.wake()
					continue
				track()
