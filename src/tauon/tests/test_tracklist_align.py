"""A part-scrolled tracklist only snaps to a row while the snap can't be seen."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"

from tauon.t_modules import t_main  # noqa: E402
from tauon.t_modules.t_main import Tauon  # noqa: E402


def make_tauon(pixels: float = 12.0, due: float = 0) -> SimpleNamespace:
	resets = []
	gui = SimpleNamespace(playlist_scroll_pixels=pixels, redraws=0)

	def redraw() -> None:
		gui.redraws += 1

	gui.request_tracklist_redraw = redraw
	tauon = SimpleNamespace(
		gui=gui,
		resets=resets,
		smooth_scroll=SimpleNamespace(reset_motion=resets.append),
		t_window=object(),
		tracklist_align_due=due,
	)
	tauon.align_tracklist = lambda: Tauon.align_tracklist(tauon)
	return tauon


def set_flags(monkeypatch, flags: int) -> None:
	monkeypatch.setattr(t_main.sdl3, "get_window_flags", lambda _window: flags)


def test_align_clears_offset_and_motion():
	tauon = make_tauon()
	Tauon.align_tracklist(tauon)
	assert tauon.gui.playlist_scroll_pixels == 0
	assert tauon.resets == ["playlist"]
	assert tauon.gui.redraws == 1


def test_align_skips_redraw_when_already_aligned():
	tauon = make_tauon(pixels=0)
	Tauon.align_tracklist(tauon)
	assert tauon.gui.redraws == 0


def test_waits_for_the_delay(monkeypatch):
	set_flags(monkeypatch, t_main.sdl3.SDL_WINDOW_HIDDEN)
	tauon = make_tauon(due=time.monotonic() + 60)
	Tauon.run_due_tracklist_align(tauon)
	assert tauon.gui.playlist_scroll_pixels == 12.0
	assert tauon.tracklist_align_due


def test_aligns_when_out_of_sight(monkeypatch):
	for flag in (t_main.sdl3.SDL_WINDOW_HIDDEN, t_main.sdl3.SDL_WINDOW_MINIMIZED, t_main.sdl3.SDL_WINDOW_OCCLUDED):
		set_flags(monkeypatch, flag)
		tauon = make_tauon(due=1)
		Tauon.run_due_tracklist_align(tauon)
		assert tauon.gui.playlist_scroll_pixels == 0
		assert tauon.tracklist_align_due == 0


def test_dropped_when_window_came_back(monkeypatch):
	set_flags(monkeypatch, 0)
	tauon = make_tauon(due=1)
	Tauon.run_due_tracklist_align(tauon)
	assert tauon.gui.playlist_scroll_pixels == 12.0
	assert tauon.tracklist_align_due == 0
