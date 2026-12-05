# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com
"""Playing a file that is still downloading, in the phazor backend.

A transcoded network track is downloaded while it plays. On a link slower
than its bitrate, playback catches up with the download. The end of what is
on disk used to be taken as the end of the track, so it stopped there for
good. Told that the file is still being written, phazor waits for more
instead, and plays to the real end once told the download has finished.

Needs a compiled phazor with set_load_growing, ffmpeg to make the test file
and a working output device, and is skipped without any of them, and only runs when TAUON_TEST_AUDIO_DEVICE is set. PHAZOR_LIB
names the library to test, otherwise the editable build is used.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

PLAYING = 0
STOPPED = 2

SECONDS = 8
# Enough to start on, with a good part of the track still to come
FIRST_BYTES = 90_000

_callbacks: list = []  # ctypes callbacks have to outlive the library that holds them


def _library_path() -> Path | None:
	if os.environ.get("PHAZOR_LIB"):
		return Path(os.environ["PHAZOR_LIB"])
	root = Path(__file__).resolve().parents[3]
	names = ("libphazor.dll",) if sys.platform == "win32" else ("libphazor.dylib", "libphazor.so")
	for folder in ("build/editable", "build"):
		for name in names:
			path = root / folder / name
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
	if not hasattr(lib, "set_load_growing"):
		pytest.skip("this phazor build predates set_load_growing")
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
	return lib


@pytest.fixture(scope="module", params=["mp3", "opus"])
def media(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> bytes:
	ffmpeg = shutil.which("ffmpeg")
	if ffmpeg is None:
		pytest.skip("ffmpeg is not installed")
	codec, bitrate, name = ("libmp3lame", "128k", "t.mp3") if request.param == "mp3" else ("libopus", "96k", "t.ogg")
	path = tmp_path_factory.mktemp("growing") / name
	made = subprocess.run(
		[ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={SECONDS}",
			"-c:a", codec, "-b:a", bitrate, "-ac", "2", str(path)], check=False)
	if made.returncode != 0:
		pytest.skip(f"ffmpeg can't encode {request.param}")
	return path.read_bytes()


def wait_until(condition, timeout: float) -> bool:  # noqa: ANN001
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if condition():
			return True
		time.sleep(0.05)
	return False


def test_playback_waits_for_a_download_and_plays_to_the_end(aud: ctypes.CDLL, media: bytes, tmp_path: Path) -> None:
	path = tmp_path / "download"
	path.write_bytes(media[:FIRST_BYTES])

	aud.set_load_growing(1)
	aud.start(str(path).encode(), 0, 0, ctypes.c_float(1.0))
	try:
		if not wait_until(lambda: aud.get_position_ms() > 500, 5):
			pytest.skip("no output device consuming audio")

		# It runs out of file: waiting, not finished
		assert wait_until(aud.is_buffering, 10), "playback never caught up with the download"
		stalled_at = aud.get_position_ms()
		assert 1000 < stalled_at < SECONDS * 1000 - 1000
		time.sleep(1)
		assert aud.get_status() == PLAYING
		assert aud.get_position_ms() - stalled_at < 500

		# The rest arrives and the download ends
		with path.open("ab") as file:
			file.write(media[FIRST_BYTES:])
		aud.set_file_complete()
		assert wait_until(lambda: aud.get_position_ms() > SECONDS * 1000 - 500, SECONDS + 5), \
			f"stopped at {aud.get_position_ms()} ms"
		assert wait_until(lambda: aud.get_status() == STOPPED, 5), "the track never ended"
	finally:
		aud.set_load_growing(0)
		aud.stop()
		time.sleep(0.3)


def test_a_download_that_finishes_before_the_track_loads_still_ends(
	aud: ctypes.CDLL, media: bytes, tmp_path: Path,
) -> None:
	path = tmp_path / "download"
	path.write_bytes(media)

	aud.set_load_growing(1)
	aud.start(str(path).encode(), 0, 0, ctypes.c_float(1.0))
	# Straight after start(), so the main loop hasn't loaded the file yet
	aud.set_file_complete()
	try:
		if not wait_until(lambda: aud.get_position_ms() > 500, 5):
			pytest.skip("no output device consuming audio")
		assert wait_until(lambda: aud.get_status() == STOPPED, SECONDS + 5), \
			f"stuck at {aud.get_position_ms()} ms, buffering {aud.is_buffering()}"
	finally:
		aud.set_load_growing(0)
		aud.stop()
		time.sleep(0.3)
