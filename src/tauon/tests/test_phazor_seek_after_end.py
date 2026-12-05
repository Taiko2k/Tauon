# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com
# ruff: noqa: ANN001, ANN002
"""Seeking just after a track has played out in the phazor backend (#1906).

When the buffer drains at the end of a track the backend goes to STOPPED, but
the UI only finds out a moment later and still treats the track as playing. A
seek landing in that window used to be ignored, leaving the player "playing"
in silence. It now reloads the track at the seek point.

Needs a compiled phazor and a working output device, and is skipped without
either. Set PHAZOR_LIB to test a specific library build.
"""

from __future__ import annotations

import ctypes
import math
import os
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

PLAYING = 0
PAUSED = 1
STOPPED = 2
ENDING = 4

RATE = 44100
LENGTH_S = 1.5
BLOCK = 4096

_callbacks: list = []  # ctypes callbacks have to outlive the library that holds them


def _library_path() -> Path | None:
	override = os.environ.get("PHAZOR_LIB")
	if override:
		return Path(override)
	root = Path(__file__).resolve().parents[3]
	names = ("libphazor.dll",) if sys.platform == "win32" else ("libphazor.dylib", "libphazor.so")
	for name in names:
		path = root / "build" / name
		if path.is_file():
			return path
	return None


@pytest.fixture(scope="module")
def aud() -> ctypes.CDLL:
	if not os.environ.get("TAUON_TEST_AUDIO_DEVICE"):
		pytest.skip("opens a real audio device; set TAUON_TEST_AUDIO_DEVICE=1 to run")
	path = _library_path()
	if path is None or not path.is_file():
		pytest.skip("phazor is not built")
	lib = ctypes.CDLL(str(path))
	# FLAC is decoded natively, but phazor expects the FFmpeg callbacks to be set
	funcs = (
		ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_int)(lambda *_: 1),
		ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int)(lambda *_: 0),
		ctypes.CFUNCTYPE(ctypes.c_void_p)(lambda: None),
		ctypes.CFUNCTYPE(ctypes.c_void_p)(lambda: None),
	)
	_callbacks.extend(funcs)
	lib.set_callbacks(*funcs)
	lib.start.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_float]
	lib.seek.argtypes = [ctypes.c_int, ctypes.c_int]
	lib.init()
	time.sleep(0.5)
	lib.set_volume(0)
	return lib


def _crc(data: bytes, poly: int, bits: int) -> int:
	top = 1 << (bits - 1)
	mask = (1 << bits) - 1
	crc = 0
	for byte in data:
		crc ^= byte << (bits - 8)
		for _ in range(8):
			crc = ((crc << 1) ^ poly) & mask if crc & top else (crc << 1) & mask
	return crc


def _write_flac(path: Path) -> None:
	"""Write a sine as verbatim-coded FLAC, which phazor decodes natively"""
	total = int(RATE * LENGTH_S)
	samples = [int(8000 * math.sin(2 * math.pi * 440 * i / RATE)) for i in range(total)]
	# STREAMINFO: block sizes, unknown frame sizes, rate/channels/depth/length, no MD5
	info = struct.pack(">HH", BLOCK, BLOCK) + bytes(6)
	info += ((RATE << 44) | (1 << 41) | (15 << 36) | total).to_bytes(8, "big") + bytes(16)
	out = bytearray(b"fLaC\x80\x00\x00\x22" + info)
	for number, offset in enumerate(range(0, total, BLOCK)):
		block = samples[offset:offset + BLOCK]
		# Fixed block size, 16-bit block size field, 44.1 kHz, independent stereo, 16-bit
		header = b"\xff\xf8\x79\x18" + chr(number).encode() + struct.pack(">H", len(block) - 1)
		frame = bytearray(header + bytes([_crc(header, 0x07, 8)]))
		pcm = struct.pack(f">{len(block)}h", *block)
		frame += b"\x02" + pcm + b"\x02" + pcm  # verbatim subframe per channel
		frame += struct.pack(">H", _crc(bytes(frame), 0x8005, 16))
		out += frame
	path.write_bytes(bytes(out))


@pytest.fixture(scope="module")
def track(tmp_path_factory) -> bytes:
	path = tmp_path_factory.mktemp("seek_after_end") / "tone.flac"
	_write_flac(path)
	return str(path).encode()


def _call(fn, *args, timeout: float = 5) -> bool:
	"""Call a phazor entry point, which spins until the command queue is free.

	Off the main thread, so a wedged library fails the test instead of hanging
	the whole run.
	"""
	done = threading.Event()
	threading.Thread(target=lambda: (fn(*args), done.set()), daemon=True).start()
	return done.wait(timeout)


def _issue(aud: ctypes.CDLL, fn, *args, timeout: float = 5) -> bool:
	"""Issue a command and wait for the main loop to carry it out"""
	return _call(fn, *args, timeout=timeout) and _call(aud.wait_for_command, timeout=timeout)


def _active(aud: ctypes.CDLL) -> bool:
	"""Playing, including the ending state that a short file reaches almost at once"""
	return aud.get_status() in (PLAYING, ENDING)


def _wait_for(predicate, timeout: float) -> bool:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if predicate():
			return True
		time.sleep(0.005)
	return False


def _start(aud: ctypes.CDLL, track: bytes) -> None:
	assert _issue(aud, aud.start, track, 0, 0, 1.0), "starting the track timed out"
	if not _wait_for(lambda: _active(aud) and aud.get_position_ms() > 0, 5):
		_issue(aud, aud.stop)
		pytest.skip("no output device consuming audio")


def _play_out(aud: ctypes.CDLL, track: bytes) -> None:
	"""Start the track and let it drain to the STOPPED state"""
	_start(aud, track)
	assert _wait_for(lambda: aud.get_status() == STOPPED, 10), "the track never finished"


@pytest.fixture(autouse=True)
def _stop_after(aud: ctypes.CDLL):
	yield
	_issue(aud, aud.stop)
	_wait_for(lambda: aud.get_status() == STOPPED, 2)


def test_seek_after_play_out_restarts_the_track(aud: ctypes.CDLL, track: bytes) -> None:
	_play_out(aud, track)
	assert _issue(aud, aud.seek, 0, 0), "seek timed out"
	assert _wait_for(lambda: _active(aud), 2), "seek after play-out was ignored"
	assert _wait_for(lambda: aud.get_position_ms() > 100, 2), "position is not advancing"
	assert aud.get_position_ms() < 1000, "should have restarted from the seek point"


def test_seek_while_ending_still_works(aud: ctypes.CDLL, track: bytes) -> None:
	_start(aud, track)
	length = aud.get_length_ms()
	assert _wait_for(lambda: aud.get_status() == ENDING, 5), "never reached the ending state"
	assert aud.get_position_ms() < length
	assert _issue(aud, aud.seek, 0, 0), "seek timed out"
	assert _wait_for(lambda: _active(aud) and aud.get_position_ms() < 1000, 3), \
		"seek while ending did not restart the track"


def test_seek_after_stop_stays_stopped(aud: ctypes.CDLL, track: bytes) -> None:
	_start(aud, track)
	assert _issue(aud, aud.stop)
	assert _wait_for(lambda: aud.get_status() == STOPPED, 2)
	assert _issue(aud, aud.seek, 0, 0), "seek timed out"
	time.sleep(0.5)
	assert aud.get_status() == STOPPED, "an explicit stop must not be undone by a seek"
	_start(aud, track)  # the command queue is not wedged


def test_pause_after_play_out_does_not_wedge(aud: ctypes.CDLL, track: bytes) -> None:
	_play_out(aud, track)
	assert _issue(aud, aud.pause), "pause timed out"
	assert _issue(aud, aud.start, track, 0, 0, 1.0), "start after pause timed out"
	assert _wait_for(lambda: _active(aud) and aud.get_position_ms() > 0, 3)
