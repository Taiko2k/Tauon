# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com
# ruff: noqa: ANN001, ANN002
"""Radio (RAW FEED) playback behaviour in the phazor backend.

Radio is fed decoded audio from Python rather than pulled from a decoder, so
nothing reports the end of the stream: when a station drops, phazor is left
playing with an empty buffer. A ramp-down can't finish in that state, because
the gate is only advanced while there are samples to ramp, so every command
that ramps down first used to wait for it forever and wedge the player.

Needs a compiled phazor and a working output device, and is skipped without
either, and only runs when TAUON_TEST_AUDIO_DEVICE is set.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from pathlib import Path

import pytest

PLAYING = 0
PAUSED = 1
STOPPED = 2

FEED_RATE = 48000
SILENCE = b"\x00\x00\x00\x00" * (FEED_RATE * 2)  # two seconds, s16 stereo

_callbacks: list = []  # ctypes callbacks have to outlive the library that holds them


def _library_path() -> Path | None:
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
	if path is None:
		pytest.skip("phazor is not built")
	lib = ctypes.CDLL(str(path))
	# The FFmpeg callbacks are never reached by the feed path, but phazor
	# expects them to be set
	funcs = (
		ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_int)(lambda *_: 1),
		ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int)(lambda *_: 0),
		ctypes.CFUNCTYPE(ctypes.c_void_p)(lambda: None),
		ctypes.CFUNCTYPE(ctypes.c_void_p)(lambda: None),
	)
	_callbacks.extend(funcs)
	lib.set_callbacks(*funcs)
	lib.init()
	time.sleep(0.5)
	lib.set_volume(0)
	lib.config_set_feed_samplerate(FEED_RATE)
	return lib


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


@pytest.fixture
def stalled_stream(aud: ctypes.CDLL) -> ctypes.CDLL:
	"""A radio stream that played and then dropped, leaving a dry buffer"""
	assert _issue(aud, aud.start, b"RAW FEED", 0, 0, ctypes.c_float(1.0)), "starting the feed timed out"

	fed = 0
	deadline = time.monotonic() + 5
	while fed < len(SILENCE) and time.monotonic() < deadline:
		chunk = SILENCE[fed:fed + 10000]
		if aud.feed_ready(len(chunk)):
			aud.feed_raw(len(chunk), chunk)
			fed += len(chunk)
		else:
			time.sleep(0.01)
	assert fed == len(SILENCE), "could not fill the feed buffer"

	# Stop feeding, as a dropped station would, and let it play out
	deadline = time.monotonic() + 10
	while time.monotonic() < deadline:
		if aud.get_buffered_ms() == 0 and aud.get_position_ms() > 0:
			break
		time.sleep(0.05)
	else:
		_issue(aud, aud.stop)
		pytest.skip("no output device consuming audio")

	assert aud.get_status() == PLAYING, "a stalled feed should still be in the playing state"
	yield aud
	_issue(aud, aud.stop)


def test_start_completes_with_a_dry_feed_buffer(stalled_stream: ctypes.CDLL) -> None:
	aud = stalled_stream
	assert _issue(aud, aud.start, b"RAW FEED", 0, 0, ctypes.c_float(1.0)), \
		"start deadlocked waiting for a ramp-down that cannot finish"
	assert aud.get_status() == PLAYING


def test_pause_completes_with_a_dry_feed_buffer(stalled_stream: ctypes.CDLL) -> None:
	aud = stalled_stream
	assert _issue(aud, aud.pause), "pause deadlocked waiting for a ramp-down that cannot finish"
	assert aud.get_status() == PAUSED
	assert _issue(aud, aud.resume)


def test_seek_completes_with_a_dry_feed_buffer(stalled_stream: ctypes.CDLL) -> None:
	aud = stalled_stream
	assert _issue(aud, aud.seek, 0, 0), "seek deadlocked waiting for a ramp-down that cannot finish"


def test_stop_completes_with_a_dry_feed_buffer(stalled_stream: ctypes.CDLL) -> None:
	aud = stalled_stream
	assert _issue(aud, aud.stop)
	assert aud.get_status() == STOPPED
