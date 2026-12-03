"""Candy Factory skin frames: the sky and live regions redraw over the last full
frame's content, and only when nothing else needs drawing."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from tauon.t_modules import t_aero
from tauon.t_modules.t_aero import Aero
from tauon.t_modules.t_enums import GuiMode


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list:
	log: list = []
	for name in ("set_render_target", "set_render_clip_rect", "set_render_draw_blend_mode",
			"set_render_draw_color", "render_fill_rect", "render_texture", "set_texture_blend_mode"):
		monkeypatch.setattr(t_aero.sdl3, name, lambda *a, _n=name: log.append((_n, a)), raising=False)
	monkeypatch.setattr(t_aero.sdl3, "get_render_target", lambda r: "content", raising=False)
	monkeypatch.setattr(t_aero.sdl3, "create_texture", lambda *a: "backdrop", raising=False)
	return log


def make_aero() -> Aero:
	aero = Aero.__new__(Aero)
	frames: list = []
	gui = SimpleNamespace(
		mode=GuiMode.MAIN, max_window_tex=2048,
		delay_frame=lambda t: frames.append(("full", t)),
		delay_skin_frame=lambda t: frames.append(("skin", t)))
	aero.gui = gui
	aero.prefs = SimpleNamespace(aero=True)
	aero.renderer = "renderer"
	aero.tauon = SimpleNamespace(
		window_size=[1000, 700], t_window=None, fields=SimpleNamespace(field_array=[]))
	aero.frames = frames
	aero._refresh_hz = 60.0
	aero._refresh_checked = math.inf
	aero._due = aero._skin_due = 0.0
	aero.backdrop = None
	aero._backdrop_size = 0
	aero.layered = False
	aero._in_backdrop = False
	aero._replaying = False
	aero._panels_drawn = []
	aero._live = []
	aero._live_depth = 0
	aero._frame_size = (0, 0)
	aero._live_due = None
	aero._backdrop_sig = None
	aero.sky = 0
	aero.sky_signature = lambda: aero.sky
	aero.draw_sky = lambda: None
	aero.content_frost = False
	aero._glints = []
	aero._key_a = aero._key_b = None
	return aero


def test_schedule_kind_follows_the_live_region() -> None:
	aero = make_aero()
	aero.schedule(30)
	assert [k for k, _t in aero.frames] == ["full"]
	aero = make_aero()
	aero.live((0, 0, 10, 10), lambda: aero.schedule(30))
	assert [k for k, _t in aero.frames] == ["skin"]


def test_a_full_frame_due_first_covers_a_skin_request() -> None:
	aero = make_aero()
	aero.schedule(60, skin=False)
	aero.schedule(30, skin=True)
	assert [k for k, _t in aero.frames] == ["full"]


def test_frost_in_content_blocks_skin_frames(calls: list) -> None:
	aero = make_aero()
	panels: list = []
	aero.begin_frame = lambda paint=True: None
	aero.draw_preset_panels = lambda: aero.panel((0, 0, 100, 100))
	aero._panel = lambda rect, tall, sheen_h: (panels.append(rect), aero.frost_layers())
	aero.begin_main_frame("content", layered=True, preset_panels=True)
	assert panels == [(0, 0, 100, 100)]
	# The panel's own frost is on the backdrop
	assert aero.skin_frame_ready()
	# A menu's glass samples the sky in the content
	aero.frost_layers()
	assert not aero.skin_frame_ready()


def test_skin_frame_needs_the_same_window(calls: list) -> None:
	aero = make_aero()
	aero.begin_frame = lambda paint=True: None
	aero.begin_main_frame("content", layered=True, preset_panels=False)
	assert aero.skin_frame_ready()
	aero.tauon.window_size[0] = 1200
	assert not aero.skin_frame_ready()
	aero.tauon.window_size[0] = 1000
	aero.layered = False
	assert not aero.skin_frame_ready()


def test_skin_frame_replays_panels_and_live_regions(calls: list) -> None:
	aero = make_aero()
	aero.begin_frame = lambda paint=True: None
	drawn: list = []
	aero._panel = lambda rect, tall, sheen_h: drawn.append(("panel", rect, tall))
	fields = aero.tauon.fields.field_array

	def bar() -> None:
		drawn.append("bar")
		fields.append(("hit", None))
		aero.schedule(30)

	aero.draw_preset_panels = lambda: aero.panel((0, 0, 50, 50), tall=True)
	aero.begin_main_frame("content", layered=True, preset_panels=True)
	aero.live((0, 600, 1000, 100), bar)
	assert drawn == [("panel", (0, 0, 50, 50), True), "bar"]
	assert len(fields) == 1
	assert aero._live_due is not None

	# The sky moved and the bar's own frame is due
	aero.sky = 1
	aero._live_due = 0.0
	drawn.clear()
	calls.clear()
	assert aero.render_skin_frame("content")
	assert drawn == [("panel", (0, 0, 50, 50), True), "bar"]
	# The bar's area is cleared before it draws again, on the content
	targets = [a[1] for n, a in calls if n == "set_render_target"]
	assert targets == ["backdrop", "content", None]
	assert any(n == "render_fill_rect" for n, _a in calls)
	# Replaying records nothing new and leaves no duplicate hover fields
	assert aero._panels_drawn == [((0, 0, 50, 50), True, None)]
	assert len(aero._live) == 1
	assert len(fields) == 1


def test_skin_frame_leaves_a_still_sky_and_an_idle_bar(calls: list) -> None:
	aero = make_aero()
	aero.begin_frame = lambda paint=True: None
	drawn: list = []
	aero._panel = lambda rect, tall, sheen_h: drawn.append("panel")
	aero.draw_preset_panels = lambda: aero.panel((0, 0, 50, 50))
	aero.begin_main_frame("content", layered=True, preset_panels=True)
	aero.live((0, 600, 1000, 100), lambda: drawn.append("bar"))
	drawn.clear()
	# Nothing moved and the bar asked for nothing
	assert not aero.render_skin_frame("content")
	assert drawn == []
	# Only the sky moved
	aero.sky = 2
	assert aero.render_skin_frame("content")
	assert drawn == ["panel"]
