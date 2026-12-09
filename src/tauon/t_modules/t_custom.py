"""Custom Layout System.

An opt-in layout engine that composes the window from a tree of nested stacks
(vertical / horizontal) whose leaves are widgets drawn into arbitrary rects. It
is completely inert unless ``gui.custom_mode`` is set, so the existing preset
layouts are unaffected.

Implemented here:

* Layout tree (``Stack`` / ``TabStack`` / ``Leaf``) of arbitrary nesting
  depth, with empty leaves, per-node gutter/border, per-axis pixel locks and an
  aspect lock.
* The resize / layout pass: locked children take fixed (scaled) pixels, Square
  Max children take up to the stack's cross extent (so their slot is square,
  yielding so siblings keep their minimum sizes), the rest split the remainder
  by ``weight``; the cross axis fills.
* Edit mode: hover highlight with the cell's parent stack framed and a
  breadcrumb strip, right-click context menu (Add widget / Insert Cell / Split
  into Columns, Rows or Tabs / Remove Widget / Delete Cell / Remove Stack /
  Lock V/H/Aspect / Gutter / Border / Load Template) whose hovered items
  preview what they change, drag-and-drop to swap widgets or insert one beside
  another, edge-drag resizing with weight/pixel semantics and resize cursors.
  Stacks can opt in to view-mode resizing ("Make Stack Resizable"): their child
  boundaries stay draggable with edit mode off.
* Validation: single-instance widgets are gated. A row/column may be fully
  locked; leftover space along the axis stays background.
* Offscreen render-to-rect compositing (shared ``gui.tracklist_texture`` scratch
  target, clipped blit onto the frame), plus the "Size too small" fallback.
* A widget registry of adapters over the real panel renderers (every entry is
  backed by real rendering; there are no placeholder widgets).
* Window-controls fallback drawn on hover when no widget provides them.
* Custom layouts persisted one per ``layouts/<name>.tlayout`` file in the user
  data folder (portable, shareable), with the order in ``layouts/order.json``.
"""
from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import webbrowser
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import TYPE_CHECKING, Callable

from tauon.t_modules import t_native as sdl3

from tauon.t_modules.t_enums import Backend, PlayingState
from tauon.t_modules.t_extra import (
	ColourRGBA,
	N_,
	Timer,
	alpha_blend,
	alpha_mod,
	atomic_save,
	ensure_contrast,
	get_display_time,
	get_samplerate_string,
	hls_pull_contrast,
	hls_to_rgb,
	rgb_add_hls,
	rgb_to_hls,
	test_lumi,
)
from tauon.t_modules.t_aero import to_colour
from tauon.t_modules.t_waveform import Needles, coverage_quads, normalise

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon, ToolTip


def draw_layout_glyph(ddt, scale: float, x: float, y: float, w: float, h: float, colour) -> None:
	"""Draw the Custom Layout glyph: a left column + two stacked right panels, as
	filled rectangles. Shared by the View Switcher icon and the corner edit
	button so they're the same icon at different sizes."""
	x, y, w, h = round(x), round(y), round(w), round(h)
	g = max(1, round(2 * scale))
	lw = round(w * 0.38)
	ddt.rect((x, y, lw, h), colour)
	rx = x + lw + g
	rw = w - lw - g
	rh = round((h - g) / 2)
	ddt.rect((rx, y, rw, rh), colour)
	ddt.rect((rx, y + rh + g, rw, h - rh - g), colour)


# ---------------------------------------------------------------------------
# Widgets
# ---------------------------------------------------------------------------

class Widget:
	"""Base widget: knows how to draw into a local rect and, optionally, handle a
	click within it. Declares sizing constraints so the engine can auto-lock
	axes, enforce minimums and gate single-instance widgets.
	"""

	kind: str = "widget"
	name: str = "Widget"
	lock_v: bool = False
	lock_h: bool = False
	fixed_w: int = 0
	fixed_h: int = 0
	min_w: int = 40
	min_h: int = 30
	single_instance: bool = False
	# Show the name tag in the edit-mode overlay (the fixed chrome bars opt out).
	edit_label: bool = True
	# When True the engine routes the widget through the offscreen scratch
	# texture before compositing (for widgets that may draw out of bounds).
	offscreen: bool = True
	# Whether the leaf hosting this widget has the engine's segment border on;
	# set by _draw_leaf before each draw so widgets that paint their own border
	# (e.g. the Art Box) can skip it rather than double up.
	leaf_border: bool = False
	# Candy Factory: the glass panel under this widget (its own, or its tab
	# group's), set by _draw_leaf before each draw. None otherwise.
	glass_panel: tuple[int, int, int, int] | None = None

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		raise NotImplementedError

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		"""The widget's own fill, painted into its padding so the padding matches
		the widget. None leaves the padding as layout background."""
		return None

	# Per-instance settings, persisted in the Leaf's dict as "conf" when
	# get_config returns a non-empty dict. Widgets without settings return None.
	def get_config(self) -> dict | None:
		return None

	def set_config(self, d: dict) -> None:
		pass

	# Settings from the saved conf this version doesn't read (e.g. written by a
	# newer Tauon); written back unchanged so they survive a save.
	extra_conf: dict | None = None


class UnknownWidget(Widget):
	"""Placeholder for a widget kind or node type this version doesn't have,
	e.g. from a layout made in a newer Tauon. Keeps the saved data so saving
	the layout doesn't drop it; removing or replacing the widget discards it."""

	name = N_("Unsupported Widget")
	offscreen = False

	def __init__(self, kind: str, conf: dict | None = None, node: dict | None = None) -> None:
		self.kind = kind
		self.conf = conf
		# The whole saved node, for an unknown node type (it may hold children).
		self.node = node

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		ddt = tauon.ddt
		bg = ColourRGBA(40, 32, 20, 255)
		ddt.rect((round(x), round(y), round(w), round(h)), bg)
		ddt.text(
			(round(x + w / 2), round(y + h / 2) - round(8 * tauon.gui.scale), 2),
			_("Unsupported widget: %s") % self.kind, ColourRGBA(200, 170, 120, 255), 211,
			max_w=round(w), bg=bg)

	def get_config(self) -> dict | None:
		return self.conf


class ArtBoxWidget(Widget):
	"""The album Art Box: the side panel's ArtBox class (tauon.art_box) drawn
	into the segment. It takes the full rect (art is fitted inside a 17*scale
	inset, aspect preserved), and brings the side panel's behaviour: background
	fill, faint border, click to cycle art source, right-click picture/MilkDrop
	menu, hover picture metadata, "Fetching image..." indicator and the MilkDrop
	visualiser when enabled. Shows the playing-or-selected track (show_object,
	same as the preset side panel) and handles no-track itself. Drawn at real
	coordinates (offscreen=False) so its absolute-space art/visualizer and input
	all work directly with the real mouse.
	"""

	kind = "art"
	name = N_("Art Box")
	min_w = 32
	min_h = 32
	single_instance = True  # ArtBox writes singleton gui.main_art_box / milk state
	offscreen = False

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.side_panel_background

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		# inset=False: no outer padding in custom mode — the segment's gutter
		# provides the spacing instead. quick_draw while an edit-mode drag
		# (boundary resize or widget swap) is repainting every frame: same fast
		# art path the preset uses during a side-bar drag.
		cm = tauon.custom
		dragging = cm.drag is not None or cm.widget_drag is not None
		# Candy Factory: its MilkDrop frame is cut to the glass panel's corners
		if tauon.aero.active:
			rect = (round(x), round(y), round(w), round(h))
			tauon.milky.round_panel = self.glass_panel or content_rect or rect
		try:
			tauon.art_box.draw(round(x), round(y), round(w), round(h),
				target_track=tauon.pctl.show_object(), inset=False, quick_draw=dragging,
				draw_border=not self.leaf_border,
				# Candy Factory: the side panel's reflection, cut off at the widget's bottom
				reflect=tauon.aero.reflection_height() if tauon.aero.active else 0,
				reflect_clip=round(y) + round(h))
		finally:
			tauon.milky.round_panel = None


class MilkDropWidget(Widget):
	"""The MilkDrop (projectM) visualiser as its own segment.

	Milky renders at the singleton gui.main_art_box rect (GL framebuffer interop
	blitted onto the current render target at real coordinates), so this widget
	points that rect at its segment and draws offscreen=False. While it is in
	the layout the engine sets gui.milkdrop_in_widget, which gates the ArtBox /
	MetaBox milk paths off — the visualiser is a singleton whose GL texture is
	recreated on any size change, so it must never be driven from two rects.

	Mirrors the existing view's interactions: click cycles a random preset,
	right-click opens the MilkDrop menu, and hovering shows the preset name /
	Auto Cycle / FPS tags.
	"""

	kind = "milkdrop"
	name = N_("Visualiser: Milkdrop")
	min_w = 64
	min_h = 48
	single_instance = True
	offscreen = False

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return ColourRGBA(8, 8, 8, 255)

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		gui = tauon.gui
		ddt = tauon.ddt
		inp = tauon.inp
		rect = (round(x), round(y), round(w), round(h))
		tauon.fields.add(rect)
		track = tauon.pctl.show_object()
		hover = tauon.coll(rect) and tauon.is_level_zero(False)

		# Candy Factory: everything here is cut to the glass panel's corners
		panel = (self.glass_panel or content_rect or rect) if tauon.aero.active else None

		def fill() -> None:
			if panel is not None:
				tauon.aero.panel_fill(rect, panel, (8 / 255, 8 / 255, 8 / 255, 1.0))
			else:
				ddt.rect(rect, ColourRGBA(8, 8, 8, 255))

		if not tauon.prefs.milk or not tauon.milky.available:
			text = _("MilkDrop is disabled") if tauon.milky.available else _("MilkDrop is unavailable")
			fill()
			ddt.text_background_colour = ColourRGBA(8, 8, 8, 255)
			ddt.text(
				(rect[0] + rect[2] // 2, rect[1] + rect[3] // 2 - round(8 * gui.scale), 2),
				text, ColourRGBA(110, 110, 110, 255), 212,
				max_w=rect[2] - round(8 * gui.scale))
			if hover and inp.right_click:
				tauon.milky_menu.activate(in_reference=track)
				inp.right_click = False
			return

		gui.main_art_box = rect  # Milky renders at this singleton rect

		show_vis = False
		if tauon.pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM, PlayingState.PAUSED):
			# Unlike the ArtBox there is no album art to fall back to, so render
			# every frame through track start and only burn the new art in during
			# the same window the ArtBox uses.
			tauon.milky.round_panel = panel
			try:
				tauon.milky.render()
			finally:
				tauon.milky.round_panel = None
			show_vis = True
			if 1 < tauon.pctl.a_time < 1.3 and track is not None:
				tauon.milky.burn(track)
			if tauon.pctl.playing_state != PlayingState.PAUSED:
				gui.delay_frame(tauon.frame_pace())

		if not show_vis:
			# Nothing playing yet (fresh launch), stopped, or still warming up: the
			# visualiser isn't covering the segment, so fill an opaque background
			# rather than leave it transparent. While the vis is live we skip this
			# so the frame — and its keyed-transparent pixels under Cut Out — show.
			fill()

		if hover:
			if inp.mouse_click and inp.key_focused == 0 and show_vis:
				tauon.milky.projectm.load_next = "random"
			if inp.right_click:
				tauon.milky_menu.activate(in_reference=track)
				inp.right_click = False
			if show_vis:
				self._hover_tags(tauon, rect)

	def _hover_tags(self, tauon: Tauon, rect: tuple[int, int, int, int]) -> None:
		"""The existing view's hover overlay: preset name, Auto Cycle, FPS."""
		gui = tauon.gui
		ddt = tauon.ddt

		def tag(line: str, xx: int, yy: int, font: int, pad_w: float, colour: ColourRGBA) -> None:
			mw = rect[2] - round(25 * gui.scale)
			tag_w, _th = ddt.get_text_wh(line, font, max_x=mw)
			tag_w += round(pad_w * gui.scale)
			ddt.rect_a((xx, yy), (tag_w, 18 * gui.scale), ColourRGBA(8, 8, 8, 255))
			ddt.text((xx + 6 * gui.scale, yy), line, colour, font,
				bg=ColourRGBA(30, 30, 30, 255), max_w=mw)

		xx = rect[0] + round(5 * gui.scale)
		yy = rect[1] + round(25 * gui.scale)
		tag(tauon.milky.projectm.get_current_name(), xx, yy, 312, 17, ColourRGBA(220, 220, 220, 255))

		if tauon.prefs.auto_milk:
			yy += round(30 * gui.scale)
			tag(_("Auto Cycle"), xx, yy, 12, 14, ColourRGBA(210, 210, 210, 255))

		if tauon.pctl.playing_state not in (PlayingState.PLAYING, PlayingState.URL_STREAM):
			tauon.milky.fps.reset()
		yy += round(30 * gui.scale)
		tag(f"FPS: {round(tauon.milky.fps.get())}", xx, yy, 12, 14, ColourRGBA(210, 210, 210, 255))


class SticksVisWidget(Widget):
	"""The showcase view's bar ("sticks") visualiser, reused. The spectrum data
	(gui.spec4_array) is only produced by the PHAZOR vis thread while
	gui.vis == 4, so the engine flags gui.vis4_in_widget and update_layout_do()
	switches the mode while the widget is in the layout. Drawing reuses
	Showcase.render_vis unchanged: the bar strip is a fixed-size texture
	blitted at gui.spec4_rec, which we centre in the segment; like the
	showcase, the draw is deferred to the main loop's top-level pass
	(gui.draw_vis4_top) unless a dialog is open, in which case it renders
	inline so it stays underneath.
	"""

	kind = "vis_sticks"
	name = N_("Visualiser: Bars")
	min_w = 326  # gui.spec4_rec is a fixed 322x100 (scaled) strip
	min_h = 60
	single_instance = True
	offscreen = False  # positions/defers only; real drawing is at screen coords

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		gui = tauon.gui
		gui.draw_vis4_top = False
		if tauon.search_over.active:
			return
		rec = gui.spec4_rec
		rec.x = round(x + (w - rec.w) / 2)
		# The bars are drawn at by=50 in the 200-tall spec4_tex, which is blitted
		# into this 100-tall rec, so the visible strip sits a quarter of the way
		# down the rec rather than at its middle. Offset by rec.h/4 so the bars
		# (not the empty texture) land in the segment's vertical centre.
		rec.y = round(y + (h - rec.h) / 2 + rec.h / 4)
		# The strip is a fixed 322x100 (scaled) texture, so in a segment shorter
		# than that - or when a loud bar runs to the texture's edge - it would
		# paint over the neighbouring segments. Clip the blit to this widget's
		# rect; render_vis applies it wherever the draw finally happens.
		gui.vis4_clip = (round(x), round(y), round(w), round(h))
		if tauon.prefs.backend != Backend.PHAZOR:
			tauon.ddt.text_background_colour = ColourRGBA(8, 8, 8, 255)
			tauon.ddt.text(
				(round(x + w / 2), round(y + h / 2) - round(8 * gui.scale), 2),
				_("Visualiser requires the Phazor backend"), ColourRGBA(110, 110, 110, 255), 212,
				max_w=round(w) - round(8 * gui.scale))
			return
		if gui.vis != 4:
			return  # switches on the next layout update
		if gui.message_box or not tauon.is_level_zero(include_menus=True):
			tauon.showcase.render_vis()
		else:
			gui.draw_vis4_top = True


# Spectrogram colour presets: (name, gradient stops as (position, (r, g, b))).
# The right-click menu in t_main is built from this list; the selected index is
# prefs.spectrogram_colour. Spectral Flow entries use the same raw history but
# run it through the liquid deformation/contour pass in SpectrogramWidget.
SPECTRO_PRESETS: list[tuple[str, list[tuple[float, tuple[int, int, int]]]]] = [
	("Inferno", [
		(0.0, (0, 0, 4)), (0.22, (60, 10, 90)), (0.45, (150, 40, 90)),
		(0.7, (230, 100, 30)), (0.9, (250, 200, 60)), (1.0, (255, 250, 200))]),
	("Greyscale", [(0.0, (0, 0, 0)), (1.0, (255, 255, 255))]),
	("Flux", [
		(0.0, (1, 3, 7)), (0.16, (2, 12, 18)), (0.31, (0, 139, 166)),
		(0.48, (18, 230, 218)), (0.61, (82, 27, 141)), (0.76, (238, 46, 202)),
		(0.9, (242, 185, 0)), (1.0, (255, 242, 185))]),
	("Ion", [
		(0.0, (2, 3, 9)), (0.18, (7, 13, 34)), (0.36, (28, 81, 222)),
		(0.56, (48, 236, 246)), (0.73, (160, 76, 244)), (0.88, (255, 92, 179)),
		(1.0, (255, 224, 155))]),
]

SPECTRAL_FLOW_PRESETS = frozenset((2, 3))
SPECTRAL_FLOW_SENSITIVITY = 1.75
SPECTRAL_FLOW_TURBULENCE = 0.75
# The legacy palettes map analyser bands directly to texture rows. Doubling
# their source density gives the scaled widget finer frequency detail while
# preserving its palette, response curve, time span, and scroll geometry.
SPECTROGRAM_BINS = 512
# Tauon's sqrt-magnitude history is already a useful compressed approximation
# of the prototype's dB-normalized input. Apply its 0.74 response curve directly
# at the selected 1.75x sensitivity; converting back to linear first crushes the
# quieter bands into the thin horizontal rails this mode is intended to avoid.
SPECTRAL_FLOW_AMPLITUDE = tuple(
	min(1.0, ((value / 255 * SPECTRAL_FLOW_SENSITIVITY) ** 0.74))
	for value in range(256)
)


def _spectral_flow_hash(x_pos: float, y_pos: float) -> float:
	"""The prototype's deterministic 2D hash, used by its value noise."""
	value = math.sin(x_pos * 127.1 + y_pos * 311.7) * 43758.5453123
	return value - math.floor(value)


def _spectral_flow_noise(x_pos: float, y_pos: float) -> float:
	"""Smooth value noise matching the standalone Spectral Flow prototype."""
	x_floor = math.floor(x_pos)
	y_floor = math.floor(y_pos)
	x_fraction = x_pos - x_floor
	y_fraction = y_pos - y_floor
	x_smooth = x_fraction * x_fraction * (3.0 - 2.0 * x_fraction)
	y_smooth = y_fraction * y_fraction * (3.0 - 2.0 * y_fraction)
	top_left = _spectral_flow_hash(x_floor, y_floor)
	top_right = _spectral_flow_hash(x_floor + 1, y_floor)
	bottom_left = _spectral_flow_hash(x_floor, y_floor + 1)
	bottom_right = _spectral_flow_hash(x_floor + 1, y_floor + 1)
	return top_left + (top_right - top_left) * x_smooth + (bottom_left - top_left) * y_smooth \
		+ (top_left - top_right - bottom_left + bottom_right) * x_smooth * y_smooth


def _spectral_flow_fbm(x_pos: float, y_pos: float) -> float:
	"""Four-octave FBM using the same constants as the web demo."""
	value = 0.0
	amplitude = 0.54
	for _octave in range(4):
		value += amplitude * _spectral_flow_noise(x_pos, y_pos)
		x_pos = x_pos * 2.03 + 19.1
		y_pos = y_pos * 2.01 + 8.7
		amplitude *= 0.49
	return value


def build_spectro_lut(preset: int) -> list[bytes]:
	"""256-entry magnitude -> pixel LUT for the given preset, as 4-byte
	ARGB8888 pixels (B, G, R, A byte order, little-endian)."""
	stops = SPECTRO_PRESETS[preset % len(SPECTRO_PRESETS)][1]
	lut = []
	for i in range(256):
		p = i / 255
		r = g = b = 0
		for j in range(len(stops) - 1):
			p0, c0 = stops[j]
			p1, c1 = stops[j + 1]
			if p <= p1 or j == len(stops) - 2:
				t = 0.0 if p1 <= p0 else min(1.0, max(0.0, (p - p0) / (p1 - p0)))
				r = round(c0[0] + (c1[0] - c0[0]) * t)
				g = round(c0[1] + (c1[1] - c0[1]) * t)
				b = round(c0[2] + (c1[2] - c0[2]) * t)
				break
		lut.append(bytes((b, g, r, 255)))
	return lut


class GlassSpectrumWidget(Widget):
	"""24 glass bars with lit peak caps (the Candy Factory side panel spectrum).
	Fed from the same 24-band data as the top-panel spectrum."""

	kind = "vis_glass"
	name = N_("Visualiser: Glass Spectrum")
	min_w = 80
	min_h = 30
	single_instance = True

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		# Part of the Candy Factory skin: an empty slot otherwise
		if not tauon.aero.active:
			return
		pad = round(10 * tauon.gui.scale)
		tauon.fields.add((round(x), round(y), round(w), round(h)))
		tauon.aero.draw_glass_spectrum((x + pad, y + pad, max(1, w - pad * 2), max(1, h - pad * 2)))


class SpectrogramWidget(Widget):
	"""Scrolling spectrogram, built for the custom layout (the legacy top-panel
	spec2 one is preset-only and unfed on PHAZOR). Data: the PHAZOR vis thread
	feeds raw log-spaced spectrum columns (gui.spectrogram_bins tall) through
	gui.spectrogram_buffers whenever gui.spectrogram_in_widget is set (flagged by
	update_layout_do) — decoupled from gui.vis, so it runs alongside the bar
	visualiser rather than replacing it.

	Rendering: a ring texture of one column per sample, sized to the widget
	(just enough columns to span its width; recreated — newest history carried
	over — when the segment size settles after a change, never mid-drag). Each
	new column is one tiny update_texture write, and the visible window is
	at most two scaled blits per frame. Float (subpixel) dest rects + a
	fractional offset give a continuous scroll instead of a per-column step;
	linear filtering smooths both axes. (The Spectral Flow field is scrolled the
	same way: it is rebuilt well below the display rate, so each frame pans the
	last field by the true elapsed distance across a reserved strip of its newest
	columns rather than holding still until the next rebuild.) An adaptive playout buffer consumes the
	jittery producer queue at a smooth, self-pacing rate (holding a small column
	backlog as a cushion), so scroll velocity stays constant and occasional late
	frames or producer stalls are absorbed rather than shown as a lurch.
	The newest column slides in from the right edge. Magnitude values (0-255)
	are kept in a ring alongside the pixels so switching colour preset
	recolourises the whole history (per-byte plane translate, C speed for the
	standard palettes). The Spectral Flow palettes instead render a separate
	low-resolution 2D field from the whole raw history, warping both time and
	frequency sampling with four-octave value-noise FBM at 100% turbulence. It
	applies the prototype's 1.75x sensitivity, local spectral-flux edge, contour
	bands and palette mapping per field pixel, then scales the result smoothly on
	the GPU.
	This preserves the prototype's moving liquid islands rather than deforming or
	recolouring ordinary spectrogram columns. State
	is class-level: the widget is single-instance and this way the texture and
	history survive add/remove and layout reloads without SDL lifetime
	management on GC.
	"""

	kind = "vis_spectrogram"
	name = N_("Visualiser: Spectrogram")
	min_w = 60
	min_h = 40
	single_instance = True
	offscreen = False  # draws with the renderer directly at screen coords

	# get_spectrum_hires sqrt-magnitude that maps to full scale (4096 window:
	# magnitudes x2 vs get_spectrum, sqrt -> x1.41).
	NORM = 30.0
	GAMMA = 0.5
	RESIZE_SETTLE = 0.3  # s the requested size must hold before rebuilding
	FLOW_NATIVE_MAX_W = 620
	FLOW_NATIVE_MAX_H = 310
	FLOW_FALLBACK_MAX_W = 160
	FLOW_FALLBACK_MAX_H = 56
	FLOW_FRAME_PERIOD = 1 / 20          # pure-Python fallback field rate
	FLOW_NATIVE_FRAME_PERIOD = 1 / 30   # native field rate (~5 ms per render)
	# Between field renders the finished field is panned (see draw), so scroll
	# velocity is continuous instead of stepping at the field rate. The pan needs
	# a strip of not-yet-shown newest field columns to travel into; this is its
	# width in field pixels, about twice one render period's travel so a late
	# render still has somewhere to go.
	FLOW_PAN_MARGIN = 3.5
	# Analyser-style temporal smoothing for flow-mode history columns. Tauon
	# feeds raw FFT frames; the prototype's AnalyserNode smooths them, and
	# without that the flux edge and contour terms turn per-frame FFT variance
	# into a boiling field. Asymmetric so transients still punch through.
	FLOW_ATTACK = 0.58
	FLOW_RELEASE = 0.26

	_tex = None
	_tex_bins = 0
	_cols = 0                        # ring length (texture width), widget-sized
	_vals: bytearray | None = None   # row-major magnitudes, mirrors the texture
	_write = 0
	_filled = 0
	_lut: list[bytes] | None = None
	_lut_preset = -1
	_flow_tex = None
	_flow_w = 0
	_flow_h = 0
	_flow_last_render = 0.0
	_flow_dirty = True
	_flow_native = None
	_flow_native_checked = False
	_flow_pixels: bytearray | None = None
	_flow_palette: bytes | None = None
	_flow_palette_buffer = None
	_flow_smooth: list[float] | None = None  # per-bin temporal smoothing state
	_flow_render_scroll = 0.0                # scroll clock when the field was built
	_glass_tex = None                        # Candy Factory offscreen composite
	_glass_size = (0, 0)
	# Adaptive playout buffer. The producer appends columns at a jittery rate;
	# the display consumes them at a smooth, self-pacing rate instead of draining
	# the whole queue every frame. _col_period is seconds per on-screen column;
	# it slowly integrates to hold ~TARGET_BACKLOG columns queued, which makes it
	# converge on the true production rate without ever starving or piling up.
	# _frac_accum is the sub-column scroll position (0-1), advanced by real
	# elapsed time so velocity is constant regardless of frame/producer jitter.
	TARGET_BACKLOG = 2      # columns to keep queued (jitter cushion)
	ADAPT_RATE = 0.09       # per-second pull of _col_period toward the target
	_col_period = 1 / 50    # s per column (adapts to the real production rate)
	_frac_accum = 0.0       # sub-column scroll offset, 0-1
	_last_frame = 0.0       # monotonic time of the previous consumed frame
	_last_playing_state = PlayingState.STOPPED
	_drain_remaining = 0    # blank columns left before a stopped flow is empty
	_flow_phase = 0.0        # field-noise clock; frozen while paused/empty
	_pending_cols = 0
	_pending_since = 0.0
	_consumed = 0            # columns ever consumed; with _frac_accum, the scroll clock

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		# The palette's floor colour, as draw fills with (glass under Candy Factory)
		lut = type(self)._lut
		return ColourRGBA(lut[0][2], lut[0][1], lut[0][0], 255) if lut else None

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		gui = tauon.gui
		cls = SpectrogramWidget
		rect = (round(x), round(y), round(w), round(h))
		tauon.fields.add(rect)

		if tauon.prefs.backend != Backend.PHAZOR:
			tauon.ddt.text_background_colour = ColourRGBA(8, 8, 8, 255)
			tauon.ddt.text(
				(rect[0] + rect[2] // 2, rect[1] + rect[3] // 2 - round(8 * gui.scale), 2),
				_("Visualiser requires the Phazor backend"), ColourRGBA(110, 110, 110, 255), 212,
				max_w=rect[2] - round(8 * gui.scale))
			return

		bins = gui.spectrogram_bins
		self._ensure(tauon, bins, w, h)

		playing_state = tauon.pctl.playing_state
		playing = playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM)
		flow_mode = cls._lut_preset in SPECTRAL_FLOW_PRESETS

		# Adaptive playout: consume queued columns at a smooth, self-pacing rate
		# rather than draining the whole queue each frame. _col_period is nudged
		# toward holding TARGET_BACKLOG columns queued, so it settles at the true
		# production rate (no starvation, no pile-up); the sub-column remainder is
		# the scroll offset, advanced by real elapsed time for constant velocity.
		now = time.monotonic()
		if playing_state != cls._last_playing_state:
			cls._last_frame = now  # don't catch up across a pause/stop transition
			if playing:
				cls._drain_remaining = 0
			elif playing_state == PlayingState.STOPPED:
				# The adaptive playout normally retains a small FFT backlog. Those
				# columns belong to the track that just stopped; leaving them queued
				# creates a phantom first wave when playback starts again.
				gui.spectrogram_buffers.clear()
				cls._flow_smooth = None  # don't carry a decay tail into the next track
				if flow_mode:
					# Blank columns enter at the right and carry the remaining field off
					# the left. Keep _filled stable during this so the width does not
					# collapse; it becomes zero atomically when the final column exits.
					cls._drain_remaining = cls._filled
			cls._last_playing_state = playing_state

		draining = playing_state == PlayingState.STOPPED and flow_mode and cls._drain_remaining > 0
		if (playing or draining) and cls._last_frame:
			elapsed = min(0.1, max(0.0, now - cls._last_frame))
			cls._flow_phase += elapsed
			if playing:
				backlog = len(gui.spectrogram_buffers)
				# Slow integrator: more queued -> consume faster (shorter period).
				# Scaled by elapsed time so the settling rate — and with it the
				# scroll velocity's wobble — is the same on a 60 Hz and a 144 Hz
				# display instead of running 2.4x faster on the latter.
				cls._col_period *= 1.0 - (
					backlog - cls.TARGET_BACKLOG) * cls.ADAPT_RATE * elapsed
				cls._col_period = min(max(cls._col_period, 0.008), 0.05)
			cls._frac_accum += elapsed / cls._col_period
			guard = 0
			while cls._frac_accum >= 1.0:
				if playing:
					if not gui.spectrogram_buffers:
						cls._frac_accum = 1.0  # starved: hold the newest column in view
						break
					self._push_column(gui.spectrogram_buffers.pop(0), bins)
				else:
					self._push_empty_column(bins)
					cls._drain_remaining -= 1
					if cls._drain_remaining <= 0:
						cls._filled = 0
						cls._frac_accum = 0.0
						break
				cls._frac_accum -= 1.0
				guard += 1
				if guard >= 8:  # cap catch-up after a long stall (no visible lurch)
					cls._frac_accum = min(cls._frac_accum, 1.0)
					break
		cls._last_frame = now

		# Background in the palette's floor colour, so sparse history blends in.
		# Candy Factory lights the spectrogram additively over the glass instead:
		# its dark floor becomes the glass itself.
		glass = tauon.aero.active
		lut0 = cls._lut[0]
		if not glass:
			tauon.ddt.rect(rect, ColourRGBA(lut0[2], lut0[1], lut0[0], 255))
		field_blend = sdl3.SDL_BLENDMODE_ADD if glass else sdl3.SDL_BLENDMODE_NONE
		renderer = tauon.renderer
		# Candy Factory: light a black offscreen copy instead, then add that onto
		# the glass through the panel's rounded corners
		target = self._glass_target(tauon, rect[2], rect[3]) if glass and cls._filled else None
		if target is not None:
			prev_target = sdl3.get_render_target(renderer)
			sdl3.set_render_target(renderer, target)
			sdl3.set_render_draw_color(renderer, 0, 0, 0, 255)
			sdl3.render_clear(renderer)
			bx, by = x - rect[0], y - rect[1]
			clip = sdl3.Rect(0, 0, rect[2], rect[3])
		else:
			bx, by = x, y
			clip = sdl3.Rect(rect[0], rect[1], rect[2], rect[3])

		if cls._filled and flow_mode:
			period = cls.FLOW_NATIVE_FRAME_PERIOD if cls._flow_native is not None \
				else cls.FLOW_FRAME_PERIOD
			if cls._flow_dirty or (
					(playing or draining) and now - cls._flow_last_render >= period):
				self._render_flow_texture(bins)
				cls._flow_last_render = now
				cls._flow_render_scroll = cls._consumed + cls._frac_accum
				cls._flow_dirty = False
			# The field is expensive enough that it is rebuilt well below the
			# display rate. Rather than let it step, hold back the newest strip of
			# it and pan across that strip as the scroll clock advances: every
			# frame translates the same field by the true elapsed distance, so
			# motion is continuous and no edge is ever left uncovered. A late
			# render saturates the pan (a brief hold) instead of jumping.
			margin = min(cls.FLOW_PAN_MARGIN, cls._flow_w * 0.25)
			history_span = max(1, cls._cols - 2)
			advance = (cls._consumed + cls._frac_accum) - cls._flow_render_scroll
			pan = min(margin, max(0.0, advance * (cls._flow_w - 1) / history_span))
			src = sdl3.FRect(pan, 0, cls._flow_w - margin, cls._flow_h)
			# The prototype composites a blurred screen-blend copy behind the field.
			# A faint expanded additive pass gives SDL the same soft bloom without
			# maintaining another full-size render target.
			glow_pad = 3.0 * gui.scale
			glow_dst = sdl3.FRect(
				bx - glow_pad, by - glow_pad, w + glow_pad * 2, h + glow_pad * 2)
			sdl3.set_render_clip_rect(renderer, clip)
			sdl3.set_texture_blend_mode(cls._flow_tex, sdl3.SDL_BLENDMODE_ADD)
			sdl3.set_texture_alpha_mod(cls._flow_tex, 34)
			sdl3.render_texture(
				renderer, cls._flow_tex, src, glow_dst)
			sdl3.set_texture_alpha_mod(cls._flow_tex, 255)
			sdl3.set_texture_blend_mode(cls._flow_tex, field_blend)
			dst = sdl3.FRect(bx, by, w, h)
			sdl3.render_texture(
				renderer, cls._flow_tex, src, dst)
			sdl3.set_texture_blend_mode(cls._flow_tex, sdl3.SDL_BLENDMODE_NONE)
			sdl3.set_render_clip_rect(renderer, None)
		elif cls._filled:
			col_px = 1.5 * gui.scale
			offset = cls._frac_accum * col_px
			visible = min(cls._filled, int(w / col_px) + 2)
			newest = (cls._write - 1) % cls._cols
			start = (newest - visible + 1) % cls._cols
			if start + visible <= cls._cols:
				runs = [(start, visible)]
			else:
				runs = [(start, cls._cols - start), (0, visible - (cls._cols - start))]

			sdl3.set_render_clip_rect(renderer, clip)
			# The newest column's left edge sits at (right - offset): it is
			# revealed from the right edge as time passes, then the next column
			# lands exactly where it left off — constant leftward velocity.
			dx = bx + w - offset - (visible - 1) * col_px
			sdl3.set_texture_blend_mode(cls._tex, field_blend)
			for s, n in runs:
				src = sdl3.FRect(s, 0, n, bins)
				dst = sdl3.FRect(dx, by, n * col_px, h)
				sdl3.render_texture(renderer, cls._tex, src, dst)
				dx += n * col_px
			sdl3.set_texture_blend_mode(cls._tex, sdl3.SDL_BLENDMODE_NONE)
			sdl3.set_render_clip_rect(renderer, None)

		if target is not None:
			sdl3.set_render_target(renderer, prev_target)
			tauon.aero.panel_fill(rect, self.glass_panel or content_rect or rect, texture=target, rims=False)

		if tauon.coll(rect) and tauon.inp.right_click and tauon.is_level_zero(False):
			tauon.spectrogram_menu.activate()
			tauon.inp.right_click = False

		draining = playing_state == PlayingState.STOPPED and flow_mode and cls._drain_remaining > 0
		if playing or draining:
			gui.delay_frame(tauon.frame_pace())  # keep frames coming for the smooth scroll

	@staticmethod
	def _glass_target(tauon: Tauon, w: int, h: int):
		"""Render target for Candy Factory's rounded composite, exactly w x h."""
		cls = SpectrogramWidget
		if w <= 0 or h <= 0:
			return None
		if cls._glass_tex is None or cls._glass_size != (w, h):
			if cls._glass_tex is not None:
				sdl3.destroy_texture(cls._glass_tex)
			cls._glass_tex = sdl3.create_texture(
				tauon.renderer, sdl3.SDL_PIXELFORMAT_ARGB8888, sdl3.SDL_TEXTUREACCESS_TARGET, w, h)
			cls._glass_size = (w, h)
			if not cls._glass_tex:
				cls._glass_tex = None
				return None
			# Black where nothing is lit, so adding it leaves the glass as it was
			sdl3.set_texture_blend_mode(cls._glass_tex, sdl3.SDL_BLENDMODE_ADD)
		return cls._glass_tex

	def _ensure(self, tauon: Tauon, bins: int, w: float, h: float) -> None:
		cls = SpectrogramWidget
		# Ring length = just enough columns to span the widget's width.
		want = max(16, int(w / (1.5 * tauon.gui.scale)) + 3)
		if cls._tex is None or cls._tex_bins != bins:
			self._rebuild(tauon, bins, want)
		elif want != cls._cols:
			# The widget is being resized. Never rebuild mid-drag (edit-mode
			# segment drags deliver a new size every frame); otherwise wait for
			# the requested size to hold briefly (live window resizes stream
			# sizes too), then rebuild, carrying the newest history over.
			cm = tauon.custom
			dragging = cm.drag is not None or cm.widget_drag is not None
			now = time.monotonic()
			if dragging:
				cls._pending_cols = 0
			elif want != cls._pending_cols:
				cls._pending_cols = want
				cls._pending_since = now
			elif now - cls._pending_since >= cls.RESIZE_SETTLE:
				self._rebuild(tauon, bins, want)
		else:
			cls._pending_cols = 0
		if cls._lut_preset != tauon.prefs.spectrogram_colour:
			cls._lut_preset = tauon.prefs.spectrogram_colour
			cls._lut = build_spectro_lut(cls._lut_preset)
			self._recolour(bins)
			if cls._lut_preset in SPECTRAL_FLOW_PRESETS \
					and tauon.pctl.playing_state == PlayingState.STOPPED and cls._filled:
				cls._drain_remaining = cls._filled
				cls._last_frame = time.monotonic()
				tauon.gui.request_frame()
			elif cls._lut_preset not in SPECTRAL_FLOW_PRESETS:
				cls._drain_remaining = 0
		if cls._lut_preset in SPECTRAL_FLOW_PRESETS:
			self._ensure_flow_texture(tauon, bins, w, h)

	def _ensure_flow_texture(self, tauon: Tauon, bins: int, w: float, h: float) -> None:
		"""Create the high-resolution native (or compact fallback) field texture."""
		cls = SpectrogramWidget
		if not cls._flow_native_checked:
			try:
				native = tauon.aud.render_spectral_flow
				byte_pointer = ctypes.POINTER(ctypes.c_ubyte)
				native.argtypes = (
					byte_pointer,
					ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
					ctypes.c_float, ctypes.c_float,
					byte_pointer, byte_pointer,
					ctypes.c_int, ctypes.c_int,
				)
				native.restype = ctypes.c_int
				cls._flow_native = native
			except AttributeError:
				cls._flow_native = None
			cls._flow_native_checked = True
		if cls._flow_native is not None:
			# Match the prototype's own adaptive field sizing. At the live widget's
			# typical 840x196 size this is about 520x180, rather than 160x56.
			flow_w = min(cls.FLOW_NATIVE_MAX_W, max(320, round(w * 0.62)))
			flow_h = min(cls.FLOW_NATIVE_MAX_H, max(96, round(h * 0.92)))
		else:
			flow_w = min(cls.FLOW_FALLBACK_MAX_W, max(96, round(cls._cols * 0.55)))
			flow_h = min(cls.FLOW_FALLBACK_MAX_H, max(48, round(bins * 0.67)))
		if cls._flow_tex is not None and (cls._flow_w, cls._flow_h) == (flow_w, flow_h):
			return
		if cls._flow_tex is not None:
			sdl3.destroy_texture(cls._flow_tex)
		cls._flow_tex = sdl3.create_texture(
			tauon.renderer, sdl3.SDL_PIXELFORMAT_ARGB8888,
			sdl3.SDL_TEXTUREACCESS_STREAMING, flow_w, flow_h)
		sdl3.set_texture_scale_mode(cls._flow_tex, sdl3.SDL_SCALEMODE_LINEAR)
		sdl3.set_texture_blend_mode(cls._flow_tex, sdl3.SDL_BLENDMODE_NONE)
		cls._flow_w = flow_w
		cls._flow_h = flow_h
		cls._flow_pixels = None
		cls._flow_dirty = True

	def _rebuild(self, tauon: Tauon, bins: int, cols: int) -> None:
		"""Destroy and recreate the ring texture at ``cols`` columns, carrying
		over the newest min(filled, cols) columns of history."""
		cls = SpectrogramWidget
		old_vals, old_cols, old_write, old_filled = cls._vals, cls._cols, cls._write, cls._filled
		old_bins = cls._tex_bins
		if cls._tex is not None:
			sdl3.destroy_texture(cls._tex)
		cls._tex = sdl3.create_texture(
			tauon.renderer, sdl3.SDL_PIXELFORMAT_ARGB8888,
			sdl3.SDL_TEXTUREACCESS_STREAMING, cols, bins)
		sdl3.set_texture_scale_mode(cls._tex, sdl3.SDL_SCALEMODE_LINEAR)
		sdl3.set_texture_blend_mode(cls._tex, sdl3.SDL_BLENDMODE_NONE)
		cls._cols = cols
		cls._tex_bins = bins
		cls._vals = bytearray(cols * bins)
		keep = 0
		if old_vals is not None and old_filled and old_cols and old_bins == bins:
			# Copy the newest columns, oldest-first, to the start of the new
			# ring — per-row slice copies over the (max two) old-ring runs.
			keep = min(old_filled, cols)
			start = (old_write - keep) % old_cols
			if start + keep <= old_cols:
				runs = [(start, keep)]
			else:
				runs = [(start, old_cols - start), (0, keep - (old_cols - start))]
			dst = 0
			for s, n in runs:
				for row in range(bins):
					cls._vals[row * cols + dst:row * cols + dst + n] = \
						old_vals[row * old_cols + s:row * old_cols + s + n]
				dst += n
		cls._write = keep % cols
		cls._filled = keep
		cls._drain_remaining = min(cls._drain_remaining, keep)
		cls._flow_dirty = True
		cls._pending_cols = 0
		cls._lut_preset = -1  # force a LUT refresh + full texture upload

	def _push_column(self, col: list[float], bins: int) -> None:
		cls = SpectrogramWidget
		vals = cls._vals
		write = cls._write
		norm = cls.NORM
		gamma = cls.GAMMA
		flow = cls._lut_preset in SPECTRAL_FLOW_PRESETS
		smooth = cls._flow_smooth
		if flow and (smooth is None or len(smooth) != bins):
			smooth = cls._flow_smooth = [0.0] * bins
		attack = cls.FLOW_ATTACK
		release = cls.FLOW_RELEASE
		for i in range(min(bins, len(col))):
			v = col[i] / norm
			idx = 255 if v >= 1.0 else int((v ** gamma) * 255) if v > 0 else 0
			row = bins - 1 - i  # low frequencies at the bottom
			if flow:
				# Attack/release smoothing along time, standing in for the
				# prototype's analyser smoothing. Applied only in flow mode: the
				# ordinary palettes want the raw per-frame detail.
				previous = smooth[row]
				previous += (idx - previous) * (attack if idx > previous else release)
				smooth[row] = previous
				idx = int(previous)
			vals[row * cls._cols + write] = idx
		cls._consumed += 1
		if flow:
			cls._flow_dirty = True
		else:
			pix = self._colour_column(write, bins)
			rect = sdl3.Rect(write, 0, 1, bins)
			sdl3.update_texture(cls._tex, rect, pix, 4)
		cls._write = (write + 1) % cls._cols
		cls._filled = min(cls._filled + 1, cls._cols)

	def _push_empty_column(self, bins: int) -> None:
		"""Append one silent column while a stopped Spectral Flow drains."""
		cls = SpectrogramWidget
		write = cls._write
		for row in range(bins):
			cls._vals[row * cls._cols + write] = 0
		cls._flow_dirty = True
		cls._consumed += 1
		cls._write = (write + 1) % cls._cols

	def _colour_column(self, column: int, bins: int) -> bytes:
		"""Colour one physical history column for a standard preset."""
		cls = SpectrogramWidget
		pix = bytearray(bins * 4)
		for row in range(bins):
			idx = cls._vals[row * cls._cols + column]
			pix[row * 4:row * 4 + 4] = cls._lut[idx]
		return bytes(pix)

	@classmethod
	def _sample_flow_history(cls, age: float, row: float, bins: int) -> float:
		"""Bilinearly sample shaped amplitude from the logical history window."""
		if age < 0.0:
			age = 0.0
		elif age >= cls._filled:
			return 0.0
		if cls._filled < 1:
			return 0.0
		age0 = int(age)
		age1 = min(cls._filled - 1, age0 + 1)
		age_mix = age - age0
		row = min(bins - 1.0, max(0.0, row))
		row0 = int(row)
		row1 = min(bins - 1, row0 + 1)
		row_mix = row - row0
		column0 = (cls._write - 1 - age0) % cls._cols
		column1 = (cls._write - 1 - age1) % cls._cols
		amplitudes = SPECTRAL_FLOW_AMPLITUDE
		values = cls._vals
		upper0 = amplitudes[values[row0 * cls._cols + column0]]
		lower0 = amplitudes[values[row1 * cls._cols + column0]]
		upper1 = amplitudes[values[row0 * cls._cols + column1]]
		lower1 = amplitudes[values[row1 * cls._cols + column1]]
		value0 = upper0 + (lower0 - upper0) * row_mix
		value1 = upper1 + (lower1 - upper1) * row_mix
		return value0 + (value1 - value0) * age_mix

	@classmethod
	def _build_flow_source(cls, bins: int, width: int, height: int) -> list[float]:
		"""Resample Tauon's sharp FFT history into the demo's broader bands."""
		source = [0.0] * (width * height)
		if not cls._filled:
			return source
		amplitudes = SPECTRAL_FLOW_AMPLITUDE
		values = cls._vals
		history_span = max(1, cls._cols - 2)
		x_denominator = max(1, width - 1)
		y_denominator = max(1, height - 1)
		frequency_radius = max(2.0, bins / 40.0)
		row_samples: list[tuple[int, int, int, int, int]] = []
		for y_pos in range(height):
			base_row = y_pos / y_denominator * (bins - 1)
			row_samples.append(tuple(
				round(min(bins - 1.0, max(0.0, base_row + offset))) * cls._cols
				for offset in (
					-frequency_radius, -frequency_radius * 0.5, 0.0,
					frequency_radius * 0.5, frequency_radius,
				)
			))
		for x_pos in range(width):
			age = (1.0 - x_pos / x_denominator) * history_span - cls._frac_accum
			if age < 0.0:
				age = 0.0
			elif age >= cls._filled:
				continue
			leading_gain = 1.0
			if cls._filled < cls._cols - 1:
				amount = min(1.0, max(0.0, (cls._filled - 1.0 - age) / 4.0))
				leading_gain = amount * amount * (3.0 - 2.0 * amount)
			age0 = int(age)
			age1 = min(cls._filled - 1, age0 + 1)
			age_mix = age - age0
			column0 = (cls._write - 1 - age0) % cls._cols
			column1 = (cls._write - 1 - age1) % cls._cols
			for y_pos in range(height):
				low_offset, mid_low_offset, centre_offset, mid_high_offset, high_offset = row_samples[y_pos]
				low0 = amplitudes[values[low_offset + column0]]
				mid_low0 = amplitudes[values[mid_low_offset + column0]]
				centre0 = amplitudes[values[centre_offset + column0]]
				mid_high0 = amplitudes[values[mid_high_offset + column0]]
				high0 = amplitudes[values[high_offset + column0]]
				low1 = amplitudes[values[low_offset + column1]]
				mid_low1 = amplitudes[values[mid_low_offset + column1]]
				centre1 = amplitudes[values[centre_offset + column1]]
				mid_high1 = amplitudes[values[mid_high_offset + column1]]
				high1 = amplitudes[values[high_offset + column1]]
				smoothed0 = low0 * 0.1 + mid_low0 * 0.22 + centre0 * 0.36 + mid_high0 * 0.22 + high0 * 0.1
				smoothed1 = low1 * 0.1 + mid_low1 * 0.22 + centre1 * 0.36 + mid_high1 * 0.22 + high1 * 0.1
				broad0 = smoothed0 * 0.25 + max(low0, mid_low0, centre0, mid_high0, high0) * 0.75
				broad1 = smoothed1 * 0.25 + max(low1, mid_low1, centre1, mid_high1, high1) * 0.75
				source[y_pos * width + x_pos] = min(
					1.0, (broad0 + (broad1 - broad0) * age_mix) * leading_gain)

		# A soft dilation turns isolated harmonic lines into the connected spectral
		# envelope produced by the demo's analyser smoothing and persistence. The
		# subsequent FBM pass deforms this envelope into cells; it is not a blur of
		# the final coloured image.
		expanded = source.copy()
		for y_pos in range(height):
			row_offset = y_pos * width
			upper_offset = max(0, y_pos - 1) * width
			lower_offset = min(height - 1, y_pos + 1) * width
			for x_pos in range(width):
				centre = source[row_offset + x_pos]
				left = source[row_offset + max(0, x_pos - 1)]
				right = source[row_offset + min(width - 1, x_pos + 1)]
				upper = source[upper_offset + x_pos]
				lower = source[lower_offset + x_pos]
				neighbour_peak = max(left, right, upper, lower)
				neighbour_mean = (left + right + upper + lower) * 0.25
				expanded[row_offset + x_pos] = min(
					1.0, centre * 0.55 + neighbour_peak * 0.35 + neighbour_mean * 0.18)
		return expanded

	@classmethod
	def _build_flow_pixels(cls, bins: int) -> bytes:
		"""Render the prototype-style turbulent 2D field into BGRA pixels."""
		width = cls._flow_w
		height = cls._flow_h
		pixels = bytearray(width * height * 4)
		phase = cls._flow_phase
		age_scale = cls._cols / 512
		row_scale = bins / 144
		frac = cls._frac_accum
		lut = cls._lut
		history_span = max(1, cls._cols - 2)
		pixel_offset = 0
		x_denominator = max(1, width - 1)
		y_denominator = max(1, height - 1)
		x_normalized = [x_pos / x_denominator for x_pos in range(width)]
		edge_warp = []
		for xn in x_normalized:
			amount = min(1.0, min(xn, 1.0 - xn) / 0.06)
			edge_warp.append(amount * amount * (3.0 - 2.0 * amount))
		y_normalized = [1.0 - y_pos / y_denominator for y_pos in range(height)]
		base_rows = [y_pos / y_denominator * (bins - 1) for y_pos in range(height)]
		base_ages = [(1.0 - xn) * history_span - frac for xn in x_normalized]
		temporal_y = [math.sin(yn * 17.0 + phase * 0.88) * 3.0 for yn in y_normalized]
		source_height = min(height, 24)
		source_map = cls._build_flow_source(bins, width, source_height)

		def sample_source(age: float, row: float) -> float:
			if age < 0.0:
				age = 0.0
			elif age >= cls._filled:
				return 0.0
			# Frequency has no temporal "outside" to drain into. Extend the
			# nearest FFT band when turbulence crosses the top/bottom boundary,
			# matching the prototype's clamped warped-band sampling.
			row = min(bins - 1.0, max(0.0, row))
			x_source = (1.0 - age / history_span) * (width - 1)
			x_source = min(width - 1.0, max(0.0, x_source))
			y_source = row / max(1, bins - 1) * (source_height - 1)
			x0 = int(x_source)
			y0 = int(y_source)
			x1 = min(width - 1, x0 + 1)
			y1 = min(source_height - 1, y0 + 1)
			x_mix = x_source - x0
			y_mix = y_source - y0
			top = source_map[y0 * width + x0] + (
				source_map[y0 * width + x1] - source_map[y0 * width + x0]) * x_mix
			bottom = source_map[y1 * width + x0] + (
				source_map[y1 * width + x1] - source_map[y1 * width + x0]) * x_mix
			return top + (bottom - top) * y_mix

		# Build the prototype's three four-octave FBM fields on a compact grid,
		# then bilinearly expand them below. This retains its irregular, organic
		# advection while avoiding hundreds of thousands of Python sin calls per
		# frame. The final colour field remains at the texture's full resolution.
		noise_width = min(width, max(32, width // 6 + 1))
		noise_height = min(height, max(20, height // 3 + 1))
		warp_a_map: list[float] = []
		warp_b_map: list[float] = []
		detail_map: list[float] = []
		for noise_y in range(noise_height):
			yn = 1.0 - noise_y / max(1, noise_height - 1)
			for noise_x in range(noise_width):
				xn = noise_x / max(1, noise_width - 1)
				warp_a_map.append(_spectral_flow_fbm(
					xn * 4.1 - phase * 0.168,
					yn * 3.6 + phase * 0.056,
				) - 0.5)
				warp_b_map.append(_spectral_flow_fbm(
					xn * 8.2 + 17.3,
					yn * 7.7 - phase * 0.104,
				) - 0.5)
				detail_map.append(_spectral_flow_fbm(
					xn * 12.0 + phase * 0.08,
					yn * 11.0 - phase * 0.08,
				) - 0.5)

		x_noise_samples: list[tuple[int, int, float]] = []
		for x_pos in range(width):
			x_noise = x_pos / x_denominator * (noise_width - 1)
			x0 = int(x_noise)
			x_noise_samples.append((x0, min(noise_width - 1, x0 + 1), x_noise - x0))
		y_noise_samples: list[tuple[int, int, float]] = []
		for y_pos in range(height):
			y_noise = y_pos / y_denominator * (noise_height - 1)
			y0 = int(y_noise)
			y_noise_samples.append((
				y0 * noise_width,
				min(noise_height - 1, y0 + 1) * noise_width,
				y_noise - y0,
			))
		vignette_x = [math.sin(math.pi * xn) for xn in x_normalized]
		vignette_y = [math.sin(math.pi * (1.0 - abs(yn - 0.5) * 0.35)) for yn in y_normalized]
		response_gain = 0.86 + SPECTRAL_FLOW_SENSITIVITY * 0.13

		def interpolate(
				field: list[float], x0: int, x1: int, x_mix: float,
				y0_offset: int, y1_offset: int, y_mix: float,
		) -> float:
			top = field[y0_offset + x0] + (field[y0_offset + x1] - field[y0_offset + x0]) * x_mix
			bottom = field[y1_offset + x0] + (field[y1_offset + x1] - field[y1_offset + x0]) * x_mix
			return top + (bottom - top) * y_mix

		for y_pos in range(height):
			base_row = base_rows[y_pos]
			y0_offset, y1_offset, y_mix = y_noise_samples[y_pos]
			for x_pos in range(width):
				x0, x1, x_mix = x_noise_samples[x_pos]
				warp_a = interpolate(warp_a_map, x0, x1, x_mix, y0_offset, y1_offset, y_mix)
				warp_b = interpolate(warp_b_map, x0, x1, x_mix, y0_offset, y1_offset, y_mix)
				detail = interpolate(detail_map, x0, x1, x_mix, y0_offset, y1_offset, y_mix)
				warped_row = base_row - (
					warp_a * 20.0 + warp_b * 7.0) * row_scale * SPECTRAL_FLOW_TURBULENCE
				temporal_age = base_ages[x_pos] + (
					warp_b * 16.0 + temporal_y[y_pos]
				) * age_scale * SPECTRAL_FLOW_TURBULENCE * edge_warp[x_pos]

				raw = sample_source(temporal_age, warped_row)
				neighbor = sample_source(
					temporal_age + 3.0 * age_scale,
					warped_row + 2.0 * row_scale,
				)
				# The contour term compares against an older neighbour. At the
				# left edge that neighbour can lie just beyond retained history;
				# extending the current sample there avoids interpreting the history
				# boundary as a bright spectral transition. Raw still becomes zero
				# outside the field, so stopped playback continues to drain cleanly.
				if temporal_age + 3.0 * age_scale >= cls._filled:
					neighbor = raw
				value = min(1.0, (
					raw * (0.88 + detail * 0.3) + max(0.0, raw - neighbor) * 0.48
				) * response_gain)
				islands = min(1.0, max(0.0, (value - 0.07) / 0.5))
				islands = islands * islands * (3.0 - 2.0 * islands)
				contour = 0.5 + 0.5 * math.sin(value * 13.5 + warp_a * 7.4 + detail * 2.8)
				colour_value = min(1.0, islands * (0.27 + value * 0.63 + contour * 0.17))
				# Preserve a gentle edge rolloff without the dark vertical curtains
				# produced by the prototype's heavier horizontal vignette.
				vignette = 0.9 + 0.1 * vignette_x[x_pos] * vignette_y[y_pos]
				palette_index = round(colour_value * vignette * 255)
				pixels[pixel_offset:pixel_offset + 4] = lut[palette_index]
				pixel_offset += 4
		return bytes(pixels)

	def _render_flow_texture(self, bins: int) -> None:
		cls = SpectrogramWidget
		if cls._flow_native is not None:
			pixel_count = cls._flow_w * cls._flow_h * 4
			if cls._flow_pixels is None or len(cls._flow_pixels) != pixel_count:
				cls._flow_pixels = bytearray(pixel_count)
			palette = b"".join(cls._lut)
			if palette != cls._flow_palette:
				cls._flow_palette = palette
				cls._flow_palette_buffer = (ctypes.c_ubyte * len(palette)).from_buffer_copy(palette)
			history_buffer = (ctypes.c_ubyte * len(cls._vals)).from_buffer(cls._vals)
			pixel_buffer = (ctypes.c_ubyte * pixel_count).from_buffer(cls._flow_pixels)
			status = cls._flow_native(
				history_buffer,
				cls._cols,
				bins,
				cls._write,
				cls._filled,
				cls._frac_accum,
				cls._flow_phase,
				cls._flow_palette_buffer,
				pixel_buffer,
				cls._flow_w,
				cls._flow_h,
			)
			if status:
				logging.warning("Native Spectral Flow render failed with status %d", status)
				return
			sdl3.update_texture(
				cls._flow_tex, None, pixel_buffer, cls._flow_w * 4)
			return
		pixels = cls._build_flow_pixels(bins)
		sdl3.update_texture(cls._flow_tex, None, pixels, cls._flow_w * 4)

	def _recolour(self, bins: int) -> None:
		"""Rewrite the whole texture from the magnitude ring with the current
		LUT, or invalidate the separate Spectral Flow field texture."""
		cls = SpectrogramWidget
		if cls._lut_preset in SPECTRAL_FLOW_PRESETS:
			cls._flow_dirty = True
			return

		vals = bytes(cls._vals)
		out = bytearray(len(vals) * 4)
		for plane in range(4):
			table = bytes(cls._lut[i][plane] for i in range(256))
			out[plane::4] = vals.translate(table)
		sdl3.update_texture(cls._tex, None, bytes(out), cls._cols * 4)


class TopPanelWidget(Widget):
	"""The real Top Panel, drawn into an arbitrary rect.

	The existing TopPanel.render() draws at y=0 across the full window width and
	reads tauon.window_size[0] for layout. To place it anywhere we render it
	through the engine's offscreen scratch texture (so output is captured from a
	(0,0) origin and blitted to the segment) and temporarily narrow
	window_size[0] to the segment width so its contents lay out within it.

	Input is neutralised during this reframed render (mouse moved off-screen) so
	it draws in a clean resting state and doesn't fight the engine's own input
	handling. Live interactivity inside custom mode is a separate step (it needs
	custom mode to own the frame's input rather than overlay it).
	"""

	kind = "top_panel"
	name = N_("Header Bar")
	lock_v = True
	fixed_h = 30
	min_w = 80
	min_h = 20
	single_instance = True
	edit_label = False
	offscreen = True

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.top_panel_background

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		# Offscreen mode: the engine has already reframed the coordinate space
		# (window width, mouse, fields offset) and set the scratch render target,
		# so the panel just renders at its native (0, 0) origin and is blitted to
		# the real segment. It draws — and, in view mode, handles input — within
		# the reframed space.
		gui = tauon.gui
		if AERO_TOP_EXTRA and h > gui.panelY2:
			# Candy Factory's glass is taller than the row: centre the row in it
			# (TopPanel lays itself out from panelY)
			panel_y = gui.panelY
			gui.panelY = gui.panelY2 + round((h - gui.panelY2) / 2)
			try:
				tauon.top_panel.render()
			finally:
				gui.panelY = panel_y
			return
		tauon.top_panel.render()


class PlaybackPanelWidget(Widget):
	"""The real Playback panel (bottom bar), drawn into an arbitrary rect.

	The bottom bar is bottom-anchored — it draws at y = window_size[1] - panelBY
	and precomputes its layout (seek/volume bars) in update() from the window
	size. The engine narrows window_size to the segment (so the bar lands at the
	scratch (0, 0) origin), and we call update() here so its bars re-lay out for
	the segment before render(). Honours prefs.shuffle_lock like the standard
	path (the album-shuffle variant uses a different bar object).
	"""

	kind = "playback_panel"
	name = N_("Playback Panel")
	lock_v = True
	fixed_h = 51  # = panelBY at scale 1
	min_w = 120
	min_h = 30
	single_instance = True
	edit_label = False
	offscreen = True

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.bottom_panel_colour

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		# The standard path sets this before rendering the bar; the bar's text
		# blends against it, so a stale colour from another widget bleeds through.
		tauon.ddt.text_background_colour = tauon.colours.bottom_panel_colour
		bar = tauon.bottom_bar_ao1 if tauon.prefs.shuffle_lock else tauon.bottom_bar1
		# Both bars lay themselves out from window_size[1] - panelBY, which in
		# the standard layout is their own height. Here the segment IS the bar,
		# so panelBY has to be the segment height for the duration -- otherwise
		# the classic view's panel choice leaks in: with the Feux panel enabled
		# there, panelBY is its taller height, and this bar puts its seek bar
		# above the top of the scratch (so it never gets blitted) and drags the
		# title up with it.
		if tauon.aero.active and not tauon.prefs.shuffle_lock:
			# Candy Factory's own compact panel
			tauon.aero.compact_bar.render(h)
			return
		panel_by = tauon.gui.panelBY
		tauon.gui.panelBY = round(h)
		try:
			bar.update()
			bar.render()
		finally:
			tauon.gui.panelBY = panel_by


def buffering_stripes(
	x: int, y: int, w: int, h: int, period: int, phase: float, row: int = 1,
) -> Iterator[tuple[int, int, int, int]]:
	"""Spans of 45 degree stripes filling a rect, row pixels high, half a period wide and moved along by phase (0 to 1)."""
	if w <= 0 or h <= 0 or period <= 0:
		return
	width = period // 2
	offset = round(phase * period)
	for top in range(0, h, row):
		height = min(row, h - top)
		# Leans right going up, like the classic panel's shard
		start = offset + (h - height - top)
		start -= (start + width) // period * period + period
		while start < w:
			left, right = max(start, 0), min(start + width, w)
			if right > left:
				yield (x + left, y + top, right - left, height)
			start += period


class FeuxBar:
	"""Renderer for the "Playback panel: Feux" widget.

	A roomier take on the bottom bar, split into three pods by hairlines:
	cover art and the track title on the left, transport plus a solid scrub
	bar in the middle, shuffle / repeat / volume / menu on the right.

	Colours come from the same theme roles the standard bar uses
	(bottom_panel_colour, the media/mode button roles, the seek and volume
	bar roles) and go through the same art tinting (style_overlay), so the
	panel reacts to an art background the way BottomBarType1 does. Every
	foreground is then corrected with ensure_contrast() against the surface
	actually behind it, so the panel is readable on light themes as well as
	dark ones without needing its own colour table.

	Owned by PlaybackPanelFeuxWidget, which renders it offscreen: the engine
	narrows window_size to the segment first, so this fills that segment from
	the scratch origin. The segment's height is the user's to drag -- the art
	keeps a constant padding and grows into it, the pods lay out off a centre
	line that stays centred, and the width the art takes comes out of the
	scrub bar. PANEL_H is only the height it starts at.
	"""

	PANEL_H = 66   # unscaled; the widget's default height, not a limit
	POD1_W  = 264  # now-playing pod, at the default height -- the drag default
	# Drag bounds for the now-playing pod (prefs.feux_panel_pod1_w), unscaled.
	# The floor is the default itself: the pod is already as tight as the title
	# wants, so the drag only ever buys it more room, never takes room back off
	# it. The ceiling keeps the transport somewhere to sit. The panel clamps to
	# the room the segment actually has on top of these.
	POD1_MIN_W = POD1_W
	POD1_MAX_W = 520
	POD1_GRAB  = 4    # unscaled; half the width of the divider's hot spot
	ART     = 56   # art at the default height; derived from PAD in practice
	PAD     = 5    # constant gap above and below the art -- see _art_size
	DISC    = 38
	STOP_D  = 28
	VOL_W   = 88
	BAR_H   = 7
	BUFFER_LIFT = 0.05  # how far buffering stripes sit from the bar's lightness, as on the classic panel

	# Glint: a band of light crossing the disc on every transport state
	# change (see _draw_glint). SWAP is the fraction of the sweep at which
	# the glyph changes -- the light is over it by then, so the change
	# happens inside the flash rather than a beat before it. Set it to 0 for
	# an instant swap with the glint as pure decoration.
	GLINT_TIME = 0.20   # seconds for one sweep
	GLINT_W    = 15     # unscaled band width, measured across the sweep
	GLINT_SWAP = 0.40
	GLINT_PEAK = 115    # alpha at the middle of the band

	LOVED_COLOUR = ColourRGBA(244, 100, 100, 255)

	# Waveform needles (prefs.feux_panel_waveform), unscaled. Each needle
	# owns NEEDLE_STEP px of the bar; NEEDLE_GAP of that opens up between
	# them once its waveform data arrives.
	NEEDLE_STEP = 3
	NEEDLE_GAP  = 1
	NEEDLE_MIN  = 0.75   # half height at silence
	NEEDLE_TIME = 0.8    # seconds to unzip and rise, or settle and close
	# Lightness pushed into the seek colours, away from the backdrop: thin
	# needles read darker than the solid bar they come out of.
	NEEDLE_LIFT_FILL = 0.24
	NEEDLE_LIFT_BG   = 0.14
	# Saturation scale for the played needles, so the lift doesn't wash them out.
	NEEDLE_SAT_FILL  = 0.4
	# Extra lift for grey fills, which saturation can't help. Fades out by
	# NEEDLE_GREY_SAT saturation.
	NEEDLE_LIFT_GREY = 0.12
	NEEDLE_GREY_SAT  = 0.3

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.gui = tauon.gui
		self.ddt = tauon.ddt
		self.inp = tauon.inp
		self.pctl = tauon.pctl
		self.colours = tauon.colours
		self.coll = tauon.coll
		self.fields = tauon.fields
		self.assets: dict[str, object] | None = None
		self.seek_drag = False
		self.seek_value = 0.0
		self.vol_drag = False
		self.pod1_drag = False
		self.pod1_grab = 0.0   # pointer offset from the divider when grabbed
		self._on_seek = False
		self.glint = Timer(force=100)          # expired: no glint on the first frame
		self.glint_playing: bool | None = None
		self.needles = Needles(self.NEEDLE_TIME)

	# -- assets ---------------------------------------------------------

	def _load_assets(self) -> dict:
		if self.assets is None:
			from tauon.t_modules.t_main import asset_loader  # local import avoids cycle
			bag = self.tauon.bag
			names = (
				"feux-bb", "feux-ff", "feux-play", "feux-pause", "feux-stop",
				"feux-disc", "feux-disc-sm", "feux-heart", "feux-heart-on",
				"feux-menu", "feux-shuffle", "feux-shuffle-off", "feux-shuffle-a",
				"feux-repeat", "feux-repeat-off", "feux-repeat-a",
				"feux-corner-tl", "feux-corner-tr", "feux-corner-bl", "feux-corner-br",
			)
			self.assets = {
				n: asset_loader(bag, bag.loaded_asset_dc, n + ".png", True) for n in names
			}
		return self.assets

	# -- colour ---------------------------------------------------------

	def _s(self, value: float) -> int:
		return round(value * self.gui.scale)

	def _art_size(self, h: int) -> int:
		"""Side of the cover art in a panel `h` tall.

		The padding around the art is what stays constant as the panel is
		resized, so the art itself takes up the slack -- a taller panel shows
		bigger art rather than more empty space. At the default PANEL_H this
		is exactly ART.
		"""
		return max(self._s(20), h - 2 * self._s(self.PAD))

	def _text_x(self, art: int, show_art: bool) -> int:
		"""Where the now-playing text starts.

		Past the art normally; hard against the panel's left edge when the art
		is hidden (prefs.feux_panel_art), with only the margin the art itself
		would have kept.
		"""
		if not show_art:
			return self._s(self.PAD + 6)
		return self._s(self.PAD) + art + self._s(10)

	def _backdrop(self, panel: ColourRGBA, x: float, y: float) -> ColourRGBA:
		"""The opaque surface actually behind an element: the panel fill
		blended over whatever the art background is showing locally."""
		sample = self.tauon.style_overlay.sample_background(x, y)
		if sample is None:
			return ColourRGBA(panel.r, panel.g, panel.b, 255)
		f = panel.a / 255
		return ColourRGBA(
			round(panel.r * f + sample.r * (1 - f)),
			round(panel.g * f + sample.g * (1 - f)),
			round(panel.b * f + sample.b * (1 - f)), 255)

	def _tint(self, colour: ColourRGBA, x: float, y: float, panel: ColourRGBA,
			amount: float = 0.2, boost: float = 1.0) -> ColourRGBA:
		return self.tauon.style_overlay.tint_from_background(colour, x, y, amount, panel, boost)

	def _fg(self, colour: ColourRGBA, backdrop: ColourRGBA, minimum: float = 3.0) -> ColourRGBA:
		"""A foreground role, corrected to stay readable on this surface."""
		return ensure_contrast(colour, backdrop, minimum)

	def _text_y(self, font: int, centre: float) -> int:
		"""The y to pass ddt.text() to sit `font` visually centred on `centre`.

		ddt.text() takes y as a baseline anchor pulled back by a fixed
		13 * scale, so text of any size shares an alignment line at
		y + 13 * scale; from there the cap-height centre is about 0.35 em
		above the baseline.
		"""
		points = self.ddt.f_dict.get(font, (None, 0, 9 * self.gui.scale))[2]
		pixels = points * 4 / 3  # Pango points at 96 dpi
		return round(centre - 13 * self.gui.scale + pixels * 0.35)

	def _time_texts(self) -> tuple[str, str | None]:
		"""The readout for gui.display_time_mode, as (time, total or None)."""
		return self.tauon.bottom_bar1.time_texts()

	def _time_w(self, text: str) -> int:
		"""Width of a time readout measured with the font's widest digit, so
		the scrub bar's end doesn't shift as the seconds tick."""
		ddt = self.ddt
		wide = max("0123456789", key=lambda d: ddt.get_text_w(d, 212))
		return max(ddt.get_text_w(text, 212), ddt.get_text_w(text.translate(str.maketrans("0123456789", wide * 10)), 212))

	def _tip(self, tip: ToolTip, x: float, y: float, text: str) -> None:
		"""Tooltips are drawn later in the frame, at real screen coordinates,
		so a widget rendering in its own local space has to convert first."""
		sx, sy = self.inp.to_screen(x, y)
		tip.test(sx, sy, text)

	def _close(self, menu) -> None:
		"""Deactivate a menu this panel opened, clearing the class-wide flag
		when it was the last one up (render_menus() tears the popup window
		down on the frame no menu is active)."""
		from tauon.t_modules.t_main import Menu  # local import avoids cycle
		menu.active = False
		for m in Menu.instances:
			if m.active:
				break
		else:
			Menu.active = False

	def _step(self, colour: ColourRGBA, amount: float) -> ColourRGBA:
		"""Move a surface colour `amount` in lightness, away from itself, with
		its hue and saturation untouched.

		Furniture derived this way inherits the panel's tint instead of
		flattening to grey, and the direction flips on a light panel so the
		same call reads as a lift on dark and a recess on light.
		"""
		return rgb_add_hls(colour, l=amount if test_lumi(colour) > 0.5 else -amount)

	def _mix(self, a: ColourRGBA, b: ColourRGBA, amount: float) -> ColourRGBA:
		return ColourRGBA(
			round(a.r + (b.r - a.r) * amount),
			round(a.g + (b.g - a.g) * amount),
			round(a.b + (b.b - a.b) * amount), a.a)

	# -- render ---------------------------------------------------------

	def render(self, height: float | None = None) -> None:
		"""Draw the panel `height` tall against the bottom of the current
		window space. `height` defaults to the whole of it, which is what the
		layout widget wants (the engine has narrowed window_size to the
		segment); the standard layout passes gui.panelBY instead, so the panel
		is a bar along the bottom of the real window.
		"""
		tauon = self.tauon
		gui = self.gui
		ddt = self.ddt
		inp = self.inp
		pctl = self.pctl
		colours = self.colours
		a = self._load_assets()

		w = round(tauon.window_size[0])
		# Whatever height it has been given, everything lays out off `mid`,
		# which stays centred in it.
		h = round(height) if height is not None else round(tauon.window_size[1])
		top = round(tauon.window_size[1]) - h
		mid = top + h // 2
		art = self._art_size(h)
		show_art = self.tauon.prefs.feux_panel_art
		panel = colours.bottom_panel_colour

		# Match the standard bar: punch the panel colour in (for window
		# transparency) unless art is showing underneath, then blend over it.
		if not gui.backdrop:
			sdl3.set_render_draw_blend_mode(self.tauon.renderer, sdl3.SDL_BLENDMODE_NONE)
		ddt.rect((0, top, w, h), panel)
		sdl3.set_render_draw_blend_mode(self.tauon.renderer, sdl3.SDL_BLENDMODE_BLEND)
		ddt.text_background_colour = panel

		back_l = self._backdrop(panel, self._s(60), mid)
		back_c = self._backdrop(panel, w // 2, mid)
		back_r = self._backdrop(panel, w - self._s(80), mid)
		ink = ColourRGBA(255, 255, 255, 255) if test_lumi(back_c) > 0.5 else ColourRGBA(0, 0, 0, 255)
		hairline = self._mix(back_c, ink, 0.10)

		# Pod widths. The right pod is measured from its real contents so the
		# divider lands on it; both collapse on a narrow segment.
		aero = tauon.aero if tauon.aero.active else None
		if aero is not None:
			# Candy Factory: LED pills for the modes, and a speaker before the volume tube
			pod3_w = (self._s(16) + self._pill_w(a["feux-shuffle"]) + self._s(9) + self._pill_w(a["feux-repeat"])
				+ self._s(16) + self._s(24) + self._s(self.VOL_W) + self._s(16) + a["feux-menu"].w + self._s(18))
			hairline = ColourRGBA(225, 232, 242, 22) if aero.mono > 0.5 else ColourRGBA(150, 215, 255, 26)
		else:
			pod3_w = (self._s(16) + a["feux-shuffle"].w + self._s(9) + a["feux-repeat"].w
				+ self._s(16) + self._s(self.VOL_W) + self._s(16) + a["feux-menu"].w + self._s(18))
		if tauon.prefs.volume_locked:
			# No volume bar (or speaker): the modes sit next to the menu
			pod3_w -= self._s(self.VOL_W) + self._s(9) +(self._s(24) if aero is not None else 0)
		show_right = w > pod3_w + self._s(430)
		if not show_right:
			pod3_w = 0
		# Wider art pushes the divider right, so the title keeps its width and
		# the space comes out of the middle pod (i.e. the scrub bar). The floor
		# is the art plus the same sliver of title it leaves at the default
		# height, so a narrow segment still never runs the art past the line.
		grown = art - self._s(self.ART)
		pod1_min = self._s(110) + grown
		# The divider is the user's to drag (see _drag_divider): the pod width
		# is a preference in unscaled pixels, so it keeps its proportions
		# across a scale change, and what it takes comes out of pod 2 -- i.e.
		# out of the scrub bar. `room` is the most this segment can spare.
		room = max(pod1_min, w - pod3_w - self._s(250))
		base = min(max(tauon.prefs.feux_panel_pod1_w, self.POD1_MIN_W), self.POD1_MAX_W)
		pod1_w = min(self._s(base) + grown, room)
		pod2_right = w - pod3_w

		# Ahead of the pod, so the grab takes the click before the title's
		# click-through does on the sliver where the two rects meet.
		if pod1_w > pod1_min:
			self._drag_divider(top, h, pod1_w, grown, room)
		else:
			self.pod1_drag = False

		self._draw_now_playing(top, h, mid, pod1_w, art, show_art, panel, back_l)
		line_w = max(1, self._s(1))
		# Inset from both ends, so the divider stays centred and keeps a
		# sensible length whether the panel is squat or tall.
		line_y = min(self._s(16), h // 4)
		if pod1_w > pod1_min:
			ddt.rect((pod1_w, top + line_y, line_w, h - line_y * 2), hairline)
		self._draw_transport(top, h, mid, pod1_w, pod2_right, panel, back_c, ink)
		if show_right:
			ddt.rect((pod2_right, top + line_y, line_w, h - line_y * 2), hairline)
			self._draw_modes(top, h, mid, w, panel, back_r)

		# Right-click anywhere the pods did not claim opens the panel's context
		# menu, as it does on the standard bar. Each pod consumes the click for
		# its own menu first, so only what is left reaches here.
		if inp.right_click and self.coll((0, top, w, h)):
			tauon.mode_menu.activate()
			inp.right_click = False

		# Wheel anywhere over the panel that isn't the scrub bar sets volume,
		# as it does on the standard bar.
		if inp.mouse_wheel != 0 and self.coll((0, top, w, h)) and not self._on_seek and not tauon.prefs.volume_locked:
			pctl.player_volume = min(100, max(0, pctl.player_volume + (
				inp.mouse_wheel * self.tauon.prefs.volume_wheel_increment)))
			pctl.set_volume()
			gui.request_frame()

	# -- pods -----------------------------------------------------------

	def _drag_divider(self, top: int, h: int, x: int, grown: int, room: int) -> None:
		"""Drag the hairline at `x`, between the now-playing pod and the transport.

		Dragging it moves width between the track title and the scrub bar:
		the pod is laid out from prefs.feux_panel_pod1_w, and pod 2 is simply
		what is left over, so everything the title gains the scrub bar loses.

		The preference is unscaled, and the pointer is converted back through
		the same terms render() used to place the divider -- `grown`, the
		width the art took from the panel's height, then the UI scale -- so the
		line tracks the pointer exactly and the chosen width keeps its
		proportions if the scale later changes. It is clamped to POD1_MIN_W /
		POD1_MAX_W and to `room`, the most this segment can spare; clamping the
		stored value (rather than only the drawn one) is what stops a drag
		against a narrow window from banking width that jumps out when the
		window is widened again. Double-click restores the default.
		"""
		gui = self.gui
		inp = self.inp
		prefs = self.tauon.prefs

		# The layout editor drives the real mouse itself and puts its own
		# resize cursors up; widgets are inert while it is open.
		if gui.custom_edit:
			self.pod1_drag = False
			return

		grab = max(2, self._s(self.POD1_GRAB))
		hit = (x - grab, top, grab * 2, h)
		self.fields.add(hit)
		over = self.coll(hit)
		if over or self.pod1_drag:
			gui.cursor_want = 1  # EW-resize
		if over and inp.mouse_click:
			if inp.d_mouse_click:
				prefs.feux_panel_pod1_w = self.POD1_W
				self.pod1_drag = False
			else:
				self.pod1_drag = True
				self.pod1_grab = inp.mouse_position[0] - x
			inp.mouse_click = False
			inp.global_clicked = True
			gui.request_frame()
		if not self.pod1_drag:
			return
		if not inp.mouse_down:
			self.pod1_drag = False
			return
		gui.update_on_drag = True
		gui.request_frame()
		low = float(self.POD1_MIN_W)
		high = max(low, min(float(self.POD1_MAX_W), (room - grown) / gui.scale))
		want = (inp.mouse_position[0] - self.pod1_grab - grown) / gui.scale
		prefs.feux_panel_pod1_w = min(max(want, low), high)

	def _draw_now_playing(self, top: int, h: int, mid: int, pod_w: int, art: int,
			show_art: bool, panel: ColourRGBA, backdrop: ColourRGBA) -> None:
		tauon = self.tauon
		ddt = self.ddt
		inp = self.inp
		pctl = self.pctl
		colours = self.colours
		a = self.assets

		# Equal padding on the left, top and bottom.
		art_x = self._s(self.PAD)
		art_y = mid - art // 2
		track = pctl.playing_object()

		aero = tauon.aero if tauon.aero.active else None
		if show_art and aero is not None:
			if track is not None and pctl.playing_state != PlayingState.STOPPED:
				aero.set_art_style(r=self._s(5), shadow="small")
				tauon.album_art_gen.display(
					track, (art_x, art_y), (art, art), async_hold=True, caller_id="feux_bar")
				aero.end_art_style()
			else:
				aero.art_placeholder((art_x, art_y, art, art), self._s(5))
		elif show_art:
			if track is not None and pctl.playing_state != PlayingState.STOPPED:
				tauon.album_art_gen.display(
					track, (art_x, art_y), (art, art), async_hold=True, caller_id="feux_bar")
			else:
				ddt.rect((art_x, art_y, art, art), self._mix(backdrop, colours.art_box, 0.7))

			# Follow the window: round the art only while the window itself is
			# rounded, by painting the panel back over each corner.
			if tauon.corner_round_radius():
				for name, (cx, cy) in (
					("feux-corner-tl", (art_x, art_y)),
					("feux-corner-tr", (art_x + art - a["feux-corner-tr"].w, art_y)),
					("feux-corner-bl", (art_x, art_y + art - a["feux-corner-bl"].h)),
					("feux-corner-br", (art_x + art - a["feux-corner-br"].w,
						art_y + art - a["feux-corner-br"].h)),
				):
					a[name].render(cx, cy, backdrop)

		# Thresholds shift with the art: a taller panel widens the pod by
		# exactly the art's growth, so the room left for the text is unchanged.
		# Hiding the art keeps the pod as it is -- the space it frees goes to
		# the text, not to the scrub bar -- so only text_x moves.
		grown = art - self._s(self.ART)
		text_x = self._text_x(art, show_art)
		heart_x = pod_w
		if pod_w > self._s(150) + grown and pctl.playing_ready():
			loved = bool(tauon.love(False))
			icon = a["feux-heart-on"] if loved else a["feux-heart"]
			heart_x = pod_w - self._s(14) - icon.w
			rect = (heart_x - self._s(8), mid - self._s(15), icon.w + self._s(16), self._s(30))
			self.fields.add(rect)
			colour = self.LOVED_COLOUR if loved else colours.mode_button_off
			if self.coll(rect):
				colour = self.LOVED_COLOUR if loved else colours.mode_button_over
				if inp.mouse_click:
					tauon.bar_love()
					inp.mouse_click = False
				self._tip(tauon.tool_tip2, heart_x, top - self._s(4), _("Un-Love Track") if loved else _("Love Track"))
			colour = self._tint(colour, heart_x, mid, panel, boost=0.6)
			icon.render(heart_x, mid - icon.h // 2, self._fg(colour, backdrop, 2.6))

		text_w = max(self._s(20), heart_x - self._s(16) - text_x)
		if text_w < self._s(24):
			return

		title = ""
		line2 = ""
		if track is not None:
			title = track.title or track.filename
			line2 = track.artist or track.album or ""

		title_colour = self._fg(
			self._tint(colours.bar_title_text, text_x, mid, panel, boost=0.6), backdrop, 4.5)
		sub_colour = self._fg(self._step(backdrop, 0.42), backdrop, 2.6)
		if aero is not None:
			title_colour = to_colour(aero.TEXT)
			sub_colour = to_colour(aero.MUTED)

		# Both lines hang off the centre line so they stay put as the panel
		# grows (the offsets are the default layout's distance from it).
		if title:
			ddt.text((text_x, mid - self._s(16)), title, title_colour, 213, max_w=text_w)
		if line2:
			text_y = mid + self._s(2)
			if track is not None and track.artist and track.album:
				artist_w = ddt.get_text_w(track.artist, 12)
				gap = max(0, ddt.get_text_w("  ", 12) - self._s(1))
				ddt.text((text_x, text_y), track.artist, sub_colour, 12, max_w=text_w)
				separator_x = artist_w + gap
				if separator_x < text_w:
					ddt.text((text_x + separator_x, text_y), "·", sub_colour, 12,
						max_w=text_w - separator_x)
				album_x = separator_x + ddt.get_text_w("·", 12) + gap
				if album_x < text_w:
					ddt.text((text_x + album_x, text_y), track.album, sub_colour, 12,
						max_w=text_w - album_x)
			else:
				ddt.text((text_x, text_y), line2, sub_colour, 12, max_w=text_w)

		# Click-through to the playing track, like the standard bar's title.
		left = art_x if show_art else 0
		rect = (left, top, heart_x - left, h)
		radio = pctl.playing_state == PlayingState.URL_STREAM
		if self.coll(rect) and (pctl.playing_ready() or radio):
			if inp.mouse_click and not radio:
				pctl.show_current()
			if inp.right_click:
				tauon.activate_now_playing_menu()
				inp.right_click = False

	def _draw_transport(self, top: int, h: int, mid: int, left: int, right: int,
			panel: ColourRGBA, backdrop: ColourRGBA, ink: ColourRGBA) -> None:
		tauon = self.tauon
		gui = self.gui
		ddt = self.ddt
		inp = self.inp
		pctl = self.pctl
		colours = self.colours
		a = self.assets

		mb_off = self._fg(self._tint(colours.media_buttons_off, left, mid, panel, boost=0.6), backdrop, 2.6)
		mb_over = self._fg(self._tint(colours.media_buttons_over, left, mid, panel, boost=0.6), backdrop, 4.5)
		box = self._s(32)
		x = left + self._s(15)
		# Candy Factory draws the transport as gel orbs, the play orb the largest
		aero = tauon.aero if tauon.aero.active else None
		if aero is not None:
			box = self._s(34)
		playing = pctl.playing_state == PlayingState.PLAYING
		# Shuffle lockdown disables everything that would let you choose what
		# plays next or where in it you are, so the panel hides those controls
		# outright: back, stop, forward and the scrub bar here, shuffle and
		# repeat in the right-hand pod. Nothing moves -- every x step below
		# still runs, so the disc, the elapsed time and the right pod sit
		# exactly where they do with the buttons showing.
		lock = tauon.prefs.shuffle_lock

		# The disc glints whenever the transport state changes, whatever caused
		# it -- this button, a keyboard shortcut, MPRIS, the queue running out.
		# The first frame only records the state, so it doesn't glint on start.
		if playing != self.glint_playing:
			if self.glint_playing is not None:
				self.glint.set()
			self.glint_playing = playing
		glint = self.glint.get()
		glinting = glint < self.GLINT_TIME
		if glinting:
			gui.request_frame()

		# BACK
		if not lock:
			rect = (x, mid - self._s(17), box, self._s(34))
			self.fields.add(rect)
			colour = mb_off
			over = self.coll(rect)
			if self.coll(rect):
				colour = mb_over
				if inp.mouse_click:
					pctl.back()
				# Right-click toggles repeat, as it does on the standard bar.
				# The toast matters more here than there: the right-hand pod
				# that shows the mode is dropped when the panel gets narrow.
				if inp.right_click:
					tauon.toggle_repeat()
					tauon.toast(_("Repeat On") if pctl.repeat_mode else _("Repeat Off"))
					inp.right_click = False
				self._tip(tauon.tool_tip2, x, top - self._s(4), _("Back"))
			if aero is not None:
				aero.ghost(x + box / 2, mid, box, a["feux-bb"], hover=over, pressed=over and inp.mouse_down, nudge=1)
			else:
				a["feux-bb"].render(x + (box - a["feux-bb"].w) // 2, mid - a["feux-bb"].h // 2, colour)
		x += box + self._s(9)

		# PLAY / PAUSE, on a filled disc. The disc takes the contrasting ink so
		# it reads as the primary control on light and dark panels alike; the
		# glyph is punched back out of it in the panel's own colour. It stops
		# short of the full ink so it keeps a little of the panel's own colour
		# and tone -- a pure white disc on a dark panel is louder than anything
		# else down there. Hover lifts it, without going all the way either.
		disc = a["feux-disc"].w
		if aero is not None:
			disc = self._s(48)
		disc_x = x
		rect = (disc_x, mid - disc // 2, disc, disc)
		self.fields.add(rect)
		disc_colour = self._mix(backdrop, ink, 0.75)
		if self.coll(rect):
			disc_colour = self._mix(backdrop, ink, 0.88)
			if inp.mouse_click:
				# pause() toggles, so it covers resuming from paused too.
				if playing or pctl.playing_state == PlayingState.PAUSED:
					pctl.pause()
				else:
					pctl.play()
				inp.mouse_click = False
			self._tip(tauon.tool_tip2, disc_x, top - self._s(4), _("Pause") if playing else _("Play"))
		# Hold the outgoing glyph until the light reaches it (see GLINT_SWAP).
		shown = playing
		if glinting and glint < self.GLINT_TIME * self.GLINT_SWAP:
			shown = not playing
		glyph = a["feux-pause"] if shown else a["feux-play"]
		if aero is not None:
			over = self.coll(rect)
			aero.liquid_orb(disc_x + disc / 2, mid, disc, glyph, hover=over, pressed=over and inp.mouse_down)
		else:
			a["feux-disc"].render(disc_x, mid - round(a["feux-disc"].h / 2), disc_colour)
			glyph_colour = self._fg(ColourRGBA(backdrop.r, backdrop.g, backdrop.b, 255), disc_colour, 4.5)
			glyph.render(disc_x + round((disc - glyph.w) / 2), mid - round(glyph.h / 2), glyph_colour)
		if glinting:
			self._draw_glint(disc_x + disc / 2, mid, disc // 2, glint / self.GLINT_TIME)
		x += disc + self._s(8)

		# STOP, a smaller disc beside it
		stop = a["feux-disc-sm"].w
		if aero is not None:
			stop = self._s(28)
		if not lock:
			rect = (x, mid - stop // 2, stop, stop)
			self.fields.add(rect)
			ring = self._step(backdrop, 0.07)
			glyph_c = mb_off
			if self.coll(rect):
				ring = self._step(backdrop, 0.13)
				glyph_c = mb_over
				if inp.mouse_click:
					pctl.stop()
				if inp.right_click:
					tauon.stop_menu.activate(position=(x, mid - self._s(6)))
					inp.right_click = False
				self._tip(tauon.tool_tip2, x, top - self._s(4), _("Stop"))
			# Keep the blended glyph's lightness, with the circle's hue and saturation.
			glyph_c = alpha_blend(glyph_c, ring)
			glyph_lightness = rgb_to_hls(glyph_c.r, glyph_c.g, glyph_c.b)[1]
			ring_lightness = rgb_to_hls(ring.r, ring.g, ring.b)[1]
			glyph_c = rgb_add_hls(ring, l=glyph_lightness - ring_lightness)
			if aero is not None:
				over = self.coll(rect)
				aero.ghost(x + stop / 2, mid, stop, a["feux-stop"], hover=over, pressed=over and inp.mouse_down)
			else:
				a["feux-disc-sm"].render(x, mid - round(a["feux-disc-sm"].h / 2), ring)
				a["feux-stop"].render(
					x + round((stop - a["feux-stop"].w) / 2), mid - round(a["feux-stop"].h / 2), glyph_c)
		x += stop + self._s(8)

		# FORWARD
		if not lock:
			rect = (x, mid - self._s(17), box, self._s(34))
			self.fields.add(rect)
			colour = mb_off
			over = self.coll(rect)
			if self.coll(rect):
				colour = mb_over
				if inp.mouse_click:
					pctl.advance()
				# Right-click toggles shuffle, mirroring back's repeat toggle.
				if inp.right_click:
					tauon.toggle_random()
					tauon.toast(_("Shuffle On") if pctl.random_mode else _("Shuffle Off"))
					inp.right_click = False
				self._tip(tauon.tool_tip2, x, top - self._s(4), _("Forward"))
			if aero is not None:
				aero.ghost(x + box / 2, mid, box, a["feux-ff"], hover=over, pressed=over and inp.mouse_down, nudge=-1)
			else:
				a["feux-ff"].render(x + (box - a["feux-ff"].w) // 2, mid - a["feux-ff"].h // 2, colour)
		x += box + self._s(16)

		# TIMES + SCRUB BAR
		length = pctl.playing_length
		time_colour = self._fg(self._tint(colours.time_playing, x, mid, panel, boost=0.6), backdrop, 4.5)
		if aero is not None:
			time_colour = aero.time_elapsed_colour()

		show_time = right - x > self._s(200)
		# The readout follows the compact panel's time mode: elapsed, remaining,
		# elapsed / length, or album elapsed / album length. The total is
		# dropped only when it would squeeze the scrub bar too short.
		time_text, total_text = self._time_texts()
		time_w = slash_w = total_w = 0
		if show_time:
			time_w = self._time_w(time_text)
			if total_text is not None:
				slash_w = ddt.get_text_w(" / ", 212)
				total_w = self._time_w(total_text)
				if right - x - self._s(26) - time_w - slash_w - total_w < self._s(100):
					total_text = None
					slash_w = total_w = 0
		el_w = time_w + slash_w + total_w
		bar_x = x
		bar_right = right - self._s(14) - (el_w + self._s(12) if show_time else 0)
		bar_w = bar_right - bar_x

		if show_time:
			time_end = right - self._s(14) + 1
			text_y = self._text_y(212, mid)
			if total_text is not None:
				total_x = time_end - total_w
				# The compact panel's grey, not the accent the elapsed time takes
				sub_colour = self._fg(self._tint(colours.time_sub, total_x, mid, panel, boost=0.6), backdrop, 3.0)
				if aero is not None:
					sub_colour = aero.time_total_colour()
				ddt.text((total_x, text_y), total_text, sub_colour, 212)
				ddt.text((total_x - slash_w, text_y), " / ", sub_colour, 212)
				time_end = total_x - slash_w
			ddt.text((time_end, text_y, 1), time_text, time_colour, 212)

			rect = (bar_right + self._s(4), mid - self._s(13), right - bar_right - self._s(8), self._s(26))
			self.fields.add(rect)
			if self.coll(rect) and inp.mouse_click:
				self.tauon.bottom_bar1.next_time_mode()
				inp.mouse_click = False
				gui.request_frame()

		self._on_seek = False
		if lock:
			self.seek_drag = False
			gui.seek_bar_rect = (0, 0, 0, 0)
			return
		if bar_w < self._s(30):
			return

		bar_h = self._s(self.BAR_H)
		if aero is not None:
			bar_h = self._s(14)
		bar_y = mid - bar_h // 2
		needles = self.tauon.prefs.feux_panel_waveform and aero is None
		# Candy Factory's tube has its own glass waveform
		wave = self.tauon.prefs.feux_panel_waveform and aero is not None
		reach = self._s(9)
		if wave:
			reach = max(reach, round(self._needle_reach(h) - bar_h / 2) + self._s(3))
		if needles:
			# Whole needles only, so the flat state fills the bar exactly.
			bar_w -= bar_w % max(2, self._s(self.NEEDLE_STEP))
			reach = max(reach, round(self._needle_reach(h) - bar_h / 2) + self._s(3))
		seek_bg = self._tint(colours.seek_bar_background, bar_x + bar_w / 2, mid, panel, boost=0.6)
		seek_fill = colours.seek_bar_fill
		# Same guard the standard bar uses: if a bright backdrop pushed the
		# track lighter than the fill, pull the fill back above it.
		if rgb_to_hls(seek_bg.r, seek_bg.g, seek_bg.b)[1] > rgb_to_hls(
				colours.seek_bar_background.r, colours.seek_bar_background.g,
				colours.seek_bar_background.b)[1] + 0.01:
			seek_fill = hls_pull_contrast(seek_fill, seek_bg, floor=0.12)
		seek_fill = self._fg(seek_fill, alpha_blend(seek_bg, backdrop), 1.6)

		hit = (bar_x, bar_y - reach, bar_w, bar_h + reach * 2)
		self.fields.add(hit)
		if self.coll(hit):
			self._on_seek = True
			inp.global_clicked = True
			if inp.mouse_click:
				self.seek_drag = True
			if inp.mouse_wheel != 0:
				pctl.seek_time(pctl.playing_time + (inp.mouse_wheel * 3))
			if inp.right_click:
				pctl.pause()
				inp.right_click = False

		progress = 0.0
		if length > 0:
			# Whole seconds unless smooth progress is on (Candy Factory's tube always is)
			elapsed = pctl.playing_time if tauon.smooth_progress_active() else int(pctl.playing_time)
			gui.progress_bar_w = bar_w
			progress = min(1.0, max(0.0, elapsed / length))
		if self.seek_drag:
			gui.update_on_drag = True
			gui.request_frame()
			progress = min(1.0, max(0.0, (inp.mouse_position[0] - bar_x) / max(1, bar_w)))
			if not inp.mouse_down:
				self.seek_drag = False
				if pctl.playing_ready():
					pctl.seek_decimal(progress)

		if aero is not None:
			# A glass tube of gel, with a bead riding the end of the fill
			if wave:
				aero.wave_tube((bar_x, bar_y, bar_w, bar_h), progress, self.needles,
					self._needle_reach(h), playing=playing, hover=self._on_seek)
			else:
				aero.tube((bar_x, bar_y, bar_w, bar_h), progress,
					playing=playing, bubbles=True, hover=self._on_seek, smooth=True)
		elif needles:
			self._draw_needles(bar_x, bar_y, bar_w, bar_h, h, progress, seek_bg, seek_fill, backdrop)
		else:
			ddt.rect((bar_x, bar_y, bar_w, bar_h), seek_bg)
			if progress > 0:
				if tauon.smooth_progress_active():
					ddt.progress_fill(bar_x, bar_y, bar_w, bar_h, progress, seek_fill)
				else:
					ddt.rect((bar_x, bar_y, round(bar_w * progress), bar_h), seek_fill)
		if (self.tauon.radiobox.load_connecting or gui.buffering_visible()) and aero is None:
			self._draw_buffering(bar_x, bar_y, bar_w, bar_h, round(bar_w * progress), seek_bg, backdrop)
		self.tauon.draw_ab_repeat_markers(bar_x, bar_y, bar_w, bar_h)
		gui.seek_bar_rect = (bar_x, bar_y, round(bar_w * progress), bar_h)

	def _draw_buffering(self, x: int, y: int, w: int, h: int, filled: int, bg: ColourRGBA, backdrop: ColourRGBA) -> None:
		"""Diagonal stripes drifting along the unplayed part of the bar, as on the classic panel."""
		period = h * 2
		# In steps like the classic panel's, one period a second
		phase = math.floor(self.tauon.core_timer.get() % 1 * 13) / 13
		hue, l, s = rgb_to_hls(bg.r, bg.g, bg.b)
		lift = 1 if rgb_to_hls(backdrop.r, backdrop.g, backdrop.b)[1] < 0.5 else -1
		colour = hls_to_rgb(hue, min(1, max(0, l + lift * self.BUFFER_LIFT)), s)
		colour.a = bg.a
		row = max(1, round(self.gui.scale))
		for rect in buffering_stripes(x + filled, y, w - filled, h, period, phase, row):
			self.ddt.rect(rect, colour)
		self.gui.delay_frame(1 / 13)
		percent = self.pctl.buffering_percent
		if self.gui.buffering_visible() and percent:
			line = max(1, self._s(2))
			self.ddt.rect((x, y + h - line, round(w * min(percent, 100) / 100), line), alpha_mod(self.colours.seek_bar_fill, 90))

	def _needle_reach(self, panel_h: int) -> float:
		"""Half height of the loudest needle; grows a little with the panel."""
		return max(self._s(10), min(self._s(24), panel_h * 0.22))

	def _draw_needles(self, x: int, y: int, w: int, bar_h: int, panel_h: int,
			progress: float, bg: ColourRGBA, fill: ColourRGBA, backdrop: ColourRGBA) -> None:
		"""The scrub bar as waveform needles. Each needle unzips from the flat
		bar as its part of the playing track's waveform is scanned, and
		settles back into it when there is no waveform to show."""
		tauon = self.tauon
		pctl = self.pctl
		step = max(2, self._s(self.NEEDLE_STEP))
		gap = max(1, self._s(self.NEEDLE_GAP))
		n = int(w // step)
		flat = bar_h / 2
		low = self.NEEDLE_MIN * self.gui.scale
		high = self._needle_reach(panel_h)
		self.needles.layout(n, flat, (n, step, gap, flat, low, high))

		waveform = None
		if pctl.playing_state in (PlayingState.PLAYING, PlayingState.PAUSED):
			track = pctl.playing_object()
			if track is not None:
				waveform = tauon.waveforms.get(track)
		levels = normalise(waveform.spans(n)) if waveform is not None else [None] * n
		targets = [
			(flat, 0.0) if level is None else (low + (high - low) * level, 1.0)
			for level in levels
		]
		now = time.monotonic()
		if self.needles.update(targets, now):
			self.gui.request_frame()

		smooth = tauon.smooth_progress_active()
		# progress in needle units (e.g. 3.4 = needles 0..2 full, needle 3 at 40%)
		# only counts the actually needle width in [0..1], not the gaps
		played_n = progress * n
		cy = y + flat
		# Lift the colours away from the backdrop (brighter on dark panels,
		# darker on light ones) as each needle's gap opens, so the flat state
		# keeps the classic bar's colours exactly.
		lift = 1 if rgb_to_hls(backdrop.r, backdrop.g, backdrop.b)[1] < 0.5 else -1

		def pair(colour: ColourRGBA, amount: float, sat: float = 0.0, grey: float = 0.0,
				keep_chroma: bool = False) -> tuple[tuple, tuple]:
			l, s = rgb_to_hls(colour.r, colour.g, colour.b)[1:]
			amount += grey * max(0.0, 1 - s / self.NEEDLE_GREY_SAT)
			new_l = min(1.0, max(0.0, l + amount * lift))
			# Saturation scales rather than adds, so a grey fill stays grey.
			new_s = s * (1 + sat)
			if keep_chroma:
				# Lightening toward white or black thins the colour. Stop the
				# lift where the source's chroma still fits, then raise the
				# saturation enough to keep it.
				chroma = (1 - abs(2 * l - 1)) * s
				new_l = min(new_l, max(l, 1 - chroma / 2)) if lift > 0 else max(new_l, min(l, chroma / 2))
				room = 1 - abs(2 * new_l - 1)
				if room > 0:
					new_s = max(new_s, chroma / room)
			lit = rgb_add_hls(colour, l=new_l - l, s=new_s - s)
			return (
				(colour.r / 255, colour.g / 255, colour.b / 255, colour.a / 255),
				(lit.r / 255, lit.g / 255, lit.b / 255, lit.a / 255))

		fill_pair = pair(fill, self.NEEDLE_LIFT_FILL, self.NEEDLE_SAT_FILL, self.NEEDLE_LIFT_GREY,
			keep_chroma=True)
		bg_pair = pair(bg, self.NEEDLE_LIFT_BG)

		def mix(colours: tuple[tuple, tuple], g: float) -> tuple:
			if g <= 0:
				return colours[0]
			if g >= 1:
				return colours[1]
			return tuple(a + (b - a) * g for a, b in zip(*colours))

		vertices: list = []
		indices: list = []
		for i in range(n):
			half, g = self.needles.value(i, now)
			left = x + i * step
			right = left + step - gap * g
			top, bottom = cy - half, cy + half
			frac = min(1.0, max(0.0, played_n - i))
			if frac >= 1.0:
				# needle fully played
				coverage_quads(left, top, right, bottom, mix(fill_pair, g), vertices, indices)
			elif frac <= 0.0:
				# needle unplayed
				coverage_quads(left, top, right, bottom, mix(bg_pair, g), vertices, indices)
			elif not smooth:
				# stepped progress: snap to whole pixels
				played = round(left + (right - left) * frac)
				coverage_quads(left, top, min(played, right), bottom, mix(fill_pair, g), vertices, indices)
				coverage_quads(max(played, left), top, right, bottom, mix(bg_pair, g), vertices, indices)
			else:
				# smooth progress: blend fill and bg in the shared edge pixel
				# otherwise the backdrop bleeds through the partial-alpha quads
				played = left + (right - left) * frac
				px = math.floor(played)
				edge_l = max(px, left)
				edge_r = min(px + 1, right)
				k = (played - edge_l) / (edge_r - edge_l) if edge_r > edge_l else 0.0
				fill_c, bg_c = mix(fill_pair, g), mix(bg_pair, g)
				edge_c = tuple(b + (f - b) * k for f, b in zip(fill_c, bg_c))
				coverage_quads(left, top, edge_l, bottom, fill_c, vertices, indices)
				coverage_quads(edge_l, top, edge_r, bottom, edge_c, vertices, indices)
				coverage_quads(edge_r, top, right, bottom, bg_c, vertices, indices)
		if vertices:
			sdl3.set_render_draw_blend_mode(tauon.renderer, sdl3.SDL_BLENDMODE_BLEND)
			sdl3.render_geometry(tauon.renderer, None, vertices, indices)

	def _draw_glint(self, cx: float, cy: float, r: int, k: float) -> None:
		"""A band of light crossing the disc from top left to bottom right,
		`k` of the way through its sweep.

		Drawn as rows of rects, one per pixel row of the disc: at each row the
		circle's half width is known, so the band takes the disc's round edge
		without anything to clip against. Each row is then cut into slices
		along the sweep so the band falls off from its middle instead of
		reading as a flat bar.

		The light is white in both themes -- it reads as something falling on
		the disc, so it always lifts. Following the disc's own ink instead
		would turn it into a shadow crossing a dark disc on a light theme,
		which reads as the surface being occluded rather than catching light.
		Alpha blending does the rest: the same peak lifts a dark disc further
		than a light one, the way a real highlight does.
		"""
		ddt = self.ddt
		# Asset sizes come off SDL as floats, so the radius arrives as one too;
		# the row loop and isqrt() below both need a real int.
		r = int(r)
		if r < 3:
			return
		light = ColourRGBA(255, 255, 255, 0)
		sq2 = math.sqrt(2)
		half_w = max(2.0, self.GLINT_W * self.gui.scale / 2)
		# Distance along the sweep, in the same units as the radius: a point
		# (dx, dy) sits at (dx + dy) / sqrt(2), which runs -r..r inside the
		# disc. Starting a band-width beyond that puts it fully clear at each
		# end, so there is nothing to fade in or out.
		reach = r + half_w
		t = -reach + 2 * reach * k
		slices = 8
		step = 2 * half_w * sq2 / slices   # slice width along x
		cxr = round(cx)
		cyr = round(cy)
		for dy in range(-r + 1, r):
			half = math.isqrt(max(0, r * r - dy * dy - 1))
			if half < 1:
				continue
			# x of the band's leading edge on this row: dx = u * sqrt(2) - dy.
			base = (t - half_w) * sq2 - dy
			if base - half > 0 or base + step * slices + half < 0:
				continue
			for j in range(slices):
				# Round both ends so neighbouring slices share a pixel edge
				# rather than overlapping and double-blending into a seam.
				ix0 = cxr + round(max(-half, base + step * j))
				ix1 = cxr + round(min(half, base + step * (j + 1)))
				if ix1 <= ix0:
					continue
				d = (j + 0.5) / slices * 2 - 1     # -1 .. 1 across the band
				alpha = round(self.GLINT_PEAK * (1 - d * d))
				if alpha < 2:
					continue
				ddt.rect((ix0, cyr + dy, ix1 - ix0, 1),
					ColourRGBA(light.r, light.g, light.b, alpha))

	def _draw_modes(self, top: int, h: int, mid: int, w: int,
			panel: ColourRGBA, backdrop: ColourRGBA) -> None:
		tauon = self.tauon
		gui = self.gui
		ddt = self.ddt
		inp = self.inp
		pctl = self.pctl
		colours = self.colours
		a = self.assets

		md_off = self._fg(self._tint(colours.mode_button_off, w - self._s(80), mid, panel, boost=0.6), backdrop, 2.6)
		md_over = self._fg(self._tint(colours.mode_button_over, w - self._s(80), mid, panel, boost=0.6), backdrop, 4.5)
		md_active = self._fg(self._tint(colours.mode_button_active, w - self._s(80), mid, panel, boost=0.6), backdrop, 4.5)

		x = w - self._s(18)
		gap = self._s(9)      # between the shuffle and repeat icons
		inner = gap // 2      # each of their hitboxes claims half of it
		aero = tauon.aero if tauon.aero.active else None

		# MENU. Left opens the playback menu, right the panel's own context
		# menu -- the same pair the standard bar's hamburger carries.
		icon = a["feux-menu"]
		x -= icon.w
		rect = (x - self._s(9), mid - self._s(15), icon.w + self._s(18), self._s(30))
		self.fields.add(rect)
		# Only the playback menu lights the button up. The mode menu can be
		# opened by right-clicking anywhere on the panel, so highlighting for
		# it would light the hamburger for a click nowhere near it.
		colour = md_active if tauon.extra_menu.active else md_off
		if self.coll(rect):
			colour = md_over
			if inp.mouse_click or inp.right_click:
				target = tauon.mode_menu if inp.right_click else tauon.extra_menu
				# The button toggles: a second press closes the menu rather
				# than reopening it. Inline, the menu is still active here and
				# we close it ourselves; in popup-window mode the event loop
				# already dismissed it and let this same click fall through to
				# us, which is what click_dismissed marks.
				if target.active:
					self._close(target)
				elif not target.click_dismissed:
					# Opens upward off the panel's top edge, right-aligned with
					# the icon, so it clears the panel instead of running off
					# the bottom of the window.
					target.activate(
						position=(max(0, x + icon.w - round(target.w)), top),
						bottom_anchor=True)
				inp.right_click = False
		icon.render(x, mid - icon.h // 2, colour)
		x -= self._s(16)

		# VOLUME (bar only, no speaker)
		if tauon.prefs.volume_locked:
			gui.volume_bar_rect = (0, 0, 0, 0)
			# Keep repeat's hitbox clear of the menu's
			x -= self._s(7)
		else:
			vol_w = self._s(self.VOL_W)
			bar_h = self._s(self.BAR_H)
			if aero is not None:
				bar_h = self._s(14)
			x -= vol_w
			vol_x = x
			vol_y = mid - bar_h // 2
			vol_bg = self._tint(colours.volume_bar_background, vol_x + vol_w / 2, mid, panel, boost=0.6)
			vol_fill = self._fg(colours.volume_bar_fill, alpha_blend(vol_bg, backdrop), 1.6)

			hit = (vol_x, vol_y - self._s(9), vol_w, bar_h + self._s(18))
			self.fields.add(hit)
			if self.coll(hit):
				inp.global_clicked = True
				if inp.mouse_click:
					self.vol_drag = True
				if inp.right_click:
					pctl.toggle_mute()
					inp.right_click = False
			if self.vol_drag:
				gui.update_on_drag = True
				gui.request_frame()
				value = min(1.0, max(0.0, (inp.mouse_position[0] - vol_x) / max(1, vol_w)))
				pctl.player_volume = int(value * 100)
				if not inp.mouse_down:
					self.vol_drag = False
					pctl.set_volume(True)
				else:
					pctl.set_volume(False)

			filled = round(vol_w * min(100, max(0, pctl.player_volume)) / 100)
			if aero is not None:
				aero.tube((vol_x, vol_y, vol_w, bar_h), min(100, max(0, pctl.player_volume)) / 100,
					shimmer=False, bubbles=False)
				# Speaker, in the bar's text colour
				x -= self._s(24)
				aero.speaker(x + self._s(2), mid, self._s(17), to_colour(aero.TEXT))
			else:
				ddt.rect((vol_x, vol_y, vol_w, bar_h), vol_bg)
				if filled > 0:
					ddt.rect((vol_x, vol_y, filled, bar_h), vol_fill)
			gui.volume_bar_rect = (vol_x, vol_y, filled, bar_h)
			x -= self._s(16)

		# Shuffle lockdown takes both mode buttons away (see _draw_transport).
		# The pod keeps the width it measured them at, so the volume bar and
		# the menu stay where they are.
		if tauon.prefs.shuffle_lock:
			return

		# REPEAT
		if pctl.album_repeat_mode:
			icon = a["feux-repeat-a"]
		elif pctl.repeat_mode:
			icon = a["feux-repeat"]
		else:
			icon = a["feux-repeat-off"]
		pill_w = self._pill_w(icon) if aero is not None else icon.w
		x -= pill_w
		# Shuffle and repeat sit closer together than the pads either side of
		# them, so their inner pads split the gap between the two instead of
		# each taking it whole -- overlapping boxes would light up both
		# buttons on hover and toggle both modes on a click in the seam.
		rect = (x - inner, mid - self._s(15), pill_w + inner + self._s(8), self._s(30))
		if aero is not None:
			rect = (x - inner, mid - self._s(15), pill_w + inner * 2, self._s(30))
		self.fields.add(rect)
		colour = md_active if pctl.repeat_mode else md_off
		if self.coll(rect):
			if not pctl.repeat_mode:
				colour = md_over
			if inp.mouse_click:
				tauon.toggle_repeat()
			if inp.right_click:
				tauon.repeat_menu.activate(position=(x + icon.w, mid + self._s(14)))
				inp.right_click = False
			self._tip(tauon.tool_tip, x, top - self._s(4),
				_("Repeat album") if pctl.album_repeat_mode else _("Repeat track"))
		if aero is not None:
			self._aero_pill(aero, x, mid, pill_w, icon, bool(pctl.repeat_mode), self.coll(rect))
		else:
			icon.render(x, mid - icon.h // 2, colour)
		# Tighter than the other gaps on purpose: the repeat-off glyph carries
		# about 6 px of its own left padding, so an even gap here reads as a
		# wide one and throws the shuffle icon off centre.
		x -= gap

		# SHUFFLE
		if pctl.album_shuffle_mode:
			icon = a["feux-shuffle-a"]
		elif pctl.random_mode:
			icon = a["feux-shuffle"]
		else:
			icon = a["feux-shuffle-off"]
		pill_w = self._pill_w(icon) if aero is not None else icon.w
		x -= pill_w
		rect = (x - self._s(8), mid - self._s(15), pill_w + self._s(8) + (gap - inner), self._s(30))
		self.fields.add(rect)
		colour = md_active if pctl.random_mode else md_off
		if self.coll(rect):
			if not pctl.random_mode:
				colour = md_over
			if inp.mouse_click:
				tauon.toggle_random()
			if inp.right_click:
				tauon.shuffle_menu.activate(position=(x + icon.w, mid + self._s(14)))
				inp.right_click = False
			self._tip(tauon.tool_tip, x, top - self._s(4), _("Shuffle"))
		if aero is not None:
			self._aero_pill(aero, x, mid, pill_w, icon, bool(pctl.random_mode), self.coll(rect))
		else:
			icon.render(x, mid - icon.h // 2, colour)

	def _pill_w(self, icon) -> int:
		"""Width of a Candy Factory mode pill: padding, LED, gap, icon, padding."""
		return self._s(10 + 7 + 7) + round(icon.w) + self._s(10)

	def _aero_pill(self, aero, x: int, mid: int, w: int, icon, on: bool, hover: bool) -> None:
		h = self._s(26)
		icon_x = aero.pill((x, mid - h // 2, w, h), on, hover)
		colour = to_colour(aero.TEXT if on else aero.MUTED)
		# Centre the glyph in the room after the LED. The repeat-off glyph
		# carries about 6px of empty space on its left, so measure it without
		pad = self._s(6) if icon is self.assets.get("feux-repeat-off") else 0
		room = x + w - self._s(10) - icon_x
		gx = icon_x + (room - (icon.w - pad)) / 2 - pad
		icon.render(round(gx), mid - icon.h // 2, colour)


class PlaybackPanelFeuxWidget(Widget):
	"""The Feux playback panel (see FeuxBar) as a layout widget.

	Rendered offscreen like the standard Playback Panel: the engine narrows
	window_size to the segment, so the bar lands at the scratch origin and
	its fields/menus are reframed to real screen coordinates.

	Height-locked like the other bars, but PANEL_H is only where it starts:
	dragging its boundary edits the leaf's fixed_h and FeuxBar lays out to
	whatever height it is given.
	"""

	kind = "playback_panel_feux"
	name = N_("Playback panel: Feux")
	lock_v = True
	fixed_h = FeuxBar.PANEL_H  # starting height; the segment stays resizable
	min_w = 260
	min_h = 40
	single_instance = True
	edit_label = False
	offscreen = True

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.bottom_panel_colour

	def __init__(self) -> None:
		self.bar: FeuxBar | None = None

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		if self.bar is None:
			self.bar = FeuxBar(tauon)
		tauon.ddt.text_background_colour = tauon.colours.bottom_panel_colour
		self.bar.render(h)


class RectPanelWidget(Widget):
	"""Adapter for an existing panel that already draws into a given (x, y, w, h)
	rect (the left-side panels). It is rendered offscreen at a (0, 0) origin and
	the engine reframes input/menus/fields, so it is fully interactive at any
	position and size. Subclasses set the tauon attribute and method names.
	"""

	offscreen = True
	min_w = 80
	min_h = 60
	single_instance = True  # these panels hold scroll/selection state
	panel_attr = ""
	panel_method = "draw"

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		panel = getattr(tauon, self.panel_attr)
		getattr(panel, self.panel_method)(round(x), round(y), round(w), round(h))


class PlaylistListWidget(RectPanelWidget):
	kind = "playlist_list"
	name = N_("Playlist List")
	panel_attr = "playlist_box"
	panel_method = "draw"

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.playlist_box_background


class QueueWidget(RectPanelWidget):
	kind = "queue"
	name = N_("Queue")
	panel_attr = "queue_box"
	panel_method = "draw"

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.queue_background


class ArtistListWidget(RectPanelWidget):
	kind = "artist_list"
	name = N_("Artist List")
	panel_attr = "artist_list_box"
	panel_method = "render"

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.side_panel_background


class FolderNavWidget(RectPanelWidget):
	kind = "folder_nav"
	name = N_("Folder Navigator")
	panel_attr = "tree_view_box"
	panel_method = "render"

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.side_panel_background


class ArtistInfoWidget(RectPanelWidget):
	# The artist bio panel (ArtistInfoBox: picture + last.fm bio + link pins).
	# panel_mode=False disables the standard panel's self-management (the
	# bio-pref auto-shrink and the too-narrow auto-close) — the engine's min_w
	# gate handles small segments instead.
	kind = "artist_info"
	name = N_("Artist Info")
	min_w = 300
	min_h = 60

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		tauon.artist_info_box.draw(round(x), round(y), round(w), round(h), panel_mode=False)


class MetaWidget(Widget):
	"""Adapter for the MetaBox renderers, which take (x, y, w, h, track). The
	track is the current "show object" (playing or selected per prefs). Rendered
	offscreen so the engine reframes input/menus (right-click showcase menu on
	the lyrics box; the titles widgets never open the lyrics menus)."""

	offscreen = True
	min_w = 80
	min_h = 40
	meta_method = "draw"

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.side_panel_background

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		track = tauon.pctl.show_object()
		getattr(tauon.meta_box, self.meta_method)(round(x), round(y), round(w), round(h), track)


class MetaCenterWidget(MetaWidget):
	# The default side-panel metadata (prefs.side_panel_layout == 0).
	kind = "meta_center"
	name = N_("Track: Titles")
	meta_method = "draw"

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		track = tauon.pctl.show_object()
		tauon.meta_box.draw(round(x), round(y), round(w), round(h), track, lyrics_ui=False)


class MetaCenteredWidget(MetaWidget):
	# Centered track text (based on the side_panel_layout == 1 layout, no art).
	kind = "meta_centered"
	name = N_("Track: Titles (Centred)")
	meta_method = "centered"


class LyricsWidget(MetaWidget):
	"""Static lyrics via MetaBox.lyrics, or synced (LRC) lyrics via
	TimedLyricsRen when available — the preset side panel does this branch in
	the main render loop, so the widget replicates it. The synced renderer's
	side_panel mode lays out against gui.rsp_x/rspw/panelY/panelBY, so those
	are pointed at the segment for the call (window_size is already reframed).
	"""

	kind = "lyrics"
	name = N_("Lyrics Box")
	meta_method = "lyrics"
	single_instance = True  # shared lyrics scroll state

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.lyrics_panel_background

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		track = tauon.pctl.show_object()
		gui = tauon.gui
		tauon.test_auto_lyrics(track)
		# Synced when preferred, or when there are no static lyrics to fall
		# back on (matching toggle_lyrics, which flips prefer_synced_lyrics on
		# in that case).
		synced = tauon.lyric_variants.shows_synced(track)
		if not synced:
			tauon.meta_box.lyrics(round(x), round(y), round(w), round(h), track)
			return

		# TimedLyricsRen's own right-click test is skipped at a zero origin
		# (it requires truthy x and y), so open the showcase menu here.
		if tauon.inp.right_click and tauon.coll((x + 10, y, w - 10, h)):
			gui.force_showcase_index = -1
			tauon.showcase_menu.activate(track)

		saved = (gui.rsp_x, gui.rspw, gui.panelY, gui.panelBY)
		gui.rsp_x, gui.rspw = round(x), round(w)
		gui.panelY = round(y)
		gui.panelBY = max(0, tauon.window_size[1] - round(y + h))
		try:
			tauon.timed_lyrics_ren.render(
				track.index, round(x + 9 * gui.scale), round(y),
				side_panel=True, w=round(w), h=round(h))
		finally:
			gui.rsp_x, gui.rspw, gui.panelY, gui.panelBY = saved


class TracklistWidget(Widget):
	"""The main Tracklist (playlist view).

	It owns gui.tracklist_texture as its render cache and blits to the main
	texture itself, so it is not routed through the engine's offscreen scratch
	(offscreen=False) and renders at real screen coordinates — its input
	(selection, scroll, right-click menu) works with the real mouse. The renderer
	now accepts a rect: full_render(rect) repaints into the segment when the
	content (gui.pl_update) or the segment changed; otherwise cache_render()
	re-blits the cached texture.
	"""

	kind = "tracklist"
	name = N_("Tracklist")
	min_w = 120
	min_h = 80
	single_instance = True
	offscreen = False

	def __init__(self) -> None:
		self._last_rect: tuple | None = None
		# Show only the current album's group (toggled from the Layout panel)
		self.album_only: bool = False

	def get_config(self) -> dict | None:
		return {"album_only": True} if self.album_only else None

	def set_config(self, d: dict) -> None:
		self.album_only = bool(d.get("album_only", False))

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.playlist_panel_background

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		pr = tauon.playlist_render
		gui = tauon.gui
		inp = tauon.inp
		rect = (round(x), round(y), round(w), round(h))
		# The empty playlist's Add files… button shows only while this is drawn
		pr.drawn_in_layout = True
		# Refit the columns when the segment width changes. The layout pass sizes
		# them from the rect cached last frame, so it lags any change behind.
		if self._last_rect is None or rect[2] != self._last_rect[2]:
			tauon.update_set(rect[2])
		# Input is handled inside the playlist render, so a full_render must run
		# whenever the pointer is over the tracklist or there's a mouse event —
		# otherwise the cheap cache_render path would swallow clicks/scroll/hover.
		mx, my = inp.mouse_position[0], inp.mouse_position[1]
		over = rect[0] <= mx < rect[0] + rect[2] and rect[1] <= my < rect[1] + rect[3]
		interacting = over or inp.mouse_click or inp.right_click or inp.mouse_down or inp.mouse_wheel != 0
		view = not gui.custom_edit
		if view:
			# The standard scroll bar's interaction lock, pointed at this
			# segment's bar hitbox (same geometry as the shared render function).
			# It updates gui.scrollbar_active, which the body render reads, so the
			# bar and the album-rating stars yield to each other exactly like the
			# preset tracklist.
			scale = gui.scale
			hb_top = rect[1]
			hb_h = rect[3]
			if gui.set_bar and gui.set_mode:
				# Drop below the columns header, matching the bar itself.
				hb_top += gui.set_height
				hb_h -= gui.set_height
			if tauon.prefs.tracklist_scrollbar_left:
				hb_x = rect[0]
			else:
				hb_x = rect[0] + rect[2] - 2 * scale - 28 * scale
			hitbox = (hb_x, hb_top, 28 * scale, hb_h)
			tauon.tracklist_scrollbar_lock(hitbox)
		if view and gui.set_mode:
			# Columns header bar input, pointed at this segment. Must run before
			# the body render so a grip resize/reorder reflects the same frame
			# (mirrors the preset order: input, then body, then bar draw). The
			# widget draws at real coords, so the real mouse/fields line up.
			saved = (gui.playlist_left, gui.plw, gui.panelY)
			gui.playlist_left, gui.plw, gui.panelY = rect[0], rect[2], rect[1]
			tauon.column_bar_input()
			gui.playlist_left, gui.plw, gui.panelY = saved
		if gui.pl_update or rect != self._last_rect or interacting or pr.album_only_owner is not self:
			# Flip the request flag off at the start of the render, same as the
			# standard path: a request_tracklist_redraw() made during it means
			# "render the tracklist again next frame".
			gui.pl_update = False
			# Mirror the standard path: heart_fields is repopulated by full_render,
			# so it must be cleared first or it grows unbounded every frame (the
			# normal loop clears it before its full_render; that path is skipped in
			# custom mode).
			gui.heart_fields.clear()
			pr.full_render(rect=rect, owner=self)
			self._last_rect = rect
		else:
			pr.cache_render()
		if view:
			# The standard scroll bar itself (auto-hide until hovered, thumb
			# drag, continuous click-slide, right-click jump, album-rating
			# suppression), pointed at the segment. Drawn after the body so it
			# sits on top, same as the preset frame order.
			tauon.tracklist_scrollbar_render(
				rect[0], rect[2], rect[1], rect[1] + rect[3],
				rect[1] + rect[3] - 1 * gui.scale)
		if view and gui.set_mode:
			# Columns header bar drawing (and the hover strip to re-show a hidden
			# bar), on top of the body — pointed at this segment.
			saved = (gui.playlist_left, gui.plw, gui.panelY)
			gui.playlist_left, gui.plw, gui.panelY = rect[0], rect[2], rect[1]
			tauon.column_bar_draw()
			gui.playlist_left, gui.plw, gui.panelY = saved


class DetailsWidget(Widget):
	"""A table of the current track's metadata (playing-or-selected track, like
	the side panel): one row per populated field with alternating row
	backgrounds, ordered most-common-first (Title at the top). Fields without a
	value are skipped entirely. Duplicates are allowed and it draws at real
	coordinates (offscreen=False); rows stop at the segment bottom and text is
	clipped to the columns. Right-clicking a row opens tauon.details_menu to copy
	that field; a URL in the comment is drawn as a clickable link.
	"""

	kind = "details"
	name = N_("Track: Details")
	min_w = 100
	min_h = 40
	offscreen = False

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.side_panel_background

	# (label, value getter) — most common fields first; the no-track state
	# lists every label from this table. The untranslated label is the field's
	# key. Values may be multi-line; only the first line is drawn.
	FIELDS: list[tuple[str, Callable]] = [
		(N_("Title"), lambda t: t.title),
		(N_("Artist"), lambda t: t.artist),
		(N_("Album"), lambda t: t.album),
		(N_("Album Artist"), lambda t: t.album_artist),
		(N_("Composer"), lambda t: t.composer),
		(N_("Date"), lambda t: t.date),
		(N_("Genre"), lambda t: t.genre),
		(N_("Track"), lambda t: f"{t.track_number}/{t.track_total}" if t.track_number and t.track_total
			else t.track_number),
		(N_("Disc"), lambda t: f"{t.disc_number}/{t.disc_total}" if t.disc_number and t.disc_total
			else t.disc_number),
		(N_("Duration"), lambda t: get_display_time(t.length) if t.length else ""),
		(N_("Codec"), lambda t: t.file_ext),
		(N_("Bitrate"), lambda t: f"{t.bitrate} kbps" if t.bitrate else ""),
		(N_("Sample rate"), lambda t: get_samplerate_string(t.samplerate) if t.samplerate else ""),
		(N_("Bit depth"), lambda t: f"{t.bit_depth} bit" if t.bit_depth else ""),
		(N_("Comment"), lambda t: t.comment),
	]

	def __init__(self) -> None:
		self.scroll = 0  # whole rows scrolled off the top
		# The (track, key) reference this instance last opened details_menu
		# with; matched by identity so only that instance highlights its row.
		self._menu_ref: tuple | None = None

	@classmethod
	def field_value(cls, track, key: str) -> str:
		"""The full (possibly multi-line) value of the field `key` for `track`."""
		for label, getter in cls.FIELDS:
			if label == key:
				return str(getter(track) or "").strip()
		return ""

	@classmethod
	def _rows(cls, track) -> list[tuple[str, str, str]]:
		"""(key, translated label, first line of value) for each populated field."""
		rows = [(key, _(key), cls.field_value(track, key)) for key, _getter in cls.FIELDS]
		return [(key, label, value.splitlines()[0].strip()) for key, label, value in rows if value]

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		gui = tauon.gui
		ddt = tauon.ddt
		inp = tauon.inp
		colours = tauon.colours
		base = colours.side_panel_background
		ddt.rect((x, y, w, h), base)
		track = tauon.pctl.show_object()

		# No track: keep the table furniture — every possible field name with its
		# row background, both fading out further down the list.
		empty = track is None
		if empty:
			rows = [(key, _(key), "") for key, _getter in self.FIELDS]
		else:
			rows = self._rows(track)

		row_h = round(22 * gui.scale)
		pad = round(10 * gui.scale)
		label_w = min(round(110 * gui.scale), round(w * 0.35))

		# Wheel scrolling (whole rows, so drawing stays row-aligned and in
		# bounds). Per-instance scroll position.
		visible = max(1, int(h // row_h))
		max_scroll = max(0, len(rows) - visible)
		mx, my = inp.mouse_position[0], inp.mouse_position[1]
		if inp.mouse_wheel and x <= mx < x + w and y <= my < y + h:
			# mouse_wheel is a float (precise trackpad scrolling sends
			# fractional deltas); accumulate as float so small steps add up,
			# but draw from a whole row below.
			self.scroll -= inp.mouse_wheel
			gui.request_frame()
		self.scroll = max(0, min(self.scroll, max_scroll))

		# Alternate row tint: slightly lighter on dark themes, darker on light.
		tint_up = not colours.lm
		ry = round(y + 2 * gui.scale)  # first row's top
		menu = tauon.details_menu
		menu_key = self._menu_ref[1] if menu.active and menu.reference is self._menu_ref else None
		for i in range(int(self.scroll), len(rows)):
			if ry + row_h > y + h:
				break
			key, label, value = rows[i]
			if value and inp.right_click and tauon.coll((x, ry, w, row_h)) and tauon.is_level_zero():
				self._menu_ref = (track, key)
				menu.activate(self._menu_ref)
				menu_key = key
				inp.right_click = False
			# Fade per absolute row index so the empty list dissolves downward.
			fade = max(0.0, 1.0 - i / len(rows)) if empty else 1.0
			if i % 2:  # parity by field, so stripes stay put when scrolled
				a = round(9 * fade) if empty else 9
				tint = ColourRGBA(255, 255, 255, a) if tint_up else ColourRGBA(0, 0, 0, a)
				ddt.rect((x, ry, w, row_h), tint)
			if value and key == menu_key:
				ddt.rect((x, ry, w, row_h), ColourRGBA(255, 255, 255, 22) if tint_up else ColourRGBA(0, 0, 0, 22))
			ddt.text_background_colour = base
			# ddt.text's y is baseline-anchored internally but offset back by
			# 13*scale in t_draw for legacy compat, so it behaves near enough to
			# a top anchor; this centres these fonts in the 22*scale row.
			ty = ry + round(2 * gui.scale)
			lc = colours.side_bar_line2
			if empty:
				lc = ColourRGBA(lc.r, lc.g, lc.b, round(lc.a * fade))
			ddt.text((round(x) + pad, ty), label, lc, 211, max_w=label_w - pad)
			vx = round(x) + label_w + pad
			max_w = round(w) - label_w - pad * 2
			if key == "Comment" and ("http://" in value or "https://" in value or "www." in value):
				link_x, link_w, target = tauon.draw_linked_text(
					(vx, ty), value, colours.side_bar_line1, 212, max_w=max_w)
				link_rect = (vx + link_x, ry, link_w, row_h)
				tauon.fields.add(link_rect)
				if link_w and tauon.coll(link_rect) and tauon.is_level_zero():
					gui.cursor_want = 3
					if inp.mouse_click:
						webbrowser.open(target, new=2, autoraise=True)
						inp.mouse_click = False
			elif value:
				ddt.text((vx, ty), value, colours.side_bar_line1, 212, max_w=max_w)
			ry += row_h


class GalleryWidget(Widget):
	"""The Album Gallery grid.

	Reuses the main loop's gallery renderer (render_gallery in main(), exposed as
	tauon.gallery_render), which draws — and handles input for — the grid in the
	area described by gui.rspw / gui.panelY / gui.panelBY / window_size. The
	engine routes this widget through the offscreen scratch texture (window
	narrowed to the segment, mouse/fields/menus reframed), so the grid can't draw
	out of bounds; here we just point those geometry vars at the reframed segment
	for the duration of the call, then restore them.

	The preset paths only rebuild tauon.album_dex (the album index) while
	prefs.album_mode is on, so the widget rebuilds it itself when the viewed
	playlist changes (or the index is missing). Content edits to the *same*
	playlist while in custom mode aren't detected yet (same gap as elsewhere:
	those reload hooks are album_mode-gated).
	"""

	kind = "gallery"
	name = N_("Gallery: Classic")
	min_w = 100
	min_h = 80
	single_instance = True  # shared scroll/selection state (gui.album_scroll_px, gallery_scroll)
	offscreen = True

	# The gallery-family widget currently inside its render, if any. Lets
	# gallery_locate detect a locate triggered from within a widget's own
	# render (gallery click → show_current): that widget's per-instance scroll
	# is already live in the gui vars, so the swap must be skipped or the
	# draw's save-back would overwrite the located position.
	_rendering: GalleryWidget | None = None

	def __init__(self) -> None:
		self._dex_playlist_id: int | None = None

	def _ensure_album_dex(self, tauon: Tauon) -> None:
		pctl = tauon.pctl
		playlist = pctl.multi_playlist[pctl.active_playlist_viewing]
		if self._dex_playlist_id != playlist.uuid_int or (
			not tauon.album_dex and playlist.playlist_ids):
			tauon.reload_albums(quiet=True)
			self._dex_playlist_id = playlist.uuid_int

	def background(self, tauon: Tauon) -> ColourRGBA | None:
		return tauon.colours.gallery_background

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		gallery_render = tauon.gallery_render
		self._ensure_album_dex(tauon)
		gui = tauon.gui
		ddt = tauon.ddt
		ws = tauon.window_size
		inp = tauon.inp
		saved = (gui.rspw, gui.panelY, gui.panelBY, gui.lsp, gui.show_playlist,
			gui.album_v_slide_value)
		# Match the text anti-aliasing background to the grid's fill so titles blend
		# cleanly (render_gallery sets this too, but set it up front and restore it
		# below so the gallery's value doesn't leak onto later widgets this frame).
		saved_text_bg = ddt.text_background_colour
		ddt.text_background_colour = tauon.colours.gallery_background
		# The preset's wheel gate only checks "right of the gallery's left edge"
		# (it always touches the window's right edge there), so in the reframed
		# space it would also catch a cursor over widgets beside this segment.
		# Zero the wheel for the call when the (segment-local) cursor is outside,
		# and restore it after so other widgets still receive the event.
		mx, my = inp.mouse_position[0], inp.mouse_position[1]
		over = x <= mx < x + round(w) and y <= my < y + round(h)
		saved_wheel = inp.mouse_wheel
		if not over:
			inp.mouse_wheel = 0
		# The renderer right-anchors at window_size[0] - rspw and spans panelY to
		# window_size[1] - panelBY; in the reframed space the segment IS the
		# window, so full width and no panels puts the grid exactly in the rect.
		gui.rspw = round(w)
		gui.panelY = round(y)
		gui.panelBY = max(0, ws[1] - round(y + h))
		gui.lsp = False
		gui.show_playlist = True
		# Rows are drawn at y = render_pos - album_scroll_px with no panelY term:
		# the preset's top slide (~50*scale) implicitly clears its ~30*scale top
		# panel, leaving a ~20*scale visible gap. The segment has no panel above
		# it, so keep only the visible gap or the grid sits ~30*scale too low.
		gui.album_v_slide_value = max(0, gui.album_v_slide_value - round(30 * gui.scale))
		# The scroll floor is -slide_value and the shared scroll position may sit
		# below the new floor (set while the preset slide was active); lift it or
		# the first row shows offset until the first wheel event re-clamps.
		gui.album_scroll_px = max(gui.album_scroll_px, -gui.album_v_slide_value)
		# Subclass hook: the Album Grid derives art size / gaps / row count from
		# the segment instead of the global gallery settings.
		grid = self._grid_overrides(tauon, w)
		saved_grid = None
		if grid is not None:
			art, h_gap, v_gap, n, margin = grid
			saved_grid = (tauon.album_mode_art_size, gui.album_h_gap, gui.album_v_gap,
				tauon.gall_ren.size, gui.gallery_forced_row_len, gui.gallery_grid_margin,
				gui.gallery_show_text, gui.gallery_scroll_key, gui.album_scroll_px,
				gui.gallery_layout, gui.gallery_anchor, tauon.gallery_scroll)
			tauon.album_mode_art_size = art
			gui.album_h_gap = h_gap
			gui.album_v_gap = v_gap
			# Thumbnails are cache-keyed by size; render them at the derived size
			# (the default arg of gall_ren.render reads this).
			tauon.gall_ren.size = art
			gui.gallery_forced_row_len = n
			gui.gallery_grid_margin = margin
			gui.gallery_show_text = self.titles
			# Per-instance gallery state: own scroll position / row memory /
			# smooth-scroll momentum channel / scroll-bar thumb, so several
			# galleries can coexist without fighting over the shared globals
			# (the Classic widget keeps using the globals).
			gui.gallery_scroll_key = self._scroll_key
			gui.album_scroll_px = self.scroll_px
			gui.gallery_layout = self.gallery_layout
			gui.gallery_anchor = self.gallery_anchor
			if self._scroll_box is None:
				self._scroll_box = type(tauon.gallery_scroll)(tauon=tauon, pctl=tauon.pctl)
			tauon.gallery_scroll = self._scroll_box
			GalleryWidget._rendering = self
			# The top margin comes from the slide gap: the scroll floor is
			# -slide, so at rest the first row sits `margin` below the top.
			gui.album_v_slide_value = margin
			gui.album_scroll_px = max(gui.album_scroll_px, -margin)
		try:
			gallery_render()
		finally:
			(gui.rspw, gui.panelY, gui.panelBY, gui.lsp, gui.show_playlist,
				gui.album_v_slide_value) = saved
			if saved_grid is not None:
				GalleryWidget._rendering = None
				self.scroll_px = gui.album_scroll_px
				self.gallery_layout = gui.gallery_layout
				self.gallery_anchor = gui.gallery_anchor
				(tauon.album_mode_art_size, gui.album_h_gap, gui.album_v_gap,
					tauon.gall_ren.size, gui.gallery_forced_row_len,
					gui.gallery_grid_margin, gui.gallery_show_text,
					gui.gallery_scroll_key, gui.album_scroll_px, gui.gallery_layout, gui.gallery_anchor,
					tauon.gallery_scroll) = saved_grid
			inp.mouse_wheel = saved_wheel
			ddt.text_background_colour = saved_text_bg
		self._after_render(tauon, over)

	def _grid_overrides(self, tauon: Tauon, seg_w: float) -> tuple[int, int, int, int, int] | None:
		"""Return (art_size, h_gap, v_gap, row_len, margin) in scaled px to force
		on the renderer for this widget, or None to use the global gallery
		settings. ``margin`` is the uniform outer inset (left/right/top)."""
		return None

	def _after_render(self, tauon: Tauon, over: bool) -> None:
		"""Hook run after the grid has rendered (overrides restored); ``over`` is
		whether the (segment-local) pointer is inside the segment."""


GRID_PER_ROW_MAX = 30
# Uniform outer margin (px unscaled) around the Gallery: Compact grid —
# based on the inset the preset's narrow-window branch gives on the left
# (20), pulled in slightly, applied on left/right/top so the edges match.
GRID_MARGIN = 15


class GridGalleryWidget(GalleryWidget):
	"""Gallery: Compact — the Album Gallery with tight, segment-derived spacing.

	Instead of the global album_mode_art_size / gap settings, the row length is
	a per-widget setting (albums per row) and the art size is computed so the
	row fills the segment width with the configured spacing between tiles.
	Everything else (scrolling, clicks, the album context menu, the scroll bar,
	titles under the art) is the shared gallery renderer, driven through
	_grid_overrides. Right-click on the background opens gallery_grid_menu
	(built in t_main), whose rows edit this instance's settings.

	NOT single-instance: each instance keeps its own scroll position, row
	memory, smooth-scroll momentum channel and scroll-bar thumb (swapped in
	around the render), so several Compact galleries — and the Classic one,
	which keeps the shared globals — can be shown at the same time.
	"""

	kind = "gallery_grid"
	name = N_("Gallery: Compact")
	min_w = 100
	min_h = 80
	single_instance = False
	offscreen = True

	# The instance whose settings gallery_grid_menu edits, set by whichever
	# instance opened the menu.
	menu_target: GridGalleryWidget | None = None
	menu_tauon: Tauon | None = None
	# Monotonic id source for per-instance smooth-scroll channel keys.
	_instance_counter: int = 0

	def __init__(self) -> None:
		super().__init__()
		self.per_row: int = 5
		self.spacing: int = 4    # px between tiles in a row (unscaled)
		self.v_spacing: int = 4  # px between rows (unscaled)
		self.titles: bool = True  # album/artist lines under the art
		# Per-instance gallery state, swapped into the shared gui vars around
		# the render (and by gallery_locate).
		self.scroll_px: float = 0.0
		self.gallery_layout: tuple[int, float] = (0, 0.0)
		self.gallery_anchor: tuple[float, int, float] | None = None
		GridGalleryWidget._instance_counter += 1
		self._scroll_key: str = f"gallery_grid_{GridGalleryWidget._instance_counter}"
		self._scroll_box = None  # lazily-made private ScrollBox (thumb drag state)

	# -- persistence --
	def get_config(self) -> dict | None:
		return {"per_row": self.per_row, "spacing": self.spacing,
			"v_spacing": self.v_spacing, "titles": self.titles}

	def set_config(self, d: dict) -> None:
		self.per_row = min(GRID_PER_ROW_MAX, max(1, int(d.get("per_row", 5))))
		self.spacing = min(CL_INSET_MAX, max(0, int(d.get("spacing", 4))))
		self.v_spacing = min(CL_INSET_MAX, max(0, int(d.get("v_spacing", 4))))
		self.titles = bool(d.get("titles", True))

	# -- geometry --
	def _grid_overrides(self, tauon: Tauon, seg_w: float) -> tuple[int, int, int, int, int] | None:
		gui = tauon.gui
		scale = gui.scale
		# The renderer's narrow-window width adjustment is disabled under
		# gallery_forced_row_len (it would double the left margin), so the
		# drawing width is exactly the segment width.
		w = round(seg_w)
		n = max(1, self.per_row)
		# With gallery_forced_row_len set, render_gallery lays tiles on the
		# uniform float pitch (w - 2*margin + h_gap) / n starting at margin, so
		# n tiles of art = pitch - spacing separated by `spacing` span the width
		# between matching left/right margins.
		margin = round(GRID_MARGIN * scale)
		if w - margin * 2 < n * round(8 * scale):
			margin = 0  # tiny segment: give the space to the art
		sp = round(self.spacing * scale)
		art = max(round(8 * scale), int((w - margin * 2 + sp) / n - sp))
		# Keep room for the text lines under each tile when this instance shows
		# them (gui.gallery_show_text is overridden to self.titles for the
		# render), like the preset gaps do (update_layout_do: text adds
		# ~41*scale; light-mode card style draws a taller card below the art).
		allow = 0
		if self.titles:
			allow = round(41 * scale)
			if tauon.prefs.use_card_style and tauon.colours.lm:
				allow = round(58 * scale)
		v_gap = round(self.v_spacing * scale) + allow
		return art, sp, v_gap, n, margin

	# -- background context menu --
	def _after_render(self, tauon: Tauon, over: bool) -> None:
		inp = tauon.inp
		# A right-click on an album tile has already activated gallery_menu by
		# now (making is_level_zero False), so this only fires on background.
		if over and inp.right_click and tauon.is_level_zero():
			inp.right_click = False
			GridGalleryWidget.menu_target = self
			GridGalleryWidget.menu_tauon = tauon
			tauon.gallery_grid_menu.activate()

	# -- incrementor callbacks (menu built in t_main; reference arg unused) --
	@classmethod
	def _menu_changed(cls) -> None:
		tauon = cls.menu_tauon
		if tauon is not None:
			tauon.gui.request_frame()
			tauon.custom.save_slots()

	@classmethod
	def menu_per_row_value(cls, ref=None) -> int:
		w = cls.menu_target
		return w.per_row if w else 0

	@classmethod
	def menu_per_row_minus(cls, ref=None) -> None:
		w = cls.menu_target
		if w and w.per_row > 1:
			w.per_row -= 1
			cls._menu_changed()

	@classmethod
	def menu_per_row_plus(cls, ref=None) -> None:
		w = cls.menu_target
		if w and w.per_row < GRID_PER_ROW_MAX:
			w.per_row += 1
			cls._menu_changed()

	@classmethod
	def menu_spacing_value(cls, ref=None) -> int:
		w = cls.menu_target
		return w.spacing if w else 0

	@classmethod
	def menu_spacing_minus(cls, ref=None) -> None:
		w = cls.menu_target
		if w and w.spacing > 0:
			w.spacing -= 1
			cls._menu_changed()

	@classmethod
	def menu_spacing_plus(cls, ref=None) -> None:
		w = cls.menu_target
		if w and w.spacing < CL_INSET_MAX:
			w.spacing += 1
			cls._menu_changed()

	@classmethod
	def menu_toggle_titles(cls, ref=None) -> None:
		w = cls.menu_target
		if w:
			w.titles = not w.titles
			cls._menu_changed()

	@classmethod
	def menu_titles_value(cls, ref=None) -> bool:
		w = cls.menu_target
		return w.titles if w else True

	@classmethod
	def menu_v_spacing_value(cls, ref=None) -> int:
		w = cls.menu_target
		return w.v_spacing if w else 0

	@classmethod
	def menu_v_spacing_minus(cls, ref=None) -> None:
		w = cls.menu_target
		if w and w.v_spacing > 0:
			w.v_spacing -= 1
			cls._menu_changed()

	@classmethod
	def menu_v_spacing_plus(cls, ref=None) -> None:
		w = cls.menu_target
		if w and w.v_spacing < CL_INSET_MAX:
			w.v_spacing += 1
			cls._menu_changed()


class _AlbumflowBase(GalleryWidget):
	"""A perspective album browser backed by the normal gallery art cache.

	The centre album is flanked by overlapping, Y-rotated covers. All artwork
	is submitted as SDL geometry so its filtering, tint, reflections and
	perspective edges stay on the GPU. Selection uses a time-based spring rather
	than frame-sized steps, which keeps the motion consistent on both idle and
	high-refresh displays.
	"""

	kind = "albumflow"
	name = N_("Albumflow")
	min_w = 220
	min_h = 160
	single_instance = False
	offscreen = True

	# Shared grow-only supersampling target. Custom widgets render sequentially,
	# so every Albumflow instance can reuse it without resizing churn.
	_aa_texture = None
	_aa_size: tuple[int, int] = (0, 0)
	_AA_SCALE = 2

	def __init__(self) -> None:
		super().__init__()
		self.selection: int = 0
		self.position: float = 0.0
		self._last_frame: float = 0.0
		self._wheel_accum: float = 0.0
		self._drag_origin: tuple[float, float] | None = None
		self._drag_position: float = 0.0
		self._dragged: bool = False
		self._has_momentum: bool = False
		self._dx: float = 0.0
		self._known_smooth: bool = False
		self._clicked: bool = False

	@staticmethod
	def _render_quad(renderer, points: list[tuple[float, float]], texture=None,
			colours: list[tuple[float, float, float, float]] | None = None,
			uv: list[tuple[float, float]] | None = None) -> None:
		"""Submit one blendable quad through SDL's geometry path."""
		if colours is None:
			colours = [(1.0, 1.0, 1.0, 1.0)] * 4
		if uv is None:
			uv = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
		vertices = [
			(px, py, u, v, *colour)
			for (px, py), (u, v), colour in zip(points, uv, colours)
		]
		indices = (0, 1, 2, 0, 2, 3)
		if texture is not None:
			sdl3.set_texture_blend_mode(texture, sdl3.SDL_BLENDMODE_BLEND)
		else:
			sdl3.set_render_draw_blend_mode(renderer, sdl3.SDL_BLENDMODE_BLEND)
		sdl3.render_geometry(renderer, texture, vertices, indices)

	@classmethod
	def _render_textured_cover(cls, renderer, points: list[tuple[float, float]],
			texture, colour: tuple[float, float, float, float]) -> None:
		"""Subdivide a cover to approximate perspective-correct texture mapping.

		SDL geometry interpolates UVs affinely. Narrow vertical strips make the
		difference from projective mapping imperceptible without introducing a
		custom shader or changing Tauon's renderer state.
		"""
		strips = 8
		vertex_count = (strips + 1) * 2
		vertices = []
		for strip in range(strips + 1):
			sx = strip / strips
			for row in range(2):
				px, py = cls._sample_quad(points, sx, float(row))
				vertices.append((px, py, sx, float(row), *colour))
		index_values = []
		for strip in range(strips):
			top_left = strip * 2
			top_right = top_left + 2
			index_values.extend((
				top_left, top_right, top_right + 1,
				top_left, top_right + 1, top_left + 1,
			))
		sdl3.set_texture_blend_mode(texture, sdl3.SDL_BLENDMODE_BLEND)
		sdl3.render_geometry(renderer, texture, vertices, index_values)

	@classmethod
	def _render_reflection(cls, renderer, texture,
			points: list[tuple[float, float]], shade: float,
			distance: float, scale: float) -> None:
		"""Render a short mirrored crop without vertically squashing the art."""
		fraction = 0.13 if distance < 1.4 else 0.085
		left_height = max(1.0, points[3][1] - points[0][1])
		right_height = max(1.0, points[2][1] - points[1][1])
		top_left = (points[3][0], points[3][1] + 2 * scale)
		top_right = (points[2][0], points[2][1] + 2 * scale)
		reflection = [
			top_left,
			top_right,
			(top_right[0], top_right[1] + right_height * fraction),
			(top_left[0], top_left[1] + left_height * fraction),
		]
		top_alpha = (0.19 if distance < 0.6 else 0.10) * shade
		cls._render_quad(
			renderer,
			reflection,
			texture=texture,
			colours=[
				(shade, shade, shade, top_alpha),
				(shade, shade, shade, top_alpha),
				(shade, shade, shade, 0.0),
				(shade, shade, shade, 0.0),
			],
			uv=[
				(0.0, 1.0),
				(1.0, 1.0),
				(1.0, 1.0 - fraction),
				(0.0, 1.0 - fraction),
			],
		)

	@staticmethod
	def _sample_quad(points: list[tuple[float, float]], sx: float, sy: float) -> tuple[float, float]:
		"""Bilinear point inside a perspective quad."""
		tl, tr, br, bl = points
		top_x = tl[0] + (tr[0] - tl[0]) * sx
		top_y = tl[1] + (tr[1] - tl[1]) * sx
		bottom_x = bl[0] + (br[0] - bl[0]) * sx
		bottom_y = bl[1] + (br[1] - bl[1]) * sx
		return top_x + (bottom_x - top_x) * sy, top_y + (bottom_y - top_y) * sy

	@staticmethod
	def _contains(points: list[tuple[float, float]], x: float, y: float) -> bool:
		"""Point-in-convex-quad test that accepts either winding direction."""
		sign = 0
		for index in range(4):
			ax, ay = points[index]
			bx, by = points[(index + 1) % 4]
			cross = (bx - ax) * (y - ay) - (by - ay) * (x - ax)
			if abs(cross) < 0.01:
				continue
			this_sign = 1 if cross > 0 else -1
			if sign and this_sign != sign:
				return False
			sign = this_sign
		return True

	@staticmethod
	def _cover_quad(offset: float, width: float, centre_y: float,
			art_size: float) -> list[tuple[float, float]]:
		"""Project one card in the traditional overlapping Coverflow fan."""
		distance = abs(offset)
		side = min(1.0, distance)
		far = min(4.0, max(0.0, distance - 1.0))
		if distance <= 1.0:
			normal = (1.0 - math.exp(-1.65 * distance)) / (1.0 - math.exp(-1.65))
			displacement = art_size * 0.72 * normal
		else:
			displacement = art_size * (0.72 + (distance - 1.0) * 0.25)
		centre_x = width / 2 + math.copysign(displacement, offset) if offset else width / 2
		cover_w = art_size * (1.0 - side * 0.48 - far * 0.025)
		cover_h = art_size * (1.0 - side * 0.15 - far * 0.025)
		tilt = cover_h * 0.105 * side
		# The inner edge recedes toward the selected cover while the outer edge
		# remains full-height, opening each face toward its viewport edge.
		left_inset = tilt if offset > 0 else 0.0
		right_inset = tilt if offset < 0 else 0.0
		left = centre_x - cover_w / 2
		right = centre_x + cover_w / 2
		top = centre_y - cover_h / 2
		bottom = centre_y + cover_h / 2
		return [
			(left, top + left_inset),
			(right, top + right_inset),
			(right, bottom - right_inset),
			(left, bottom - left_inset),
		]

	@classmethod
	def _fit_quad(cls, points: list[tuple[float, float]], texture_w: float,
			texture_h: float) -> list[tuple[float, float]]:
		"""Letterbox uncommon non-square artwork inside a classic square card."""
		left = top = 0.0
		right = bottom = 1.0
		if texture_w > texture_h and texture_w:
			inset = (1.0 - texture_h / texture_w) / 2
			top, bottom = inset, 1.0 - inset
		elif texture_h > texture_w and texture_h:
			inset = (1.0 - texture_w / texture_h) / 2
			left, right = inset, 1.0 - inset
		return [
			cls._sample_quad(points, left, top),
			cls._sample_quad(points, right, top),
			cls._sample_quad(points, right, bottom),
			cls._sample_quad(points, left, bottom),
		]

	@staticmethod
	def _face_colour(edge: tuple[int, int, int], shade: float,
			light: float, lift: float = 0.0) -> tuple[float, float, float, float]:
		return (
			min(1.0, edge[0] / 255 * shade * light + lift),
			min(1.0, edge[1] / 255 * shade * light + lift),
			min(1.0, edge[2] / 255 * shade * light + lift),
			1.0,
		)

	@staticmethod
	def _painter_key(album_index: int, position: float) -> tuple[float, float]:
		offset = album_index - position
		return -abs(offset), -offset

	def _sync_playlist(self, tauon: Tauon) -> None:
		old_playlist_id = self._dex_playlist_id
		self._ensure_album_dex(tauon)
		if old_playlist_id == self._dex_playlist_id:
			return
		if not tauon.album_dex:
			self.selection = 0
			self.position = 0.0
			self._last_frame = 0.0
			return
		selected = tauon.pctl.selected_in_playlist
		target = 0
		for album_index, playlist_position in enumerate(tauon.album_dex):
			if playlist_position > selected:
				break
			target = album_index
		self.selection = target
		self.position = float(target)
		self._last_frame = 0.0

	def _select(self, tauon: Tauon, album_index: int, play: bool = False) -> None:
		if not tauon.album_dex:
			return
		album_index = max(0, min(album_index, len(tauon.album_dex) - 1))
		self.selection = album_index
		playlist_position = tauon.album_dex[album_index]
		playlist = tauon.pctl.multi_playlist[tauon.pctl.active_playlist_viewing].playlist_ids
		if playlist_position >= len(playlist):
			return
		tauon.pctl.playlist_view_position = playlist_position
		tauon.pctl.selected_in_playlist = playlist_position
		tauon.gui.request_tracklist_redraw()
		if play:
			tauon.pctl.jump(playlist[playlist_position], playlist_position)
			tauon.pctl.show_current()
		tauon.gui.request_frame()

	def locate(self, tauon: Tauon, playlist_position: int) -> None:
		"""Move to the album containing a playlist position."""
		target = 0
		for album_index, album_start in enumerate(tauon.album_dex):
			if album_start > playlist_position:
				break
			target = album_index
		self.selection = target
		tauon.gui.request_frame()

	def _advance_animation(self, tauon: Tauon) -> None:
		now = time.monotonic()
		if self._last_frame == 0.0:
			self._last_frame = now
		delta = min(0.05, max(0.0, now - self._last_frame))
		self._last_frame = now
		if (self._has_momentum and self._known_smooth) or self._drag_origin is not None and self._dragged:
			return
		distance = self.selection - self.position
		if abs(distance) < 0.001:
			self.position = float(self.selection)
			self._clicked = False
			return
		# Exponential ease-out is stable across varying frame rates and never
		# overshoots when the user reverses direction mid-animation.
		self.position += distance * (1.0 - math.exp(-delta * 13.0))
		tauon.gui.request_frame()

	def _handle_input(self, tauon: Tauon, over: bool,
			hit_quads: list[tuple[int, list[tuple[float, float]]]], art_size: float, rect: tuple[int, int, int, int]) -> None:
		inp = tauon.inp
		if not self._has_momentum and (not over or not tauon.is_level_zero(False)):
			if inp.mouse_up:
				self._drag_origin = None
			return

		inp.mouse_position[0] += rect[0]
		inp.mouse_position[1] += rect[1]
		scroll = -tauon.smooth_scroll.get_scroll("albumflow", rect, coeff=500*tauon.gui.scale, sideways=True)/(500*tauon.gui.scale)
		inp.mouse_position[0] -= rect[0]
		inp.mouse_position[1] -= rect[1]
		self._has_momentum = (abs(scroll*300*tauon.gui.scale)>1.5 or tauon.touch_input_tracker.is_down) and not inp.mouse_wheel
		self._known_smooth = (not inp.mouse_wheel) \
			and (self._known_smooth or tauon.touch_input_tracker.is_scroll)
		if scroll or tauon.touch_input_tracker.is_scroll:
			if inp.mouse_wheel:
				self._wheel_accum -= inp.mouse_wheel
				threshold = 0.55 if inp.mouse_wheel_precise else 0.1
				if abs(self._wheel_accum) >= threshold:
					steps = max(1, min(3, round(abs(self._wheel_accum))))
					direction = 1 if self._wheel_accum > 0 else -1
					self._select(tauon, self.selection + direction * steps)
					# self.position -= self._wheel_accum#direction * steps
					self._wheel_accum = 0.0
					tauon.gui.request_frame()
				inp.mouse_wheel = 0

			elif self._has_momentum and self._known_smooth:
				last = max(0, len(tauon.album_dex) - 1)
				if inp.mouse_wheel:
					mult = 1
				else:
					mult = 5*tauon.gui.scale
				self.position -= scroll*mult
				self.position = max(0.0, min(last, self.position))
				self.selection = round(self.position)
				tauon.gui.request_frame()

		elif self.position != round(self.position) and self._known_smooth and not self._clicked:
			self._select(tauon, round(self.position)) or not self._known_smooth

		if inp.key_focused == 0:
			if inp.key_left_press:
				self._select(tauon, self.selection - 1)
				inp.key_left_press = False
			elif inp.key_right_press:
				self._select(tauon, self.selection + 1)
				inp.key_right_press = False
			elif inp.key_home_press:
				self._select(tauon, 0)
				inp.key_home_press = False
			elif inp.key_end_press:
				self._select(tauon, len(tauon.album_dex) - 1)
				inp.key_end_press = False
			elif inp.key_return_press:
				self._select(tauon, self.selection, play=True)
				inp.key_return_press = False

		mx, my = inp.mouse_position
		if inp.middle_click:
			# Match the normal album gallery: queue the topmost visible album
			# where covers overlap.
			for album_index, points in reversed(hit_quads):
				if not self._contains(points, mx, my):
					continue
				playlist_position = tauon.album_dex[album_index]
				playlist = tauon.pctl.multi_playlist[
					tauon.pctl.active_playlist_viewing].playlist_ids
				if playlist_position < len(playlist):
					tauon.add_album_to_queue(
						playlist[playlist_position],
						playlist_position,
						tauon.pctl.pl_to_id(tauon.pctl.active_playlist_viewing),
					)
				inp.middle_click = False
				break

		if inp.mouse_click:
			self._drag_origin = (mx, my)
			self._drag_position = self.position
			self._dragged = False
			# Reverse painter order: the nearest cover wins in overlap regions.
			for album_index, points in reversed(hit_quads):
				if self._contains(points, mx, my):
					play = album_index == self.selection
					self._select(tauon, album_index, play=play)
					self._has_momentum = False
					self._dx = 0.0
					self._clicked = True
					inp.mouse_click = False
					if play:
						inp.d_mouse_click = False
					break

		# if inp.mouse_down and self._drag_origin is not None:
		# 	dx = mx - self._drag_origin[0]
		# 	self._dx = max(self._dx, abs(dx))
		# 	if self._dx > 7 * tauon.gui.scale:
		# 		self._dragged = True
		# 		pitch = max(24.0, art_size * 0.25)
		# 		last = max(0, len(tauon.album_dex) - 1)
		# 		self.position = max(0.0, min(self._drag_position - dx / pitch, float(last)))
		# 		self.selection = round(self.position)
		# 		tauon.gui.request_frame()
		if inp.mouse_up and self._drag_origin is not None:
			if self._dragged:
				self._select(tauon, round(self.position))
			self._drag_origin = None
			self._dx = 0.0

	@staticmethod
	def _begin_antialias(renderer, w: float, h: float):
		"""Switch to a 2x render target and return the state needed to composite."""
		owner = _AlbumflowBase
		scale = owner._AA_SCALE
		target_w = max(1, math.ceil(w * scale))
		target_h = max(1, math.ceil(h * scale))
		old_w, old_h = owner._aa_size
		if owner._aa_texture is None or target_w > old_w or target_h > old_h:
			if owner._aa_texture is not None:
				sdl3.destroy_texture(owner._aa_texture)
			old_w = max(target_w, old_w)
			old_h = max(target_h, old_h)
			owner._aa_texture = sdl3.create_texture(
				renderer,
				sdl3.SDL_PIXELFORMAT_ARGB8888,
				sdl3.SDL_TEXTUREACCESS_TARGET,
				old_w,
				old_h,
			)
			if owner._aa_texture is None:
				owner._aa_size = (0, 0)
				return None
			sdl3.set_texture_blend_mode(owner._aa_texture, sdl3.SDL_BLENDMODE_BLEND)
			sdl3.set_texture_scale_mode(owner._aa_texture, sdl3.SDL_SCALEMODE_LINEAR)
			owner._aa_size = (old_w, old_h)

		scale_x, scale_y = sdl3.get_render_scale(renderer)
		previous_target = sdl3.get_render_target(renderer)
		sdl3.set_render_target(renderer, owner._aa_texture)
		sdl3.set_render_scale(renderer, scale, scale)
		sdl3.set_render_draw_blend_mode(renderer, sdl3.SDL_BLENDMODE_NONE)
		sdl3.set_render_draw_color(renderer, 0, 0, 0, 0)
		sdl3.render_clear(renderer)
		sdl3.set_render_draw_blend_mode(renderer, sdl3.SDL_BLENDMODE_BLEND)
		return previous_target, scale_x, scale_y, target_w, target_h

	@staticmethod
	def _finish_antialias(renderer, state, w: float, h: float) -> None:
		previous_target, scale_x, scale_y, target_w, target_h = state
		sdl3.set_render_scale(renderer, scale_x, scale_y)
		sdl3.set_render_target(renderer, previous_target)
		source = sdl3.FRect(0, 0, target_w, target_h)
		destination = sdl3.FRect(0, 0, w, h)
		sdl3.render_texture(renderer, _AlbumflowBase._aa_texture, source, destination)

	def draw(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		"""Supersample album art, then draw UI overlays at native resolution."""
		tauon.fields.add((x, y, w, h))
		background = tauon.colours.gallery_background
		tauon.ddt.rect((x, y, w, h), background)
		tauon.ddt.text_background_colour = background
		state = self._begin_antialias(tauon.renderer, w, h)
		if state is None:
			self._draw_scene(tauon, x, y, w, h, content_rect)
		else:
			try:
				self._draw_scene(tauon, x, y, w, h, content_rect)
			finally:
				self._finish_antialias(tauon.renderer, state, w, h)
		self._draw_overlay(tauon, w, h)


class AlbumflowWidget(_AlbumflowBase):
	"""A boxed album browser with optional compact edge stacks.

	The readable centre scene uses a traditional Coverflow perspective and
	spacing. With Stacks enabled, only the outermost covers turn into compact
	vertical profile stacks. Disabling Stacks keeps the same 3D box treatment
	while allowing the fan to continue naturally through the viewport edges.
	"""

	kind = "albumflow"
	name = N_("Albumflow")
	menu_target: AlbumflowWidget | None = None
	menu_tauon: Tauon | None = None

	def __init__(self) -> None:
		super().__init__()
		self.stacks: bool = True
		self.cd: bool = False
		self.vinyl: bool = not self.cd
		self.spine_aspect: float = 0.083 if self.cd else 0.022
		self.stack_distance: float = 6.0 if self.cd else 9.0

	def get_config(self) -> dict | None:
		return {"stacks": self.stacks, "cd": self.cd, "vinyl": self.vinyl}

	def set_config(self, d: dict) -> None:
		self.stacks = bool(d.get("stacks", True))
		self.cd = bool(d.get("cd", True))
		self.vinyl = not self.cd
		self.spine_aspect: float = 0.083 if self.cd else 0.022
		self.stack_distance: float = 6.0 if self.cd else 9.0

	@classmethod
	def _menu_changed(cls) -> None:
		tauon = cls.menu_tauon
		if tauon is not None:
			tauon.gui.request_frame()
			tauon.custom.save_slots()

	@classmethod
	def menu_stacks_value(cls) -> bool:
		widget = cls.menu_target
		return widget.stacks if widget else False

	@classmethod
	def menu_toggle_stacks(cls, ref=None) -> None:
		widget = cls.menu_target
		if widget is not None:
			widget.stacks = not widget.stacks
			cls._menu_changed()

	@classmethod
	def menu_set_cd(cls, ref=None) -> None:
		widget = cls.menu_target
		if widget is not None:
			widget.cd = True
			widget.vinyl = False
			widget.spine_aspect = 0.083
			widget.stack_distance = 6.0
			cls._menu_changed()

	@classmethod
	def menu_set_vinyl(cls, ref=None) -> None:
		widget = cls.menu_target
		if widget is not None:
			widget.vinyl = True
			widget.cd = False
			widget.spine_aspect = 0.022
			widget.stack_distance = 9.0
			cls._menu_changed()

	@classmethod
	def menu_cd_value(cls) -> bool:
		widget = cls.menu_target
		return widget.cd if widget else False

	@classmethod
	def menu_vinyl_value(cls) -> bool:
		widget = cls.menu_target
		return widget.vinyl if widget else False

	def _open_context_menu(self, tauon: Tauon, over: bool) -> None:
		inp = tauon.inp
		if over and inp.right_click and tauon.is_level_zero():
			inp.right_click = False
			AlbumflowWidget.menu_target = self
			AlbumflowWidget.menu_tauon = tauon
			tauon.albumflow_menu.activate()

	def _box_geometry(self, offset: float, width: float, centre_y: float,
			art_height: float, aspect: float, scale: float, stacks: bool = True):
		distance = abs(offset)
		aspect = max(0.35, min(2.4, aspect))
		classic_front = _AlbumflowBase._cover_quad(
			offset, width, centre_y, art_height)
		front = _AlbumflowBase._fit_quad(classic_front, aspect, 1.0)

		transition = 0.0
		transition_end = math.inf
		if stacks:
			# The reference layout completes its turn at neighbour nine. Wider
			# widgets postpone that point so the readable fan fills the scene;
			# in narrow widgets the minimum transition lies beyond the edge.
			half_width_in_covers = width / max(2.0 * art_height, 1.0)
			transition_end = max(
				self.stack_distance,
				(half_width_in_covers - 0.89) / (2.25/self.stack_distance),
			)
			transition_start = transition_end - 4.0
			transition = min(
				1.0,
				max(0.0, (distance - transition_start) / 4.0),
			)
			transition = transition * transition * (3.0 - 2.0 * transition)
		angle = math.radians(87.0 * transition)
		if transition > 0.0:
			left_height = front[3][1] - front[0][1]
			right_height = front[2][1] - front[1][1]
			profile_height = max(left_height, right_height)
			profile_width = max(
				2.0 * scale,
				(front[1][0] - front[0][0]) * 0.12,
			)
			stack_distance = max(0.0, distance - transition_end)
			profile_x = (front[0][0] + front[1][0]) / 2
			if stack_distance > 0.0:
				stack_start = art_height * (
					0.72 + (transition_end - 1.0) * 0.25)
				stack_limit = max(stack_start, width / 2 - art_height * 0.025)
				stack_capacity = max(1.0, 29.0 - transition_end)
				minimum_pitch = max(
					3.0 * scale,
					art_height * 0.75 * self.spine_aspect + scale,
				)
				curve_span = max(
					0.0,
					stack_limit - stack_start - minimum_pitch * stack_capacity,
				)
				curve_progress = (
					1.0 - math.exp(-0.18 * stack_distance)
				) / (1.0 - math.exp(-0.18 * stack_capacity))
				profile_shift = (
					stack_start
					+ minimum_pitch * stack_distance
					+ curve_span * curve_progress
				)
				profile_x = width / 2 + math.copysign(profile_shift, offset)
			profile = [
				(profile_x - profile_width / 2, centre_y - profile_height / 2),
				(profile_x + profile_width / 2, centre_y - profile_height / 2),
				(profile_x + profile_width / 2, centre_y + profile_height / 2),
				(profile_x - profile_width / 2, centre_y + profile_height / 2),
			]
			front = [
				(
					current[0] + (target[0] - current[0]) * transition,
					current[1] + (target[1] - current[1]) * transition,
				)
				for current, target in zip(front, profile)
			]

		left_height = front[3][1] - front[0][1]
		right_height = front[2][1] - front[1][1]
		box_height = max(left_height, right_height)
		width = abs(front[0][0]-front[1][0])
		depth_scale = box_height / max(1.0, art_height)
		if distance >= self.stack_distance:
			spine_width = box_height * self.spine_aspect
			spine_vert_factor = 1
		else:
			spine_factor = math.sin( math.acos( min(1,width/box_height) ) )
			spine_width = box_height* self.spine_aspect * spine_factor
			spine_vert_factor = 1.0 - 0.7**(abs(offset)+2) * self.spine_aspect # faux perspective
		if offset < 0:
			spine = [
				(front[0][0] - spine_width, centre_y - (centre_y-front[0][1])*spine_vert_factor),
				front[0],
				front[3],
				(front[3][0] - spine_width, centre_y + (front[3][1]-centre_y)*spine_vert_factor),
			]
		else:
			spine = [
				front[1],
				(front[1][0] + spine_width, centre_y - (centre_y-front[1][1])*spine_vert_factor),
				(front[2][0] + spine_width, centre_y + (front[2][1]-centre_y)*spine_vert_factor),
				front[2],
			]
		if offset < 0:
			hit = [spine[0], front[1], front[2], spine[3]]
		else:
			hit = [front[0], spine[1], spine[2], front[3]]
		return front, spine, hit, angle, depth_scale

	@staticmethod
	def _edge_strip(points: list[tuple[float, float]], right: bool,
			width: float) -> list[tuple[float, float]]:
		left_x = points[0][0]
		right_x = points[1][0]
		width = min(width, max(0.0, (right_x - left_x) / 2))
		if right:
			return [
				(right_x - width, points[1][1]),
				points[1],
				points[2],
				(right_x - width, points[2][1]),
			]
		return [
			points[0],
			(left_x + width, points[0][1]),
			(left_x + width, points[3][1]),
			points[3],
		]

	def _draw_scene(self, tauon: Tauon, x: float, y: float, w: float, h: float, content_rect: tuple[int, int, int, int] | None = None) -> None:
		self._sync_playlist(tauon)
		gui = tauon.gui
		renderer = tauon.renderer
		tauon.fields.add((x, y, w, h))

		if not tauon.album_dex:
			return

		art_height = max(72 * gui.scale, min(w * 0.34, h * 0.58))
		art_height = min(art_height, w * 0.64)
		centre_y = max(art_height * 0.58, h * 0.39)
		centre_y = min(centre_y, h - art_height * 0.90)
		thumbnail_size = max(96, round(art_height / 32) * 32)
		visible_radius = 29
		playlist = tauon.pctl.multi_playlist[tauon.pctl.active_playlist_viewing].playlist_ids

		def build_boxes():
			first = max(0, math.floor(self.position) - visible_radius)
			last = min(len(tauon.album_dex), math.ceil(self.position) + visible_radius + 1)
			boxes = []
			for album_index in range(first, last):
				playlist_position = tauon.album_dex[album_index]
				if playlist_position >= len(playlist):
					continue
				track = tauon.pctl.get_track(playlist[playlist_position])
				texture_info = tauon.gall_ren.render(
					track, (0, 0), size=thumbnail_size, return_texture=True)
				aspect = 1.0
				edge_colour = (48, 48, 48)
				if isinstance(texture_info, tuple):
					_texture, texture_w, texture_h, edge_colour = texture_info
					if texture_h > 0:
						aspect = texture_w / texture_h
				front, spine, hit, angle, depth_scale = self._box_geometry(
					album_index - self.position,
					w,
					centre_y,
					art_height,
					aspect,
					gui.scale,
					self.stacks,
				)
				boxes.append((
					album_index, track, texture_info, edge_colour,
					front, spine, hit, angle, depth_scale,
				))
			return boxes

		boxes = build_boxes()
		hit_order = sorted(
			boxes,
			key=lambda box: self._painter_key(box[0], self.position),
		)
		hit_quads = [(box[0], box[6]) for box in hit_order]
		if tauon.touch_input_tracker.start_position_px != (0,0):
			mx, my = tauon.touch_input_tracker.start_position_px[0] - content_rect[0], tauon.touch_input_tracker.start_position_px[1] - content_rect[1]
		else:
			mx, my = tauon.inp.mouse_position
		over = x <= mx < x+w and y <= my < y+h
		self._open_context_menu(tauon, over)
		old_position = self.position

		self._handle_input(tauon, over, hit_quads, art_height, content_rect)
		self._advance_animation(tauon)
		if self.position != old_position:
			boxes = build_boxes()

		draw_order = sorted(
			boxes,
			key=lambda box: self._painter_key(box[0], self.position),
		)

		for album_index, _track, texture_info, edge_colour, front, spine, _hit, angle, _depth_scale in draw_order:
			offset = album_index - self.position
			distance = abs(offset)
			shade = max(0.54, 1.0 - min(distance, 5.0) * 0.085)
			is_centred = distance < 0.01

			if not is_centred:
				# The only visible side is a thin, solid vertical spine using
				# the dominant artwork colour. Geometry eases it to sub-pixel
				# width near face-on; centred covers submit no spine at all.
				self._render_quad(
					renderer,
					spine,
					colours=[self._face_colour(
						edge_colour, shade, 0.76, 0.01)] * 4,
				)
			outer_right = offset >= 0

			if isinstance(texture_info, tuple):
				texture, _texture_w, _texture_h, _edge_colour = texture_info
				self._render_textured_cover(
					renderer, front, texture, (shade, shade, shade, 1.0))
				self._render_reflection(
					renderer, texture, front, shade, distance, gui.scale)
			else:
				front_colour = self._face_colour(edge_colour, shade, 0.78)
				self._render_quad(renderer, front, colours=[front_colour] * 4)

			if not is_centred:
				# Side covers retain a restrained vertical bevel; the selected
				# face is rendered as completely flat, unmodified cover art.
				front_width = front[1][0] - front[0][0]
				# Keep the full stack treatment, but suppress the bevel more
				# aggressively while a cover is close to the selected face.

				bevel_factor = math.sin(math.acos(min(1,front_width/art_height)))
				full_bevel_width = art_height * self.spine_aspect * bevel_factor
				if self.vinyl:
					light_strip = self._edge_strip(front, outer_right, full_bevel_width)
					dark_strip = self._edge_strip(front, not outer_right, full_bevel_width)
					light = self._face_colour(edge_colour, shade, 1.12, 0.028)
					light = (
						light[0], light[1], light[2], 0.42 * bevel_factor)
					self._render_quad(renderer, light_strip, colours=[light] * 4)
					self._render_quad(
						renderer,
						dark_strip,
						colours=[(0.0, 0.0, 0.0, 0.24 * bevel_factor)] * 4,
					)

				# When almost in profile, reinforce the bright seam so the
				# artwork remains legible as a distinct box.
				if self.vinyl:
					if math.degrees(angle) > 72:
						seam = self._edge_strip(
							front,
							outer_right,
							max(gui.scale, full_bevel_width * 0.55),
						)
						seam_colour = self._face_colour(edge_colour, shade, 1.22, 0.075)
						self._render_quad(renderer, seam, colours=[seam_colour] * 4)

	def _draw_overlay(self, tauon: Tauon, w: float, h: float) -> None:
		"""Draw labels after compositing the supersampled album artwork."""
		gui = tauon.gui
		ddt = tauon.ddt
		colours = tauon.colours
		if not tauon.album_dex:
			ddt.text((w / 2, h / 2 - 8 * gui.scale, 2), _("No albums"),
				colours.side_bar_line2, 211)
			return

		# Keep label placement aligned with the artwork layout, which is rendered
		# separately in the supersampled scene above.
		art_height = max(72 * gui.scale, min(w * 0.34, h * 0.58))
		art_height = min(art_height, w * 0.64)
		centre_y = max(art_height * 0.58, h * 0.39)
		centre_y = min(centre_y, h - art_height * 0.90)
		playlist = tauon.pctl.multi_playlist[tauon.pctl.active_playlist_viewing].playlist_ids
		selected_position = tauon.album_dex[self.selection]
		if selected_position < len(playlist):
			track = tauon.pctl.get_track(playlist[selected_position])
			album = track.album or track.parent_folder_name or _("Unknown Album")
			artist = track.album_artist or track.artist or _("Unknown Artist")
			title_y = min(h - 38 * gui.scale, centre_y + art_height * 0.65)
			max_text_w = max(40, min(w - 30 * gui.scale, art_height * 1.8))
			ddt.text((w / 2, title_y, 2), album, colours.side_bar_line1, 212, max_w=max_text_w)
			ddt.text((w / 2, title_y + 18 * gui.scale, 2), artist,
				colours.gallery_artist_line, 312, max_w=max_text_w)
			ddt.text((w - 10 * gui.scale, h - 20 * gui.scale, 1),
				f"{self.selection + 1} / {len(tauon.album_dex)}",
				colours.side_bar_line2, 310)


class WidgetSpec:
	"""Registry entry describing an addable widget and its sizing defaults."""

	def __init__(self, kind: str, name: str, category: str, factory: Callable[[WidgetSpec], Widget],
			lock_v: bool = False, lock_h: bool = False, fixed_w: int = 0, fixed_h: int = 0,
			single_instance: bool = False,
			colour: ColourRGBA | None = None) -> None:
		self.kind = kind
		self.name = name
		self.category = category
		self.factory = factory
		self.lock_v = lock_v
		self.lock_h = lock_h
		self.fixed_w = fixed_w
		self.fixed_h = fixed_h
		self.single_instance = single_instance
		self.colour = colour or ColourRGBA(28, 28, 34, 255)

	def make(self) -> Widget:
		return self.factory(self)


def _art(spec: WidgetSpec) -> Widget:
	return ArtBoxWidget()


def _top_panel(spec: WidgetSpec) -> Widget:
	return TopPanelWidget()


def _playback_panel(spec: WidgetSpec) -> Widget:
	return PlaybackPanelWidget()


def _playback_panel_feux(spec: WidgetSpec) -> Widget:
	return PlaybackPanelFeuxWidget()


def _playlist_list(spec: WidgetSpec) -> Widget:
	return PlaylistListWidget()


def _queue(spec: WidgetSpec) -> Widget:
	return QueueWidget()


def _artist_list(spec: WidgetSpec) -> Widget:
	return ArtistListWidget()


def _folder_nav(spec: WidgetSpec) -> Widget:
	return FolderNavWidget()


def _artist_info(spec: WidgetSpec) -> Widget:
	return ArtistInfoWidget()


def _tracklist(spec: WidgetSpec) -> Widget:
	return TracklistWidget()


def _gallery(spec: WidgetSpec) -> Widget:
	return GalleryWidget()


def _gallery_grid(spec: WidgetSpec) -> Widget:
	return GridGalleryWidget()


def _albumflow(spec: WidgetSpec) -> Widget:
	return AlbumflowWidget()


def _details(spec: WidgetSpec) -> Widget:
	return DetailsWidget()


def _meta_center(spec: WidgetSpec) -> Widget:
	return MetaCenterWidget()


def _meta_centered(spec: WidgetSpec) -> Widget:
	return MetaCenteredWidget()


def _lyrics(spec: WidgetSpec) -> Widget:
	return LyricsWidget()


def _milkdrop(spec: WidgetSpec) -> Widget:
	return MilkDropWidget()


def _vis_sticks(spec: WidgetSpec) -> Widget:
	return SticksVisWidget()


def _vis_glass(spec: WidgetSpec) -> Widget:
	return GlassSpectrumWidget()


def _vis_spectrogram(spec: WidgetSpec) -> Widget:
	return SpectrogramWidget()


# Registry — the Add menu and (de)serialization are driven by this table. The
# lock / single-instance defaults follow the agreed widget table.
WIDGET_SPECS: list[WidgetSpec] = [
	WidgetSpec("tracklist", N_("Tracklist"), "Content", _tracklist, single_instance=True,
		colour=ColourRGBA(24, 24, 28, 255)),
	WidgetSpec("gallery", N_("Gallery: Classic"), "Content", _gallery, single_instance=True,
		colour=ColourRGBA(26, 24, 30, 255)),
	WidgetSpec("gallery_grid", N_("Gallery: Compact"), "Content", _gallery_grid,
		colour=ColourRGBA(26, 24, 30, 255)),
	WidgetSpec("albumflow", N_("Albumflow"), "Content", _albumflow,
		colour=ColourRGBA(22, 22, 28, 255)),
	WidgetSpec("art", N_("Art Box"), "Content", _art, single_instance=True, colour=ColourRGBA(20, 20, 20, 255)),
	WidgetSpec("playlist_list", N_("Playlist List"), "Side Panels", _playlist_list, single_instance=True,
		colour=ColourRGBA(24, 26, 30, 255)),
	WidgetSpec("folder_nav", N_("Folder Navigator"), "Side Panels", _folder_nav, single_instance=True,
		colour=ColourRGBA(24, 26, 28, 255)),
	WidgetSpec("artist_list", N_("Artist List"), "Side Panels", _artist_list, single_instance=True,
		colour=ColourRGBA(24, 28, 26, 255)),
	WidgetSpec("queue", N_("Queue"), "Side Panels", _queue, single_instance=True,
		colour=ColourRGBA(28, 26, 24, 255)),
	WidgetSpec("lyrics", N_("Lyrics Box"), "Content", _lyrics, single_instance=True, colour=ColourRGBA(26, 26, 30, 255)),
	WidgetSpec("meta_center", N_("Track: Titles"), "Content", _meta_center, colour=ColourRGBA(30, 30, 34, 255)),
	WidgetSpec("meta_centered", N_("Track: Titles (Centred)"), "Content", _meta_centered, colour=ColourRGBA(30, 31, 35, 255)),
	WidgetSpec("details", N_("Track: Details"), "Content", _details, colour=ColourRGBA(28, 30, 36, 255)),
	WidgetSpec("artist_info", N_("Artist Info"), "Content", _artist_info, single_instance=True,
		colour=ColourRGBA(30, 28, 34, 255)),
	WidgetSpec("milkdrop", N_("Visualiser: Milkdrop"), "Visualizers", _milkdrop,
		single_instance=True, colour=ColourRGBA(18, 18, 28, 255)),
	WidgetSpec("vis_sticks", N_("Visualiser: Bars"), "Visualizers", _vis_sticks,
		single_instance=True, colour=ColourRGBA(16, 16, 22, 255)),
	WidgetSpec("vis_spectrogram", N_("Visualiser: Spectrogram"), "Visualizers", _vis_spectrogram,
		single_instance=True, colour=ColourRGBA(12, 12, 16, 255)),
	WidgetSpec("vis_glass", N_("Visualiser: Glass Spectrum"), "Visualizers", _vis_glass,
		single_instance=True, colour=ColourRGBA(14, 26, 40, 255)),
	WidgetSpec("playback_panel", N_("Playback Panel"), "Panels", _playback_panel,
		lock_v=True, fixed_h=51, single_instance=True, colour=ColourRGBA(32, 32, 40, 255)),
	WidgetSpec("playback_panel_feux", N_("Playback panel: Feux"), "Panels", _playback_panel_feux,
		lock_v=True, fixed_h=FeuxBar.PANEL_H, single_instance=True,
		colour=ColourRGBA(20, 20, 22, 255)),
	WidgetSpec("top_panel", N_("Header Bar"), "Panels", _top_panel,
		lock_v=True, fixed_h=30, single_instance=True,
		colour=ColourRGBA(38, 38, 46, 255)),
]
SPEC_BY_KIND: dict[str, WidgetSpec] = {s.kind: s for s in WIDGET_SPECS}


def make_widget(kind: str) -> Widget | None:
	spec = SPEC_BY_KIND.get(kind)
	return spec.make() if spec else None


# ---------------------------------------------------------------------------
# Layout tree
# ---------------------------------------------------------------------------

class Node:
	"""Base layout node: sizing within the parent stack + computed rect."""

	def __init__(self) -> None:
		self.weight: float = 1.0
		self.lock_v: bool = False
		self.lock_h: bool = False
		self.fixed_w: int = 0
		self.fixed_h: int = 0
		self.aspect: bool = False          # keep widget content aspect on draw
		self.square: bool = False          # Square Max: take the parent-axis length that makes the slot square
		self.gutter: int = 0               # margin outside the border, px (unscaled)
		self.padding: int = 0              # inset inside the border, px (unscaled)
		self.border: bool = False
		# User-set label for this node when it is a page of a TabStack (empty
		# means the selector label is derived from the widgets it contains).
		self.tab_title: str = ""
		self.rect: tuple[float, float, float, float] = (0, 0, 0, 0)
		# The full slot allotted by the parent stack, before the gutter inset
		# (equals rect when gutter is 0). Resize boundaries and drag math use
		# this, so hot spots and behaviour don't shift when a gutter is set.
		self.slot_rect: tuple[float, float, float, float] = (0, 0, 0, 0)
		# Saved fields this version doesn't know, written back on save.
		self.extra: dict = {}

	# -- serialization --
	def _base_dict(self) -> dict:
		return {
			**self.extra,
			"weight": self.weight, "lock_v": self.lock_v, "lock_h": self.lock_h,
			"fixed_w": self.fixed_w, "fixed_h": self.fixed_h, "aspect": self.aspect,
			"square": self.square,
			"gutter": self.gutter, "padding": self.padding, "border": self.border,
			"tab_title": self.tab_title,
		}

	def _load_base(self, d: dict) -> None:
		self.weight = d.get("weight", 1.0)
		self.lock_v = d.get("lock_v", False)
		self.lock_h = d.get("lock_h", False)
		self.fixed_w = d.get("fixed_w", 0)
		self.fixed_h = d.get("fixed_h", 0)
		self.aspect = d.get("aspect", False)
		self.square = d.get("square", False)
		self.gutter = d.get("gutter", 0)
		self.padding = d.get("padding", 0)
		self.border = d.get("border", False)
		title = d.get("tab_title", "")
		self.tab_title = title if isinstance(title, str) else ""
		self.extra = {k: v for k, v in d.items() if k not in _NODE_KEYS}


class Leaf(Node):
	def __init__(self, widget: Widget | None = None) -> None:
		super().__init__()
		self.widget = widget
		if widget is not None:
			self._adopt(widget)

	def _adopt(self, widget: Widget) -> None:
		if widget.lock_v:
			self.lock_v = True
			self.fixed_h = widget.fixed_h
		if widget.lock_h:
			self.lock_h = True
			self.fixed_w = widget.fixed_w

	@property
	def kind(self) -> str | None:
		return self.widget.kind if self.widget else None

	def to_dict(self) -> dict:
		widget = self.widget
		if isinstance(widget, UnknownWidget) and widget.node is not None:
			return {**widget.node, **self._base_dict()}
		d = self._base_dict()
		d["type"] = "leaf"
		d["kind"] = self.kind
		if widget is not None:
			conf = {**(widget.extra_conf or {}), **(widget.get_config() or {})}
			if conf:
				d["conf"] = conf
		return d

	@staticmethod
	def from_dict(d: dict) -> "Leaf":
		kind = d.get("kind")
		conf = d.get("conf")
		conf = conf if isinstance(conf, dict) else None
		widget = make_widget(kind) if isinstance(kind, str) else None
		if widget is None and isinstance(kind, str) and kind:
			widget = UnknownWidget(kind, conf)
		elif widget is not None and conf:
			widget.set_config(conf)
			known = widget.get_config() or {}
			widget.extra_conf = {k: v for k, v in conf.items() if k not in known} or None
		leaf = Leaf(widget)
		leaf._load_base(d)
		return leaf

	@staticmethod
	def unknown_node(d: dict) -> "Leaf":
		"""A node of a type this version doesn't have, kept verbatim."""
		leaf = Leaf(UnknownWidget(str(d.get("type")), node=d))
		leaf._load_base(d)
		return leaf


class Stack(Node):
	def __init__(self, orient: str, children: list[Node]) -> None:
		super().__init__()
		assert orient in ("v", "h")
		self.orient = orient
		self.children = children
		# When set, the boundaries between this stack's children can be dragged
		# in view mode too (edit mode off).
		self.resizable: bool = False

	def to_dict(self) -> dict:
		d = self._base_dict()
		d["type"] = "stack"
		d["orient"] = self.orient
		d["resizable"] = self.resizable
		d["children"] = [c.to_dict() for c in self.children]
		return d

	@staticmethod
	def from_dict(d: dict) -> "Stack":
		st = Stack(d.get("orient", "v"), [node_from_dict(c) for c in d.get("children", [])])
		st._load_base(d)
		st.resizable = d.get("resizable", False)
		return st


class TabStack(Node):
	"""Pages sharing one layout slot, selected through a tab strip at the top."""

	def __init__(self, children: list[Node], active: int = 0) -> None:
		super().__init__()
		self.children = children
		self.active = active

	def active_child(self) -> Node | None:
		if not self.children:
			return None
		self.active = max(0, min(self.active, len(self.children) - 1))
		return self.children[self.active]

	def to_dict(self) -> dict:
		d = self._base_dict()
		d["type"] = "tabs"
		d["active"] = self.active
		d["children"] = [c.to_dict() for c in self.children]
		return d

	@staticmethod
	def from_dict(d: dict) -> "TabStack":
		active = d.get("active", 0)
		if not isinstance(active, int):
			active = 0
		tabs = TabStack(
			[node_from_dict(c) for c in d.get("children", [])],
			active,
		)
		tabs._load_base(d)
		tabs.active_child()  # clamp malformed/outdated persisted indexes
		return tabs


# Every saved node field this version reads; others are kept in Node.extra.
_NODE_KEYS = frozenset((
	"type", "weight", "lock_v", "lock_h", "fixed_w", "fixed_h", "aspect", "square",
	"gutter", "padding", "border", "tab_title",
	"kind", "conf", "orient", "resizable", "children", "active",
))


def node_from_dict(d: dict) -> Node:
	kind = d.get("type", "leaf")
	if kind == "stack":
		return Stack.from_dict(d)
	if kind == "tabs":
		return TabStack.from_dict(d)
	if kind == "leaf":
		return Leaf.from_dict(d)
	return Leaf.unknown_node(d)


# -- layout pass ------------------------------------------------------------

# Candy Factory (t_aero): the gap between widgets and at the window edge, in
# scaled px. CustomLayout keeps it in step with the skin; 0 when it's off.
AERO_GAP = 0.0
# ... and the gap between the outermost widgets and the window edge
AERO_EDGE = 0.0
# ... and how much taller the Header Bar's glass is than its row
AERO_TOP_EXTRA = 0.0
# ... and how much less gap (logical px) sits under a Header Bar and above a
# playback bar, as in the standard layout (their glass reads as a wider gap)
AERO_BAR_TRIM = 2
# Edges set by a first layout pass: (kind, y, x0, x1), kind "below" a Header
# Bar or "above" a playback bar
_aero_pulls: list[tuple[str, float, float, float]] = []
_aero_pass = False


def _aero_bar(node: Node) -> str | None:
	if isinstance(node, Leaf):
		if isinstance(node.widget, TopPanelWidget):
			return "top"
		if isinstance(node.widget, (PlaybackPanelWidget, PlaybackPanelFeuxWidget)):
			return "bottom"
	return None


def _aero_collect(node: Node, scale: float) -> None:
	"""After a first pass: where widgets meet a bar, one gap away."""
	kind = _aero_bar(node)
	if kind is not None:
		x, y, w, h = node.rect
		if kind == "top":
			_aero_pulls.append(("below", y + h + AERO_GAP, x, x + w))
		else:
			_aero_pulls.append(("above", y - AERO_GAP, x, x + w))
		return
	if isinstance(node, Stack):
		for child in node.children:
			_aero_collect(child, scale)


def _aero_pull(node: Node, x: float, y: float, w: float, h: float, scale: float) -> tuple[float, float, float, float]:
	"""Stretch a widget toward a bar it sits next to, closing the gap a little."""
	if _aero_bar(node) is not None:
		return x, y, w, h
	trim = round(AERO_BAR_TRIM * scale)
	for kind, edge, x0, x1 in _aero_pulls:
		if min(x + w, x1) - max(x, x0) <= 1:
			continue
		if kind == "below" and abs(y - edge) < 0.6:
			y, h = y - trim, h + trim
		elif kind == "above" and abs(y + h - edge) < 0.6:
			h += trim
	return x, y, w, h


def _gutter(node: Node, scale: float) -> float:
	"""A node's gutter in scaled px. Under Candy Factory the skin's own gaps space
	the widgets, so the default widget gutter is taken back out (a larger one
	still adds on top) and the layout matches the standard one."""
	g = node.gutter
	if AERO_GAP:
		g = max(0, g - DEFAULT_WIDGET_GUTTER)
	return g * scale


def _fixed_on(node: Node, axis: str, scale: float) -> float | None:
	# A locked widget keeps its content size; its slot grows by the gap
	gap = AERO_GAP if isinstance(node, (Leaf, TabStack)) else 0.0
	if axis == "v" and node.lock_v:
		if isinstance(node, Leaf) and isinstance(node.widget, TopPanelWidget):
			# Candy Factory's Header Bar glass is taller than its row
			gap += AERO_TOP_EXTRA
		return node.fixed_h * scale + gap
	if axis == "h" and node.lock_h:
		return node.fixed_w * scale + gap
	return None


def _min_on(node: Node, axis: str, scale: float) -> float:
	"""Smallest length (scaled px) ``node`` can be squeezed to along ``axis``
	without pushing a widget below its declared minimum: a locked node needs
	its fixed px, a widget leaf its ``min_w``/``min_h``, a stack the sum of its
	children's minimums along its own axis (the max across it). Empty cells
	collapse to nothing."""
	f = _fixed_on(node, axis, scale)
	if f is not None:
		return f
	if isinstance(node, Stack):
		if not node.children:
			return 0.0
		mins = [_min_on(c, axis, scale) for c in node.children]
		return sum(mins) if node.orient == axis else max(mins)
	if isinstance(node, TabStack):
		if not node.children:
			return TAB_BAR_HEIGHT * scale if axis == "v" else 0.0
		child_min = max(_min_on(c, axis, scale) for c in node.children)
		return child_min + (TAB_BAR_HEIGHT * scale if axis == "v" else 0.0)
	if isinstance(node, Leaf) and node.widget is not None:
		return (node.widget.min_h if axis == "v" else node.widget.min_w) * scale
	return 0.0


def _eff_edge(node: Node, side: str, scale: float) -> float:
	"""Total natural inset (scaled px) a subtree applies between its slot edge
	and its content at ``side`` ("l"/"r"/"t"/"b"): the node's own gutter plus
	whatever its edge children add inside. Along a stack's axis only the
	first/last child touches that edge; across it every child does, so take the
	minimum (a child with no gutter means content reaches that edge)."""
	g = _gutter(node, scale)
	if not isinstance(node, Stack) or not node.children:
		return g
	first = ("t" if node.orient == "v" else "l")
	last = ("b" if node.orient == "v" else "r")
	if side == first:
		return g + _eff_edge(node.children[0], side, scale)
	if side == last:
		return g + _eff_edge(node.children[-1], side, scale)
	return g + min(_eff_edge(c, side, scale) for c in node.children)


def layout(node: Node, x: float, y: float, w: float, h: float, scale: float,
		consumed: frozenset[str] = frozenset(), _top: bool = True, _in_tab: bool = False) -> None:
	"""Assign rects to ``node`` and its descendants. Locked children take fixed
	(scaled) pixels along the parent's axis; the remainder splits by weight; the
	cross axis fills. Locks only steer this distribution — they never inset or
	clamp drawing (a lock on the cross axis is applied to the ancestor whose
	parent divides that axis; see CustomLayout._lock_target). Gutter insets each child's allotted slot; where the
	subtrees on BOTH sides of an internal boundary are guttered at their facing
	edges (per _eff_edge, so this works across nesting levels — e.g. a leaf
	beside a stack of guttered leaves) they share the gutter: each side insets
	max(e1, e2) / 2, so the visible gap is the larger gutter rather than the
	sum. The shared inset is applied here in full and the edge is marked
	``consumed`` for the child's subtree, so descendants add nothing on top.
	Boundaries with a bare edge on either side, outer edges and the cross axis
	keep natural (nested) gutters.
	"""
	global _aero_pass
	if _top and AERO_GAP and not _aero_pass:
		# Two passes: the first finds the bars, the second pulls their
		# neighbours toward them
		_aero_pass = True
		try:
			_aero_pulls.clear()
			layout(node, x, y, w, h, scale, consumed)
			_aero_collect(node, scale)
			if _aero_pulls:
				layout(node, x, y, w, h, scale, consumed)
		finally:
			_aero_pulls.clear()
			_aero_pass = False
		return
	outer = (x, y, w, h)
	gap = AERO_GAP
	if gap:
		# Candy Factory: half the gap around each widget (and each tab group), so
		# neighbours sit a full gap apart, and the whole layout moved so the
		# outermost widgets sit AERO_EDGE from the window edge (this can grow
		# the layout past the window when the edge gap is under half the gap)
		half = gap / 2
		if _top:
			d = AERO_EDGE - half
			x, y, w, h = x + d, y + d, max(0.0, w - d * 2), max(0.0, h - d * 2)
		if isinstance(node, (Leaf, TabStack)) and not _in_tab:
			x, y, w, h = x + half, y + half, max(0.0, w - gap), max(0.0, h - gap)
			if _aero_pulls:
				x, y, w, h = _aero_pull(node, x, y, w, h, scale)
	node.rect = (x, y, w, h)
	node.slot_rect = outer if _top else (x, y, w, h)  # parent overwrites with the pre-gutter slot below
	if isinstance(node, TabStack):
		child = node.active_child()
		if child is not None:
			tab_h = min(h, TAB_BAR_HEIGHT * scale)
			available_h = max(0.0, h - tab_h)
			border_inset = max(1, round(scale)) if node.border else 0
			g = _gutter(child, scale)
			gx = min(g + border_inset, w / 2)
			gy = min(g + border_inset, available_h / 2)
			layout(child, x + gx, y + tab_h + gy,
				max(0.0, w - gx * 2), max(0.0, available_h - gy * 2), scale, _top=False, _in_tab=True)
			child.slot_rect = (
				x + border_inset,
				y + tab_h + border_inset,
				max(0.0, w - border_inset * 2),
				max(0.0, available_h - border_inset * 2),
			)
		return
	if not isinstance(node, Stack) or not node.children:
		return

	axis = node.orient
	total = h if axis == "v" else w
	fixed = [_fixed_on(c, axis, scale) for c in node.children]
	# Square Max children take the length that makes their slot square (the
	# stack's cross extent), capped so locked siblings keep their px and the
	# remaining flex siblings can still reach their minimum sizes. They then
	# behave like locked children for the weight split below.
	squares = [i for i, (c, f) in enumerate(zip(node.children, fixed)) if f is None and c.square]
	if squares:
		cross = w if axis == "v" else h
		others_min = sum(
			_min_on(c, axis, scale)
			for i, (c, f) in enumerate(zip(node.children, fixed))
			if f is None and i not in squares)
		cap = max(0.0, total - sum(f for f in fixed if f is not None) - others_min)
		grant = max(0.0, min(cross, cap / len(squares)))
		for i in squares:
			fixed[i] = grant
	locked_total = sum(f for f in fixed if f is not None)
	flex = [c for c, f in zip(node.children, fixed) if f is None]
	weight_total = sum(c.weight for c in flex) or 1.0
	available = max(0.0, total - locked_total)

	lead_side, trail_side = ("t", "b") if axis == "v" else ("l", "r")
	cross_sides = ("l", "r") if axis == "v" else ("t", "b")
	n = len(node.children)
	gutters = [_gutter(c, scale) for c in node.children]
	# Per-child axis insets: the child's own gutter by default (its descendants
	# nest inside naturally), overridden at shared boundaries and consumed edges.
	lead = list(gutters)
	trail = list(gutters)
	child_consumed: list[set[str]] = [set() for _ in range(n)]

	# This node's consumed edges pass through to the children touching them.
	if lead_side in consumed:
		lead[0] = 0.0
		child_consumed[0].add(lead_side)
	if trail_side in consumed:
		trail[-1] = 0.0
		child_consumed[-1].add(trail_side)

	for i in range(n - 1):
		e_a = _eff_edge(node.children[i], trail_side, scale)
		e_b = _eff_edge(node.children[i + 1], lead_side, scale)
		if e_a > 0 and e_b > 0:
			shared = max(e_a, e_b) / 2
			trail[i] = shared
			lead[i + 1] = shared
			child_consumed[i].add(trail_side)
			child_consumed[i + 1].add(lead_side)

	cursor = y if axis == "v" else x
	for i, (child, f) in enumerate(zip(node.children, fixed)):
		length = f if f is not None else available * (child.weight / weight_total)
		g = gutters[i]
		# Cross-axis insets: the child's own gutter, unless this node's edge
		# there was consumed by a shared boundary in the grandparent.
		c0 = 0.0 if cross_sides[0] in consumed else g
		c1 = 0.0 if cross_sides[1] in consumed else g
		for side in cross_sides:
			if side in consumed:
				child_consumed[i].add(side)
		if axis == "v":
			cx, cy = x + c0, cursor + lead[i]
			cw, ch = max(0.0, w - c0 - c1), max(0.0, length - lead[i] - trail[i])
		else:
			cx, cy = cursor + lead[i], y + c0
			cw, ch = max(0.0, length - lead[i] - trail[i]), max(0.0, h - c0 - c1)
		# The child's rect already accounts for its gutter inset; descendants and
		# draw use it directly (no double inset).
		layout(child, cx, cy, cw, ch, scale, frozenset(child_consumed[i]), _top=False, _in_tab=_in_tab)
		child.slot_rect = (x, cursor, w, length) if axis == "v" else (cursor, y, length, h)
		cursor += length


def content_rect(leaf: Leaf, scale: float) -> tuple[float, float, float, float]:
	"""Drawable rect of a leaf. The gutter inset is already baked into
	``leaf.rect`` by the layout pass, so this is just the rect."""
	return leaf.rect


def iter_leaves(node: Node):
	if isinstance(node, (Stack, TabStack)):
		for c in node.children:
			yield from iter_leaves(c)
	else:
		yield node


def iter_visible_leaves(node: Node):
	"""Yield leaves on the selected page of every tab container."""
	if isinstance(node, Stack):
		for c in node.children:
			yield from iter_visible_leaves(c)
	elif isinstance(node, TabStack):
		child = node.active_child()
		if child is not None:
			yield from iter_visible_leaves(child)
	else:
		yield node


def cell_at(node: Node, px: float, py: float) -> Node | None:
	"""The cell under the point for edit-mode targeting. Descends through each
	child's full slot (gutter included), so a point in the gap between two
	cells resolves to the nearer cell instead of the stack that contains both.
	Only space no child owns (e.g. the leftover of a fully locked row) still
	resolves to the stack. A tabbed switcher's selector strip resolves to its
	active page."""
	x, y, w, h = node.rect
	if not (x <= px < x + w and y <= py < y + h):
		return None
	return _cell_in(node, px, py)


def _cell_in(node: Node, px: float, py: float) -> Node:
	if isinstance(node, Stack):
		for c in node.children:
			sx, sy, sw, sh = c.slot_rect
			if sx <= px < sx + sw and sy <= py < sy + sh:
				return _cell_in(c, px, py)
		return node
	if isinstance(node, TabStack):
		child = node.active_child()
		if child is None:
			return node
		sx, sy, sw, sh = child.slot_rect
		if sx <= px < sx + sw and sy <= py < sy + sh:
			return _cell_in(child, px, py)
		return child
	return node


def clone_tree(node: Node, mapping: dict[Node, Node]) -> Node:
	"""Structural copy of a layout tree that shares the widget objects (no
	widget is constructed). ``mapping`` receives original -> copy."""
	if isinstance(node, Stack):
		copy: Node = Stack(node.orient, [clone_tree(c, mapping) for c in node.children])
		copy.resizable = node.resizable
	elif isinstance(node, TabStack):
		copy = TabStack([clone_tree(c, mapping) for c in node.children], node.active)
	else:
		copy = Leaf(None)
		copy.widget = node.widget
	copy._load_base(node._base_dict())
	mapping[node] = copy
	return copy


def tree_signature(node: Node) -> tuple:
	"""What a layout looks like, for telling whether an edit changes anything."""
	base = (type(node).__name__, round(node.weight, 6), node.lock_v, node.lock_h,
		node.fixed_w, node.fixed_h, node.square)
	if isinstance(node, Stack):
		return (*base, node.orient, tuple(tree_signature(c) for c in node.children))
	if isinstance(node, TabStack):
		return (*base, node.active, tuple(tree_signature(c) for c in node.children))
	return (*base, id(node.widget))


def ancestors(root: Node, target: Node) -> list[Stack | TabStack]:
	"""Containers from the root down to ``target``'s immediate parent."""
	chain: list[Stack | TabStack] = []
	node = target
	while True:
		parent = find_parent(root, node)
		if parent is None:
			break
		chain.append(parent)
		node = parent
	chain.reverse()
	return chain


def find_parent(root: Node, target: Node) -> Stack | TabStack | None:
	if isinstance(root, (Stack, TabStack)):
		for c in root.children:
			if c is target:
				return root
			found = find_parent(c, target)
			if found is not None:
				return found
	return None


def count_kind(root: Node, kind: str) -> int:
	return sum(1 for leaf in iter_leaves(root) if isinstance(leaf, Leaf) and leaf.kind == kind)


def count_visible_kind(root: Node, kind: str) -> int:
	return sum(1 for leaf in iter_visible_leaves(root) if isinstance(leaf, Leaf) and leaf.kind == kind)




# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

# Upper clamp (unscaled px) for the gutter / padding incrementor steppers.
CL_INSET_MAX = 64
# Half-width (unscaled px) of the grab band around a stack boundary for resize
# dragging. One constant so the drag hit-test, the hover fields and the resize
# cursor stay aligned — a mismatch makes the cursor stick or show where a drag
# can't start.
BOUNDARY_GRAB = 5
# Widest an edge drop band may get (unscaled px); see _drop_zone.
DROP_EDGE_MAX = 80
# Height of a tabbed switcher's selector strip (unscaled px).
TAB_BAR_HEIGHT = 24
# Space between adjacent selectors (unscaled px).
TAB_GAP = 3
# Defaults applied to a segment when a widget is first added to it (Add menu
# and template leaves). Replacing an existing widget keeps the segment's
# configured gutter/border.
DEFAULT_WIDGET_GUTTER = 3
DEFAULT_WIDGET_BORDER = True
# Shared by ordinary widget segments and tab-switcher chrome.
SEGMENT_BORDER_COLOUR = ColourRGBA(60, 60, 68, 255)
# Edit overlay colours: the focused cell's parent stack and its members, a
# drop / insert / split location, the node a menu item would change, and a
# node a menu item would delete.
STACK_COLOUR = ColourRGBA(85, 205, 235, 220)
DROP_COLOUR = ColourRGBA(120, 200, 255, 235)
AFFECTED_COLOUR = ColourRGBA(255, 170, 70, 230)
DANGER_COLOUR = ColourRGBA(235, 85, 85, 235)
TAG_BACKGROUND = ColourRGBA(8, 8, 8, 255)
# Separators the edit hint strip wraps its rows at when the window is narrow.
HINT_SEP = "   ·   "
CRUMB_SEP = "  ›  "
HINT_BACKGROUND = ColourRGBA(16, 16, 20, 255)
STACK_COUNTS = [2, 3, 4, 5]
TEMPLATES = ["Blank", "Volcano", "Tracks + Gallery (Compact)"]
# The standard (non-custom) layouts, in their default order. They share a
# single user-orderable sequence with the custom slots (see layout_items()):
# the layout menu, the settings card and layout cycling all read that order.
# Keys are ViewBox method names; t_main maps them to labels and icons. Unlike
# custom slots these can be reordered but never deleted.
PRESET_LAYOUTS = ("side_normal", "side_reversed", "gallery1", "tracks", "lyrics", "radio")

# Layout files: one self-contained JSON file per custom layout.
LAYOUTS_DIR = "layouts"
LAYOUT_EXT = ".tlayout"
LAYOUT_ORDER_FILE = "order.json"
LAYOUT_FORMAT = "tauon-layout"
LAYOUT_VERSION = 1

_BAD_FILENAME_CHARS = frozenset('<>:"/\\|?*')
_WINDOWS_RESERVED = frozenset(
	["CON", "PRN", "AUX", "NUL"] + [f"COM{i}" for i in range(1, 10)] + [f"LPT{i}" for i in range(1, 10)])
_COPY_SUFFIX = re.compile(r" \(\d+\)$")


def layout_file_stem(name: str) -> str:
	"""A file name (without extension) for a layout name that is valid on
	every platform, so layout files can be shared."""
	stem = "".join("_" if c in _BAD_FILENAME_CHARS or ord(c) < 32 else c for c in name)
	stem = stem.strip().lstrip(".")[:100].rstrip(" .")
	if not stem:
		stem = "Layout"
	if stem.split(".")[0].upper() in _WINDOWS_RESERVED:
		stem += "_"
	return stem


def _strip_copy_suffix(stem: str) -> str:
	""""Name (2)" -> "Name" (the suffix added to keep file names unique)."""
	return _COPY_SUFFIX.sub("", stem)



class CustomLayout:
	"""Owns the custom layout trees and drives them. Active only while
	``gui.custom_mode`` is set; edits only while ``gui.custom_edit`` is set.
	"""

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.gui = tauon.gui
		self.ddt = tauon.ddt
		self.renderer = tauon.renderer
		# Custom layout slots: a dynamic list (create/delete via the edit
		# context menu, always at least one). Each slot has an optional
		# user-visible name (None = derived: "Empty Slot" for empty/Blank
		# slots, see slot_title()). load_slots() replaces these lists.
		self.slots: list[Node | None] = [None]
		self.slot_names: list[str | None] = [None]
		self.active_slot = 0
		self._pending_gallery_locates: SimpleQueue[tuple[Node, int, bool, bool]] = SimpleQueue()
		# The unified layout order shared by the standard layouts and the custom
		# slots: a permutation of PRESET_LAYOUTS plus one "slot:<index>" key per
		# slot (see layout_items()). Kept normalised, persisted alongside the
		# slots.
		self.layout_order: list[str] = []
		self._loaded = False
		# Guards save_slots(): only True after load_slots() succeeded (or seeded
		# a first run). While False, saving would serialise the placeholder
		# defaults above and destroy the user's file — e.g. exiting the app from
		# mini mode with custom_mode restored from state.p but never rendered.
		self._save_ok = False

		# Per-slot columns header-bar config: each slot remembers its own
		# gui.pl_st (columns) / set_bar / set_mode / pl_st_left. The preset's
		# columns are stashed in _preset_columns while a slot is active so
		# exiting custom mode restores them. _columns_owner tracks whose config
		# gui currently holds (None = preset, else a slot index). Persisted in
		# the slot's layout file, not the global state.p.
		self.slot_columns: list[dict | None] = [None]
		# Layout files this session owns, casefolded stem -> (stem, contents
		# last read or written); unchanged files aren't rewritten on save.
		self._written: dict[str, tuple[str, str]] = {}
		self._order_written: str | None = None
		self._preset_columns: dict | None = None
		self._columns_owner: int | None = None

		# edit-mode transient state
		self.menu_target: Node | None = None
		self.drag: dict | None = None          # {stack, index, axis} — edge resize
		self.widget_drag: Node | None = None   # leaf being dragged to swap
		# View-mode input handed from handle_input() to render(): the real mouse
		# state, stashed while the underlying UI is neutralised, then restored so
		# the custom widgets receive it during their own render.
		self._held_mouse: tuple | None = None
		# Real held-button state during a view-mode boundary drag (the stash above
		# gets a neutralised copy so widgets don't react); re-applied after render.
		self._drag_held_down: bool = False
		# Dedicated scratch texture for offscreen widget compositing, kept separate
		# from gui.tracklist_texture so the Tracklist widget can keep caching into
		# that. Created lazily and recreated if the max window texture size grows.
		self._scratch = None
		self._scratch_size = 0
		# Native context menu (a t_main Menu instance), built by
		# build_custom_layout_menu() in t_main and assigned here. The engine only
		# activates it and exposes callbacks; all drawing is the native system's.
		self.menu = None
		# Where the Header Bar widget painted on the last render (None when the
		# layout has none). Cached because the window hit-test callback reads it
		# from SDL's callback, off the main loop — it must not walk the layout
		# tree while an edit is mutating it.
		self._header_rect: tuple[float, float, float, float] | None = None
		# Right-click menu for a tab-switcher selector (also built in t_main),
		# with the (TabStack, index) it was opened on.
		self.tab_menu = None
		self.tab_menu_target: tuple["TabStack", int] | None = None
		# Edit-menu items whose target isn't simply the right-clicked cell, keyed
		# by MenuItem: each returns (style, node, extra) for the overlay to
		# highlight while the item is hovered (see _draw_menu_preview).
		self.menu_previews: dict[object, Callable[[], tuple[str, Node | None, object] | None]] = {}

	# -- templates / defaults -----------------------------------------------

	def _empty(self) -> Leaf:
		return Leaf(None)

	def _leaf(self, kind: str) -> Leaf:
		leaf = Leaf(make_widget(kind))
		spec = SPEC_BY_KIND.get(kind)
		# Fixed-size (locked-axis) widgets like the Top / Playback panels don't
		# get the default gutter.
		if spec is None or spec.lock_v or spec.lock_h:
			leaf.gutter = 0
		else:
			leaf.gutter = DEFAULT_WIDGET_GUTTER
		leaf.border = DEFAULT_WIDGET_BORDER
		return leaf

	def template(self, name: str) -> Node:
		if name == "Volcano":
			return self._template_volcano()
		if name == "Tracks + Gallery (Compact)":
			return self._template_tracks_gallery_compact()
		return self._template_blank()

	def _bars(self, body: Node) -> Stack:
		"""Wrap a body in the standard top / bottom bars (borderless, gutterless)."""
		top = self._leaf("top_panel")
		top.gutter = 0
		top.border = False
		bottom = self._leaf("playback_panel")
		bottom.gutter = 0
		bottom.border = False
		return Stack("v", [top, body, bottom])

	def _template_blank(self) -> Node:
		# "Blank": top bar / empty scalable middle / bottom bar.
		body = self._empty()
		body.weight = 1.0
		return self._bars(body)

	def _template_volcano(self) -> Node:
		# "Volcano": tracklist over a fixed-height spectrogram strip on the
		# left, a fixed-width art-over-details column on the right.
		tracks = self._leaf("tracklist")
		tracks.weight = 1.76
		spectro = self._leaf("vis_spectrogram")
		spectro.weight = 0.24
		spectro.lock_v = True
		spectro.fixed_h = 61
		left = Stack("v", [tracks, spectro])
		left.weight = 1.38
		art = self._leaf("art")
		details = self._leaf("details")
		right = Stack("v", [art, details])
		right.weight = 0.62
		right.lock_h = True
		right.fixed_w = 285
		body = Stack("h", [left, right])
		body.weight = 1.0
		return self._bars(body)

	def _template_tracks_gallery_compact(self) -> Node:
		# "Tracks + Gallery (Compact)": a resizable split of the tracklist
		# beside a compact gallery (3 albums per row).
		tracks = self._leaf("tracklist")
		tracks.weight = 0.81
		gallery = self._leaf("gallery_grid")
		gallery.weight = 1.19
		if gallery.widget is not None:
			gallery.widget.set_config({"per_row": 3, "spacing": 4, "v_spacing": 4, "titles": True})
		body = Stack("h", [tracks, gallery])
		body.weight = 1.0
		body.resizable = True
		return self._bars(body)

	def ensure_loaded(self) -> None:
		"""Load the slot lists from disk if they haven't been yet (the settings
		card reads and edits them without entering custom mode)."""
		if not self._loaded:
			self.load_slots()

	def ensure_slot(self) -> Node:
		if not self._loaded:
			self.load_slots()
		if self.slots[self.active_slot] is None:
			# An empty slot materialises as the Blank template (bars + empty
			# scalable middle) — that's what "Empty Slot" means.
			self.slots[self.active_slot] = self.template("Blank")
		return self.slots[self.active_slot]

	# -- slot names ------------------------------------------------------------

	@staticmethod
	def _is_blank_tree(root: Node | None) -> bool:
		"""True when the tree has no content widgets (only the top/playback bars
		and empty cells) — i.e. it is the Blank template or equivalent."""
		if root is None:
			return True

		def walk(n: Node) -> bool:
			if isinstance(n, (Stack, TabStack)):
				return all(walk(c) for c in n.children)
			if isinstance(n, Leaf) and n.widget is not None:
				return n.widget.kind in ("top_panel", "playback_panel")
			return True
		return walk(root)

	def slot_title(self, slot: int) -> str:
		"""The user-visible name of a slot, shown in the corner layout menu.
		Renaming or loading a template sets an explicit name; unnamed slots
		derive one: "Empty Slot" when empty/Blank, else a generic label."""
		if not 0 <= slot < len(self.slots):
			return _("Empty Slot")
		name = self.slot_names[slot]
		if name:
			return name
		if self._is_blank_tree(self.slots[slot]):
			return _("Empty Slot")
		return _("Custom Layout")

	# -- unified layout order --------------------------------------------------

	def _normalise_order(self) -> None:
		"""Keep ``layout_order`` a permutation of the presets plus every slot:
		drop unknown or duplicated keys and append whatever is missing (new
		slots, presets added in a later version, a hand-edited file)."""
		valid = [*PRESET_LAYOUTS, *(f"slot:{i}" for i in range(len(self.slots)))]
		seen: set[str] = set()
		order = []
		for key in self.layout_order:
			if key in valid and key not in seen:
				seen.add(key)
				order.append(key)
		order.extend(key for key in valid if key not in seen)
		self.layout_order = order

	def layout_items(self) -> list[tuple[str, str | int]]:
		"""Every layout in user order as ``("preset", key)`` / ``("slot", index)``."""
		self.ensure_loaded()
		self._normalise_order()
		return [
			("slot", int(key[5:])) if key.startswith("slot:") else ("preset", key)
			for key in self.layout_order
		]

	def move_layout(self, pos: int, delta: int) -> None:
		"""Swap the layout at position ``pos`` in the unified order with a
		neighbour (reorders the layout menu and the cycle order)."""
		self.ensure_loaded()
		self._normalise_order()
		j = pos + delta
		if pos == j or not (0 <= pos < len(self.layout_order) and 0 <= j < len(self.layout_order)):
			return
		self.layout_order[pos], self.layout_order[j] = self.layout_order[j], self.layout_order[pos]
		self.save_slots()
		self._refresh_layout_menu()

	def _order_forget_slot(self, i: int) -> None:
		"""Drop slot ``i`` from the order and renumber the slots above it."""
		order = []
		for key in self.layout_order:
			if not key.startswith("slot:"):
				order.append(key)
				continue
			n = int(key[5:])
			if n == i:
				continue
			order.append(f"slot:{n - 1}" if n > i else key)
		self.layout_order = order

	def _refresh_layout_menu(self) -> None:
		"""Rebuild the corner layout menu's slot entries (names/count changed).
		The rebuild function is installed by t_main's menu construction; absent
		in headless tests."""
		cb = getattr(self.tauon, "rebuild_layout_menu", None)
		if callable(cb):
			cb()

	# -- persistence ---------------------------------------------------------
	#
	# Each slot is its own self-contained, shareable file in
	# <user data>/layouts/<name>.tlayout. App state that isn't part of any one
	# layout (the shared preset/slot order and the active slot) lives in
	# layouts/order.json, which refers to layouts by file stem. Files that fail
	# to parse are left untouched and their names are never reused.

	def _legacy_path(self) -> Path:
		return self.tauon.user_directory / "custom_layouts.json"

	def layouts_dir(self) -> Path:
		return self.tauon.user_directory / LAYOUTS_DIR

	def _derived_title(self, tree: Node | None) -> str:
		return _("Empty Slot") if self._is_blank_tree(tree) else _("Custom Layout")

	def load_slots(self) -> None:
		self._loaded = True
		self._written = {}
		self._order_written = None
		try:
			folder = self.layouts_dir()
			if folder.is_dir():
				self._load_folder(folder)
			else:
				# First run of folder storage: migrate the old single-file store
				# if there is one, else seed the built-in layouts.
				legacy = self._legacy_path()
				if legacy.is_file():
					self._load_legacy(legacy)
					logging.info("Migrating custom layouts to %s", folder)
				else:
					self._seed_defaults()
				self._normalise_order()
				# Build the folder aside and move it into place, so a failed
				# write can't leave a partial folder that hides the old file.
				partial = folder.with_name(folder.name + ".partial")
				shutil.rmtree(partial, ignore_errors=True)
				self._write_files(partial)
				os.replace(partial, folder)
			self._normalise_order()
			self._save_ok = True
		except Exception:
			# _save_ok stays False: the store may hold layouts we couldn't read,
			# so refuse to overwrite it for the rest of the session.
			logging.exception("Failed to load custom layouts")
		self._refresh_layout_menu()

	def _seed_defaults(self) -> None:
		self.slots = [
			self.template("Volcano"),
			self.template("Tracks + Gallery (Compact)"),
			None,
		]
		self.slot_names = ["Volcano", "Tracks + Gallery (Compact)", None]
		self.slot_columns = [None, None, None]
		self.active_slot = 0
		self.layout_order = []

	def _load_legacy(self, path: Path) -> None:
		"""Read the pre-folder custom_layouts.json (slots keyed "0".."n-1")."""
		data = json.loads(path.read_text(encoding="utf-8"))
		slots: list[Node | None] = []
		i = 0
		while str(i) in data:
			d = data[str(i)]
			slots.append(node_from_dict(d) if d else None)
			i += 1
		if not slots:
			slots = [None]
		self.slots = slots
		names = data.get("names")
		self.slot_names = [
			(names.get(str(i)) if isinstance(names, dict) else None) or None
			for i in range(len(slots))
		]
		a = data.get("active")
		self.active_slot = a if isinstance(a, int) and 0 <= a < len(slots) else 0
		cols = data.get("columns")
		self.slot_columns = [
			(cols.get(str(i)) if isinstance(cols, dict) else None) for i in range(len(slots))
		]
		self.slot_columns = [c if isinstance(c, dict) else None for c in self.slot_columns]
		order = data.get("order")
		self.layout_order = [str(k) for k in order] if isinstance(order, list) else []

	def _load_folder(self, folder: Path) -> None:
		state: dict = {}
		try:
			raw = json.loads((folder / LAYOUT_ORDER_FILE).read_text(encoding="utf-8"))
			if isinstance(raw, dict):
				state = raw
		except FileNotFoundError:
			pass
		except Exception:
			logging.exception("Ignoring unreadable layout order file")

		loaded: dict[str, tuple[Node | None, str | None, dict | None]] = {}
		for path in sorted(folder.glob("*" + LAYOUT_EXT), key=lambda p: p.name.casefold()):
			if path.name.startswith(".") or not path.is_file():
				continue
			stem = path.name[: -len(LAYOUT_EXT)]
			try:
				text = path.read_text(encoding="utf-8")
				tree, name, cols = self._parse_layout_file(text, stem)
			except Exception:
				logging.exception("Skipping unreadable layout file %s", path.name)
				continue
			loaded[stem] = (tree, name, cols)
			self._written[stem.casefold()] = (stem, text)

		# Slot order: as listed in order.json, then any other files by name.
		order = state.get("order")
		order = [str(k) for k in order] if isinstance(order, list) else []
		stems = [k[len("layout:"):] for k in order if k.startswith("layout:")]
		stems = [s for s in dict.fromkeys(stems) if s in loaded]
		stems += [s for s in loaded if s not in stems]

		if stems:
			self.slots = [loaded[s][0] for s in stems]
			self.slot_names = [loaded[s][1] for s in stems]
			self.slot_columns = [loaded[s][2] for s in stems]
		else:
			self.slots, self.slot_names, self.slot_columns = [None], [None], [None]
		index = {s: i for i, s in enumerate(stems)}
		self.layout_order = []
		for k in order:
			if k.startswith("layout:"):
				if k[len("layout:"):] in index:
					self.layout_order.append(f"slot:{index[k[len('layout:'):]]}")
			else:
				self.layout_order.append(k)
		active = state.get("active")
		self.active_slot = index.get(active, 0) if isinstance(active, str) else 0

	def _parse_layout_file(self, text: str, stem: str) -> tuple[Node | None, str | None, dict | None]:
		data = json.loads(text)
		if not isinstance(data, dict) or data.get("format") != LAYOUT_FORMAT:
			raise ValueError("not a Tauon layout file")
		version = data.get("version")
		if not isinstance(version, int) or version > LAYOUT_VERSION:
			raise ValueError(f"unsupported layout version {version!r}")
		tree = data.get("tree")
		tree = node_from_dict(tree) if isinstance(tree, dict) else None
		cols = data.get("columns")
		cols = cols if isinstance(cols, dict) else None
		name = data.get("name")
		name = name.strip() if isinstance(name, str) and name.strip() else None
		# The file name wins when the file was renamed by hand; the stored
		# name keeps characters a file name can't hold.
		base = _strip_copy_suffix(stem).casefold()
		if name is not None:
			if layout_file_stem(name).casefold() != base:
				name = stem
		elif layout_file_stem(self._derived_title(tree)).casefold() != base:
			name = stem
		return tree, name, cols

	def _layout_file_text(self, i: int) -> str:
		tree = self.slots[i]
		return json.dumps({
			"format": LAYOUT_FORMAT,
			"version": LAYOUT_VERSION,
			"name": self.slot_names[i],
			"tree": tree.to_dict() if tree else None,
			"columns": self.slot_columns[i],
		}, indent=1)

	def _slot_stems(self, folder: Path) -> list[str]:
		"""Unique file stem per slot, from its title. Avoids names already used
		by files this session doesn't own (unreadable or added externally)."""
		taken: set[str] = set()
		stems = []
		for i in range(len(self.slots)):
			base = layout_file_stem(self.slot_title(i))
			stem, n = base, 1
			while True:
				key = stem.casefold()
				foreign = key not in self._written and (folder / (stem + LAYOUT_EXT)).exists()
				if key not in taken and not foreign:
					break
				n += 1
				stem = f"{base} ({n})"
			taken.add(key)
			stems.append(stem)
		return stems

	def save_slots(self) -> None:
		if not self._save_ok:
			logging.warning("Refusing to save custom layouts: the store was never successfully loaded")
			return
		try:
			# Capture the live columns into the active slot so edits made via the
			# header bar (resize/reorder/hide) are persisted.
			if self._columns_owner is not None and 0 <= self._columns_owner < len(self.slot_columns):
				self.slot_columns[self._columns_owner] = self._capture_columns()
			self._write_files(self.layouts_dir())
		except Exception:
			logging.exception("Failed to save custom layouts")

	def _write_files(self, folder: Path) -> None:
		"""Write changed layout files and the order file into ``folder``, and
		remove files of deleted or renamed slots."""
		folder.mkdir(parents=True, exist_ok=True)
		stems = self._slot_stems(folder)
		keys = {s.casefold() for s in stems}

		# Drop files of deleted or renamed slots (a case-only rename keeps its
		# key and is handled below).
		for key, (old, _text) in list(self._written.items()):
			if key not in keys:
				with suppress(FileNotFoundError):
					(folder / (old + LAYOUT_EXT)).unlink()
				del self._written[key]

		for i, stem in enumerate(stems):
			text = self._layout_file_text(i)
			prev = self._written.get(stem.casefold())
			if prev == (stem, text):
				continue
			if prev is not None and prev[0] != stem:
				with suppress(FileNotFoundError):
					(folder / (prev[0] + LAYOUT_EXT)).unlink()
			with atomic_save(folder / (stem + LAYOUT_EXT), "w") as file:
				file.write(text)
			self._written[stem.casefold()] = (stem, text)

		self._normalise_order()
		order = [
			f"layout:{stems[int(k[5:])]}" if k.startswith("slot:") else k
			for k in self.layout_order
		]
		text = json.dumps({"order": order, "active": stems[self.active_slot]}, indent=1)
		if text != self._order_written:
			with atomic_save(folder / LAYOUT_ORDER_FILE, "w") as file:
				file.write(text)
			self._order_written = text

	# -- per-slot columns config --------------------------------------------

	@staticmethod
	def _copy_columns(cfg: dict) -> dict:
		return {
			"pl_st": [list(c) for c in cfg["pl_st"]],
			"set_bar": bool(cfg["set_bar"]),
			"set_mode": bool(cfg["set_mode"]),
			"pl_st_left": cfg["pl_st_left"],
		}

	def _capture_columns(self) -> dict:
		"""Snapshot the live columns header-bar config off gui."""
		gui = self.gui
		return {
			"pl_st": [list(c) for c in gui.pl_st],
			"set_bar": bool(gui.set_bar),
			"set_mode": bool(gui.set_mode),
			"pl_st_left": gui.pl_st_left,
		}

	def _apply_columns(self, cfg: dict) -> None:
		"""Push a columns config onto gui and repaint the tracklist/layout."""
		gui = self.gui
		gui.pl_st = [list(c) for c in cfg["pl_st"]]
		gui.set_bar = bool(cfg.get("set_bar", True))
		gui.set_mode = bool(cfg.get("set_mode", False))
		gui.pl_st_left = cfg.get("pl_st_left", 16)
		gui.request_tracklist_redraw()
		gui.update_layout = True
		gui.request_frame()

	def _activate_columns(self, owner: int | None) -> None:
		"""Swap the global columns config between the preset (owner=None) and a
		custom slot (owner=slot index): save the outgoing owner's live config,
		then load the incoming one. A slot with no saved config yet is seeded
		from the preset columns."""
		if owner == self._columns_owner:
			return
		cur = self._capture_columns()
		if self._columns_owner is None:
			self._preset_columns = cur
		else:
			self.slot_columns[self._columns_owner] = cur
		if owner is None:
			cfg = self._preset_columns
		else:
			cfg = self.slot_columns[owner]
			if cfg is None:
				cfg = self._copy_columns(self._preset_columns or cur)
				self.slot_columns[owner] = cfg
		if cfg is not None:
			self._apply_columns(cfg)
		self._columns_owner = owner

	def preset_columns_snapshot(self) -> dict:
		"""The columns config that state.p should persist as the PRESET one —
		the backup while a slot is active, else the live gui config. Keeps a
		custom slot's columns from leaking into the global (preset) save."""
		if self.gui.custom_mode and self._preset_columns is not None:
			return self._preset_columns
		return self._capture_columns()

	# -- entry / exit --------------------------------------------------------

	def enter(self, slot: int | None = None) -> None:
		"""Enter a custom layout slot, in view mode. slot=None re-enters the
		last-active slot (restored from disk on first load)."""
		if self.gui.radio_view:
			# Leave radio view like any other layout pick would — a lingering
			# radio_view flag leaks into custom mode (the main menu's "New
			# Playlist" entry turns into "New Radio List" and creates radio
			# playlists, the Header Bar tab strip shows radio lists).
			self.tauon.exit_combo(restore=True)
		# Load before setting the slot — load_slots restores the last-active
		# slot index, which would clobber an explicit pick made afterwards.
		if not self._loaded:
			self.load_slots()
		if slot is not None:
			self.active_slot = max(0, min(slot, len(self.slots) - 1))
		self.gui.custom_mode = True
		self.gui.custom_edit = False
		self._close_menu()
		self.ensure_slot()
		# Swap in this slot's own columns header-bar config (backing up the
		# preset columns on the first entry from a non-custom view).
		self._activate_columns(self.active_slot)
		self.save_slots()  # persist the active slot + its columns
		# Recompute panel geometry immediately (as exit_mode does). Without this
		# the switch only partially applies and needs a click/scroll to finish —
		# update_layout_do() runs at the top of the next frame from this flag.
		self.gui.request_tracklist_redraw()
		self.gui.update_layout = True
		self.gui.request_frame()

	def exit_mode(self) -> None:
		# Save the active slot's columns and restore the preset columns before
		# leaving, then persist so the slot config survives.
		self._activate_columns(None)
		self.save_slots()
		self.gui.custom_mode = False
		self.gui.custom_edit = False
		self.gui.milkdrop_in_widget = False  # hand the visualisers back to the presets
		self.gui.vis4_in_widget = False
		self.gui.draw_vis4_top = False
		self.gui.vis4_clip = None
		self.gui.spectrogram_in_widget = False
		self.gui.top_panel_in_widget = True  # the standard layout always has one
		self._header_rect = None
		self._close_menu()
		# Force a full preset playlist render so it repaints at full size and
		# clears the Tracklist widget's clip rect (else cache_render would keep
		# copying only the old segment).
		self.gui.request_tracklist_redraw()
		self.gui.update_layout = True
		self.gui.request_frame()

	def toggle_edit(self) -> None:
		self.gui.custom_edit = not self.gui.custom_edit
		self._close_menu()
		self.gui.request_frame()

	# -- tree actions (pure; unit-tested) -----------------------------------

	def act_add_stack(self, target: Node, orient: str, count: int) -> None:
		"""Split a cell into ``count`` rows or columns. The cell's current
		content (widget, or a whole subtree) is kept as the first one."""
		root = self.ensure_slot()
		empties: list[Node] = [self._empty() for _ in range(max(1, count - 1))]
		self._wrap(root, target, orient, [target, *empties])
		self.save_slots()

	@staticmethod
	def _flexible_on(node: Node, axis: str) -> bool:
		return _fixed_on(node, axis, 1.0) is None and not node.square

	def _wrap(self, root: Node, target: Node, orient: str, children: list[Node]) -> Stack:
		"""Replace ``target`` with a new ``orient`` stack holding ``children``
		(which include ``target``). The new stack takes over the target's place
		in its parent: its weight, and — when the parent divides the other axis,
		so the size is unaffected by the split — its pixel lock and Square Max.
		Splitting a fixed-height bar into columns keeps the bar's height; a
		same-axis split starts flexible so the new cells have room."""
		parent = find_parent(root, target)
		wrapper = Stack(orient, [])
		wrapper.weight = target.weight
		if isinstance(parent, Stack) and parent.orient != orient:
			if parent.orient == "v":
				wrapper.lock_v, wrapper.fixed_h = target.lock_v, target.fixed_h
			else:
				wrapper.lock_h, wrapper.fixed_w = target.lock_h, target.fixed_w
			wrapper.square, target.square = target.square, False
		# A tab page's label belongs to the page, which is now the wrapper.
		wrapper.tab_title, target.tab_title = target.tab_title, ""
		for c in children:
			c.weight = 1.0
		wrapper.children = children
		if parent is None:
			self.slots[self.active_slot] = wrapper
		else:
			parent.children[parent.children.index(target)] = wrapper
		return wrapper

	def _insert_beside(self, root: Node, target: Node, side: str, new: Node) -> None:
		"""Place ``new`` on ``side`` ("l"/"r"/"t"/"b") of ``target``. When the
		target's stack already runs along that axis the new cell joins it as one
		more member with the average flexible share, so its space comes from
		every flexible member in proportion rather than from the target alone
		(which would look like the target had been split). Otherwise the target
		is wrapped in a new stack. Existing nodes are only mutated by the wrap."""
		orient = "h" if side in ("l", "r") else "v"
		after = side in ("r", "b")
		parent = find_parent(root, target)
		if self._joins_stack(parent, orient):
			flex = [c for c in parent.children if self._flexible_on(c, orient)]
			new.weight = sum(c.weight for c in flex) / len(flex) if flex else 1.0
			i = parent.children.index(target)
			parent.children.insert(i + 1 if after else i, new)
			return
		self._wrap(root, target, orient, [target, new] if after else [new, target])

	@staticmethod
	def _joins_stack(parent: Node | None, orient: str) -> bool:
		"""Whether an insert along ``orient`` adds a member to ``parent``."""
		return isinstance(parent, Stack) and parent.orient == orient

	def _insert_preview(self, root: Node, target: Node, side: str) -> tuple[tuple, list[tuple]]:
		"""Where act_insert_cell would put the new cell, and where the cells it
		takes space from would end up. A new member of the target's stack is
		measured by laying out with a temporary empty cell in place; a wrap
		splits the target's slot between the two."""
		orient = "h" if side in ("l", "r") else "v"
		parent = find_parent(root, target)
		if self._joins_stack(parent, orient):
			probe = self._empty()
			self._insert_beside(root, target, side, probe)
			x, y, w, h = root.slot_rect
			try:
				layout(root, x, y, w, h, self.gui.scale)
				return probe.slot_rect, [c.slot_rect for c in parent.children if c is not probe]
			finally:
				parent.children.remove(probe)
				layout(root, x, y, w, h, self.gui.scale)
		x, y, w, h = target.slot_rect
		halves = {
			"l": ((x, y, w / 2, h), (x + w / 2, y, w / 2, h)),
			"r": ((x + w / 2, y, w / 2, h), (x, y, w / 2, h)),
			"t": ((x, y, w, h / 2), (x, y + h / 2, w, h / 2)),
			"b": ((x, y + h / 2, w, h / 2), (x, y, w, h / 2)),
		}[side]
		return halves[0], [halves[1]]

	def _detach(self, root: Node, target: Node) -> None:
		"""Take ``target`` out of its stack; its space goes to the siblings. A
		stack left with one child collapses into that child, which takes over
		the stack's place (weight, lock, Square Max, tab label)."""
		parent = find_parent(root, target)
		if not isinstance(parent, Stack):
			return
		parent.children.remove(target)
		if len(parent.children) != 1:
			if not parent.children:
				self._replace(root, parent, self._empty())
			return
		only = parent.children[0]
		grand = find_parent(root, parent)
		only.weight = parent.weight
		if isinstance(grand, Stack):
			if grand.orient == "v":
				only.lock_v, only.fixed_h = parent.lock_v, parent.fixed_h
			else:
				only.lock_h, only.fixed_w = parent.lock_h, parent.fixed_w
		only.square = parent.square
		if parent.tab_title:
			only.tab_title = parent.tab_title
		only.gutter = max(only.gutter, parent.gutter)
		self._replace(root, parent, only)

	def can_delete_cell(self, target: Node | None) -> bool:
		root = self.slots[self.active_slot]
		if root is None or target is None:
			return False
		parent = find_parent(root, target)
		if isinstance(parent, TabStack):
			return len(parent.children) > 1
		return isinstance(parent, Stack)

	def act_delete_cell(self, target: Node) -> None:
		"""Delete a cell outright (not just its widget): neighbours grow into
		the space. Inside a tabbed switcher it removes that tab."""
		root = self.ensure_slot()
		parent = find_parent(root, target)
		if isinstance(parent, TabStack):
			self.act_remove_tab(parent, parent.children.index(target))
			return
		if not isinstance(parent, Stack):
			return
		self._detach(root, target)
		self.save_slots()

	def act_insert_cell(self, target: Node, side: str) -> None:
		"""Add an empty cell next to ``target`` on ``side``."""
		root = self.ensure_slot()
		self._insert_beside(root, target, side, self._empty())
		self.save_slots()

	def act_move_widget(self, source: Leaf, target: Node, side: str) -> None:
		"""Drag-and-drop onto an edge of ``target``: move the widget there."""
		root = self.ensure_slot()
		if source is target or source.widget is None:
			return
		self._move_widget(root, source, target, side)
		self.save_slots()

	def _move_widget(self, root: Node, source: Leaf, target: Node, side: str) -> None:
		"""Move ``source``'s cell to ``side`` of ``target``. Within one stack
		along that axis this is a plain reorder (sizes kept); elsewhere a new
		cell is inserted beside the target and the source cell is deleted, or
		left empty when it is a tab page. The cell count only grows when the
		source is a tab page. Mutates the active slot's tree; no save."""
		orient = "h" if side in ("l", "r") else "v"
		after = side in ("r", "b")
		parent = find_parent(root, target)
		if isinstance(parent, Stack) and parent.orient == orient and find_parent(root, source) is parent:
			parent.children.remove(source)
			i = parent.children.index(target)
			parent.children.insert(i + 1 if after else i, source)
			return
		moved = Leaf(source.widget)
		moved._load_base(source._base_dict())
		moved.tab_title = ""
		self._insert_beside(root, target, side, moved)
		source.widget = None
		source.lock_v = source.lock_h = False
		source.aspect = source.square = False
		root = self.slots[self.active_slot]
		if isinstance(find_parent(root, source), Stack):
			self._detach(root, source)

	def _simulate_move(self, root: Node, source: Leaf, target: Node, side: str) -> Node:
		"""The tree as it would be after moving ``source`` to ``side`` of
		``target``, built on a structural copy (sharing the widget objects) so
		the drag preview shows the real outcome. Returns the copy's root."""
		mapping: dict[Node, Node] = {}
		copy = clone_tree(root, mapping)
		self.slots[self.active_slot] = copy
		try:
			self._move_widget(copy, mapping[source], mapping[target], side)
			return self.slots[self.active_slot]
		finally:
			self.slots[self.active_slot] = root

	# -- tabbed switcher pages ----------------------------------------------

	def act_add_tab(self, tabs: TabStack, after: int) -> None:
		"""Insert an empty page after ``after`` and select it."""
		page = self._empty()
		i = max(0, min(after + 1, len(tabs.children)))
		tabs.children.insert(i, page)
		tabs.active = i
		self.save_slots()
		self.gui.update_layout = True
		self.gui.request_frame()

	def act_remove_tab(self, tabs: TabStack, index: int) -> None:
		if len(tabs.children) <= 1 or not 0 <= index < len(tabs.children):
			return
		del tabs.children[index]
		if tabs.active > index or tabs.active >= len(tabs.children):
			tabs.active = max(0, tabs.active - 1)
		self.save_slots()
		self.gui.request_tracklist_redraw()
		self.gui.update_layout = True
		self.gui.request_frame()

	def act_move_tab(self, tabs: TabStack, index: int, delta: int) -> None:
		j = index + delta
		if not (0 <= index < len(tabs.children) and 0 <= j < len(tabs.children)):
			return
		selected = tabs.children[tabs.active] if tabs.children else None
		tabs.children[index], tabs.children[j] = tabs.children[j], tabs.children[index]
		if selected is not None:
			tabs.active = tabs.children.index(selected)
		self.save_slots()
		self.gui.request_frame()

	def act_add_tab_stack(self, target: Node, count: int) -> None:
		"""Replace a segment with a tabbed container, preserving its widget as
		the first page and creating empty pages for the remainder."""
		if not isinstance(target, Leaf):
			return
		count = max(2, count)
		root = self.ensure_slot()
		children: list[Node] = []
		if target.widget is not None:
			keep = Leaf(target.widget)
			keep._load_base(target.to_dict())
			keep.gutter = 0
			keep.border = False
			children.append(keep)
		while len(children) < count:
			children.append(self._empty())
		new = TabStack(children)
		# The container takes the old segment's place in its parent and becomes
		# the sole default owner of gutter/border chrome; direct pages start
		# flush and borderless. As with adding a split stack, its parent-axis
		# size starts flexible so a formerly fixed widget still has room for the
		# new selector strip.
		new.weight = target.weight
		new.gutter = DEFAULT_WIDGET_GUTTER
		new.border = DEFAULT_WIDGET_BORDER
		self._replace(root, target, new)
		self.save_slots()

	def act_add_widget(self, target: Node, kind: str) -> bool:
		root = self.ensure_slot()
		spec = SPEC_BY_KIND.get(kind)
		if spec is None:
			return False
		if spec.single_instance and count_kind(root, kind) > 0:
			self.tauon.show_message(_("Only one %s allowed") % spec.name, mode="warning")
			return False
		if not isinstance(target, Leaf):
			return False
		was_empty = target.widget is None
		target.widget = spec.make()
		target._adopt(target.widget)
		if was_empty:
			# Fresh add: apply the widget defaults — except fixed-size
			# (locked-axis) widgets and direct tab pages, which get no gutter.
			# The tab container owns the spacing around all its pages. Replace
			# keeps the segment's configured gutter/border.
			parent = find_parent(root, target)
			target.gutter = (
				0
				if spec.lock_v or spec.lock_h or isinstance(parent, TabStack)
				else DEFAULT_WIDGET_GUTTER
			)
			target.border = False if isinstance(parent, TabStack) else DEFAULT_WIDGET_BORDER
		self.save_slots()
		return True

	def toggle_playback_panel(self) -> bool:
		"""Swap the playback panel(s) in the active layout between the classic
		bar and the Feux panel.

		_adopt() re-reads the incoming widget's lock/fixed size, so the segment
		lands on the new panel's default height rather than keeping the one the
		old panel was using. Returns False when the layout has no playback
		panel to swap.
		"""
		root = self.ensure_slot()
		other = {"playback_panel": "playback_panel_feux",
			"playback_panel_feux": "playback_panel"}
		swapped = False
		for leaf in iter_leaves(root):
			if not isinstance(leaf, Leaf) or leaf.widget is None:
				continue
			kind = other.get(leaf.widget.kind)
			if kind is None:
				continue
			widget = make_widget(kind)
			if widget is None:
				continue
			leaf.widget = widget
			leaf._adopt(widget)
			swapped = True
		if swapped:
			self.save_slots()
			self.gui.request_frame()
		return swapped

	def act_remove_widget(self, target: Node) -> None:
		if isinstance(target, Leaf):
			target.widget = None
			target.lock_v = target.lock_h = False
			target.aspect = False
			target.square = False
			self.save_slots()

	def act_remove_stack(self, target: Node) -> None:
		"""Remove the stack the target segment is directly in — its immediate
		parent stack — collapsing just that one row/column into a single empty
		segment in its place. Everything outside that stack is left intact.

		When the target sits directly in the root, the stack being removed IS
		the whole layout (usually the top bar / body / bottom bar column), so
		the slot collapses to one empty segment to build on again. That throws
		away everything, so it goes through a confirm first.

		A no-op when the target is the root itself: a bare segment has no
		enclosing stack. (Use Remove to clear a single segment's widget.)
		"""
		root = self.slots[self.active_slot]
		if root is None or target is None:
			return
		parent = find_parent(root, target)
		if parent is None:
			return
		if parent is root:
			self._confirm_clear_slot()
			return
		grand = find_parent(root, parent)
		if grand is None:
			return
		new = self._empty()
		new.weight = parent.weight
		grand.children[grand.children.index(parent)] = new
		self.save_slots()

	def act_clear_slot(self) -> None:
		"""Throw the whole tree away, leaving one empty segment filling the
		slot. Unlike an unmaterialised (None) slot this is a real tree, so
		ensure_slot() won't quietly put the Blank template back."""
		self._loaded = True  # authored in memory; don't let a lazy load replace it
		self.slots[self.active_slot] = self._empty()
		self.save_slots()
		self._refresh_layout_menu()  # the slot may now read "Empty Slot"
		self.gui.request_tracklist_redraw()
		self.gui.update_layout = True
		self.gui.request_frame()

	def _lock_target(self, root: Node, target: Node, axis: str) -> Node | None:
		"""The node a v/h lock controls: the nearest node on the path from
		``target`` up to the root whose parent stack divides space along
		``axis``. A lock anywhere deeper would sit on a filled cross axis and
		do nothing. None when no ancestor stack divides that axis."""
		node = target
		while True:
			parent = find_parent(root, node)
			if parent is None:
				return None
			if isinstance(parent, Stack) and parent.orient == axis:
				return node
			node = parent

	def act_set_lock(self, target: Node, axis: str) -> None:
		"""Toggle a v/h size lock. Locks only steer how window-resize deltas
		are distributed: the locked node (the segment, or the container stack
		that actually divides that axis — see _lock_target) keeps its pixel
		size while unlocked siblings scale. Drawing, margins and insets are
		never affected. A row/column may end up fully locked: layout then
		leaves the leftover space as background rather than stretching
		anything. Aspect ("Lock Square") stays per-segment and does affect
		how the widget draws."""
		root = self.ensure_slot()
		if axis == "a":  # aspect
			target.aspect = not target.aspect
			self.save_slots()
			return
		node = self._lock_target(root, target, axis)
		if node is None:
			self.tauon.show_message(_("Can't lock: nothing divides the layout in that direction"), mode="warning")
			return
		if axis == "v":
			new = not node.lock_v
			if new:
				# Slot size, not the gutter-inset content size — fixed_h/w are
				# slot lengths in the layout pass (the gutter insets within).
				node.fixed_h = max(1, round(node.slot_rect[3] / self.gui.scale))
			node.lock_v = new
		else:
			new = not node.lock_h
			if new:
				node.fixed_w = max(1, round(node.slot_rect[2] / self.gui.scale))
			node.lock_h = new
		self.save_slots()

	def act_toggle_square(self, target: Node) -> None:
		"""Toggle Square Max: instead of a weight share, the segment takes as
		much of its parent stack as makes its slot square (parent-axis length =
		cross extent), yielding only so locked siblings keep their px and other
		widgets keep their minimum sizes."""
		target.square = not target.square
		if target.square:
			# A parent-axis lock on the same node wins over square in layout()
			# — and edge-dragging a Square Max boundary installs exactly that
			# lock (the drag converts square to a plain px lock). Clear it so
			# re-enabling from the menu actually takes effect again.
			parent = find_parent(self.ensure_slot(), target)
			if isinstance(parent, Stack):
				if parent.orient == "v":
					target.lock_v = False
				else:
					target.lock_h = False
		self.save_slots()

	def act_toggle_stack_resizable(self, stack: Stack) -> None:
		"""Toggle view-mode resizing for a stack: when set, the boundaries
		between its children can be dragged with edit mode off (same weight/px
		semantics as edit-mode resizing)."""
		stack.resizable = not stack.resizable
		self.save_slots()

	def act_set_gutter(self, target: Node, px: int) -> None:
		target.gutter = px
		self.save_slots()

	def act_set_padding(self, target: Node, px: int) -> None:
		target.padding = px
		self.save_slots()

	def act_toggle_border(self, target: Node) -> None:
		target.border = not target.border
		self.save_slots()

	def act_swap(self, a: Node, b: Node) -> None:
		"""Swap two leaves' widgets (and their widget-related lock/aspect state),
		keeping each slot's position attributes (weight, gutter, border). Dragging
		a widget onto an empty segment therefore moves it there."""
		if a is b or not isinstance(a, Leaf) or not isinstance(b, Leaf):
			return
		a.widget, b.widget = b.widget, a.widget
		a.lock_v, b.lock_v = b.lock_v, a.lock_v
		a.lock_h, b.lock_h = b.lock_h, a.lock_h
		a.fixed_w, b.fixed_w = b.fixed_w, a.fixed_w
		a.fixed_h, b.fixed_h = b.fixed_h, a.fixed_h
		a.aspect, b.aspect = b.aspect, a.aspect
		a.square, b.square = b.square, a.square
		self.save_slots()

	def act_load_template(self, name: str) -> None:
		self._loaded = True  # authored in memory; don't let a lazy load replace it
		self.slots[self.active_slot] = self.template(name)
		# The slot inherits the template's name; Blank clears it so the slot
		# reads "Empty Slot" again.
		self.slot_names[self.active_slot] = None if name == "Blank" else name
		self.save_slots()
		self._refresh_layout_menu()

	def act_rename_slot(self, name: str) -> None:
		name = name.strip()
		if not name:
			return
		self.slot_names[self.active_slot] = name
		self.save_slots()
		self._refresh_layout_menu()

	def act_rename_tab(self, name: str) -> None:
		"""Set the explicit selector label of the tab the menu was opened on."""
		page = self._tab_menu_page()
		if page is None:
			return
		page.tab_title = name.strip()
		self.save_slots()
		self.gui.request_frame()

	def act_new_slot(self) -> None:
		"""Append a fresh empty slot and switch to it."""
		self.ensure_slot()  # make sure lists are loaded before growing them
		self.slots.append(None)
		self.slot_names.append(None)
		self.slot_columns.append(None)
		self.active_slot = len(self.slots) - 1
		self.ensure_slot()
		self._activate_columns(self.active_slot)
		self.save_slots()
		self._refresh_layout_menu()
		self.gui.request_tracklist_redraw()
		self.gui.update_layout = True
		self.gui.request_frame()

	def act_delete_slot(self) -> None:
		"""Delete the active slot. Stays in custom mode, showing the next slot."""
		self.delete_slot(self.active_slot)

	def add_slot(self) -> None:
		"""Append a fresh empty slot without switching to it (the settings
		card's New Empty Slot; act_new_slot is the in-custom-mode variant
		that also switches)."""
		self.ensure_loaded()
		self.slots.append(None)
		self.slot_names.append(None)
		self.slot_columns.append(None)
		# New slots go to the end of the shared layout order.
		self._normalise_order()
		self.save_slots()
		self._refresh_layout_menu()

	def delete_slot(self, i: int) -> None:
		"""Delete slot ``i`` (its layout, name and columns config). The list
		never goes empty — deleting the last slot leaves one fresh empty slot.
		Works on any slot, in or out of custom mode."""
		self.ensure_loaded()
		if not 0 <= i < len(self.slots):
			return
		was_owner = self._columns_owner == i
		self._order_forget_slot(i)
		del self.slots[i]
		del self.slot_names[i]
		del self.slot_columns[i]
		if not self.slots:
			self.slots = [None]
			self.slot_names = [None]
			self.slot_columns = [None]
		if self._columns_owner is not None and self._columns_owner > i:
			self._columns_owner -= 1
		if self.active_slot > i:
			self.active_slot -= 1
		else:
			self.active_slot = min(self.active_slot, len(self.slots) - 1)
		if was_owner:
			# The deleted slot was the one being viewed: gui currently holds
			# its columns; discard them and adopt the new active slot's
			# directly (going through _activate_columns would stash the dead
			# config somewhere live).
			self.ensure_slot()
			cfg = self.slot_columns[self.active_slot]
			if cfg is None:
				cfg = self._copy_columns(self._preset_columns or self._capture_columns())
				self.slot_columns[self.active_slot] = cfg
			self._apply_columns(cfg)
			self._columns_owner = self.active_slot
		self.save_slots()
		self._refresh_layout_menu()
		self.gui.request_tracklist_redraw()
		self.gui.update_layout = True
		self.gui.request_frame()

	def _replace(self, root: Node, target: Node, new: Node) -> None:
		if target is root:
			self.slots[self.active_slot] = new
			return
		parent = find_parent(root, target)
		if parent is not None:
			parent.children[parent.children.index(target)] = new

	# -- input ---------------------------------------------------------------

	def handle_input(self) -> None:
		"""Process interaction early in the frame. Called only while custom_mode
		is set. In edit mode this drives the layout tools (and consumes events);
		in view mode it hands the real mouse to render() for the widgets.
		"""
		inp = self.tauon.inp
		gui = self.gui
		self._sync_aero_gap()

		# Full-screen overlays (Milkdrop preset chooser, Dream Room) capture and
		# mute the pointer themselves later in the frame. Stand down entirely so we
		# don't neutralise the mouse first — otherwise they only ever see the muted
		# position and hover tracking (e.g. the preset chooser's highlight) breaks.
		if self.tauon.milk_choose.active or self.tauon.milk_fullscreen.active or self.tauon.dream_room.active:
			return

		# While any menu or a message box (confirm dialog) is open, let those
		# systems own input. The main loop already routes clicks to active menus
		# before this runs (and menus need the real mouse position for hover), so
		# stand down entirely — no neutralising.
		from tauon.t_modules.t_main import Menu  # local import avoids cycle
		if Menu.active or gui.message_box or gui.rename_playlist_box:
			# Edit mode: right-clicking another widget while a menu is already
			# open re-targets the layout menu there. Without this we'd stand
			# down, and the right-click would fall through to the widget's own
			# renderer, which doesn't test for open menus (is_level_zero(False))
			# and would open its normal context menu instead.
			if gui.custom_edit and inp.right_click and not gui.message_box and not gui.rename_playlist_box:
				for m in Menu.instances:
					m.active = False
				Menu.active = False
				if self._try_tab_input(inp):
					return
				self._open_cell_menu(inp)
				self._consume(inp)
			# Menu-bar style: hovering the corner button while the main menu is
			# open switches to the layout menu (TopPanel handles the reverse).
			menu = getattr(self.tauon, "layout_menu", None)
			if not gui.custom_edit and menu is not None and not menu.active and self.tauon.x_menu.active \
					and self._corner_button_hit(inp.mouse_position[0], inp.mouse_position[1]):
				self.tauon.x_menu.active = False
				x, y, w, h = self._corner_rect()
				menu.activate(position=[x, y + h])
				gui.request_frame()
			return

		# Corner layout/edit button — clickable in BOTH view and edit mode; opens
		# the shared layout menu (view options + edit-mode toggle). Handled
		# before everything else.
		if inp.mouse_click and self._corner_button_hit(inp.mouse_position[0], inp.mouse_position[1]):
			# In edit mode the corner button immediately exits edit mode (back to
			# custom view) without showing the menu.
			if gui.custom_edit:
				self.gui.custom_edit = False
				self.widget_drag = None
				self._close_menu()
				self.gui.request_frame()
				self._consume(inp)
				return
			menu = getattr(self.tauon, "layout_menu", None)
			# Skip reopening when this same click just dismissed the menu's
			# popup window (the event loop closes it and lets the click through).
			if menu is not None and not menu.click_dismissed:
				x, y, w, h = self._corner_rect()
				menu.activate(position=[x, y + h])
			self._consume(inp)
			return

		# Tab selectors are layout chrome and remain clickable in both view and
		# edit modes. Handle them before widget input or edit-mode dragging.
		if self._try_tab_input(inp):
			return

		if not gui.custom_edit:
			# Boundary resize on stacks marked resizable works with edit mode off.
			# While a drag is live (or starting), swallow the buttons/wheel before
			# the stash below so the widgets underneath don't also react — only the
			# position reaches them (for hover).
			dragging = False
			if self.drag is not None:
				if inp.mouse_down:
					self._drag_move(inp)
				else:
					self.drag = None
					self.save_slots()
				dragging = True
			elif inp.mouse_click and self._try_start_drag(inp, resizable_only=True):
				dragging = True
			if dragging:
				# mouse_down is a persistent held flag (SDL only flips it on
				# press/release events), so zeroing it here would also zero the
				# stash below, render()'s restore would carry False into the next
				# frame and the drag would end after one frame. Remember the real
				# state; render() re-applies it after the widgets have drawn.
				self._drag_held_down = inp.mouse_down
				inp.mouse_click = False
				inp.right_click = False
				inp.mouse_down = False
				inp.mouse_up = False
				inp.mouse_wheel = 0

			# Decide the resize cursor here, at frame start with the untouched
			# mouse — the same state the drag hit-test uses. _view_resize_hints
			# re-asserts it at end of render, but widget rendering in between can
			# perturb input state and make that late hit-test miss even though a
			# drag here would work; this early set is what the user actually sees.
			if self.drag is not None:
				gui.cursor_want = 12 if self.drag["axis"] == "v" else 1
			else:
				root = self.ensure_slot()
				layout(root, 0, 0, self.tauon.window_size[0], self.tauon.window_size[1], gui.scale)
				grab = BOUNDARY_GRAB * gui.scale
				hit = self._boundary_at(root, inp.mouse_position[0], inp.mouse_position[1], grab, resizable_only=True)
				if hit is not None:
					gui.cursor_want = 12 if hit[0] == "v" else 1

			# View mode: the widgets handle their own input during render(), which
			# runs later in the frame. Stash the real mouse and neutralise it so
			# the (hidden) standard UI underneath doesn't also react; render()
			# restores it for the widgets. Keyboard is left intact for global
			# shortcuts. Escape no longer exits custom mode (use the View Switcher).
			self._held_mouse = (inp.mouse_click, inp.right_click, inp.mouse_down,
				inp.mouse_up, inp.mouse_wheel, inp.mouse_position[0], inp.mouse_position[1])
			inp.mouse_click = False
			inp.right_click = False
			inp.mouse_down = False
			inp.mouse_up = False
			inp.mouse_wheel = 0
			inp.mouse_position[0] = -99999
			inp.mouse_position[1] = -99999
			return

		# --- edit mode ---
		# Escape exits edit mode (back to custom view), not custom mode.
		if inp.key_esc_press:
			self.gui.custom_edit = False
			self.widget_drag = None
			self._close_menu()
			self.gui.request_frame()
			self._consume(inp)
			return

		# The window controls stay live: leave presses and releases over them
		# unconsumed for the buttons, which the main loop draws after the layout.
		if self.drag is None and self.widget_drag is None and self.tauon.draw_border and not inp.right_click:
			x, y, w, h = self.window_controls_rect()
			if x <= inp.mouse_position[0] < x + w and y <= inp.mouse_position[1] < y + h:
				return

		if self.drag is not None:
			# Active edge-drag resize.
			if inp.mouse_down:
				self._drag_move(inp)
			else:
				self.drag = None
				self.save_slots()
		elif self.widget_drag is not None:
			# Active widget drag — swap on release.
			if not inp.mouse_down:
				self._finish_widget_drag(inp)
			else:
				gui.request_frame()  # keep repainting the drag feedback
		elif inp.mouse_click:
			# Start an edge resize if on a boundary, else grab a widget to drag.
			if not self._try_start_drag(inp):
				self._try_start_widget_drag(inp)

		# Right-click opens the native context menu (not while dragging a widget).
		if inp.right_click and self.widget_drag is None:
			self._open_cell_menu(inp)

		self._consume(inp)

	def _try_tab_input(self, inp) -> bool:
		"""Handle a click or right-click on a tab selector. Returns True when
		the event belonged to the tab strip (and was consumed)."""
		if not (inp.mouse_click or inp.right_click):
			return False
		gui = self.gui
		root = self.ensure_slot()
		layout(root, 0, 0, self.tauon.window_size[0], self.tauon.window_size[1], gui.scale)
		tab_hit = self._tab_at(root, inp.mouse_position[0], inp.mouse_position[1])
		if tab_hit is None:
			return False
		tabs, index = tab_hit
		if inp.right_click:
			# Right-click targets the tab under the pointer without selecting it.
			self.tab_menu_target = (tabs, index)
			if self.tab_menu is not None:
				self.tab_menu.activate(
					in_reference=None,
					position=[inp.mouse_position[0], inp.mouse_position[1]])
		elif tabs.active != index:
			tabs.active = index
			self.save_slots()
			gui.request_tracklist_redraw()
			gui.update_layout = True
			gui.request_frame()
		self._consume(inp)
		return True

	def _open_cell_menu(self, inp) -> None:
		"""Open the edit context menu on the cell under the pointer."""
		root = self.ensure_slot()
		layout(root, 0, 0, self.tauon.window_size[0], self.tauon.window_size[1], self.gui.scale)
		self.menu_target = cell_at(root, inp.mouse_position[0], inp.mouse_position[1])
		if self.menu is not None and self.menu_target is not None:
			self.menu.activate(in_reference=None, position=[inp.mouse_position[0], inp.mouse_position[1]])

	def _try_start_widget_drag(self, inp) -> None:
		root = self.ensure_slot()
		layout(root, 0, 0, self.tauon.window_size[0], self.tauon.window_size[1], self.gui.scale)
		seg = cell_at(root, inp.mouse_position[0], inp.mouse_position[1])
		if isinstance(seg, Leaf) and seg.widget is not None:
			self.widget_drag = seg
			self.gui.request_frame()
		elif isinstance(seg, Leaf):
			# Clicking an empty cell is the obvious way to fill it.
			self._open_cell_menu(inp)

	def _drop_zone(self, target: Node, mx: float, my: float) -> str:
		"""Where a widget dropped at (mx, my) on ``target`` goes: "c" (centre:
		swap, or move into an empty cell) or an edge "l"/"r"/"t"/"b" (insert a
		new cell on that side). Edge bands are a quarter of the cell, capped so
		big cells keep a generous centre."""
		x, y, w, h = target.rect
		cap = DROP_EDGE_MAX * self.gui.scale
		band_x = min(w * 0.25, cap)
		band_y = min(h * 0.25, cap)
		best, best_ratio = "c", 1.0
		for side, dist, band in (
				("l", mx - x, band_x), ("r", x + w - mx, band_x),
				("t", my - y, band_y), ("b", y + h - my, band_y)):
			if band <= 0:
				continue
			ratio = dist / band
			if ratio < best_ratio:
				best, best_ratio = side, ratio
		return best

	def _drop_target(self, root: Node, mx: float, my: float) -> tuple[Leaf, str] | None:
		"""The cell and zone a widget drag would drop onto, or None. The zone
		is "-" for an edge drop that would leave the layout as it is."""
		target = cell_at(root, mx, my)
		if not isinstance(target, Leaf):
			return None
		if target is self.widget_drag:
			return None
		zone = self._drop_zone(target, mx, my)
		if zone != "c" and self._drop_is_noop(root, target, zone):
			zone = "-"
		return target, zone

	def _drop_is_noop(self, root: Node, target: Leaf, zone: str) -> bool:
		after = self._simulate_move(root, self.widget_drag, target, zone)
		return tree_signature(after) == tree_signature(root)

	def _finish_widget_drag(self, inp) -> None:
		root = self.ensure_slot()
		layout(root, 0, 0, self.tauon.window_size[0], self.tauon.window_size[1], self.gui.scale)
		drop = self._drop_target(root, inp.mouse_position[0], inp.mouse_position[1])
		if drop is not None:
			target, zone = drop
			if zone == "c":
				self.act_swap(self.widget_drag, target)
			elif zone != "-":
				self.act_move_widget(self.widget_drag, target, zone)
		self.widget_drag = None
		self.gui.update_layout = True
		self.gui.request_frame()

	def _consume(self, inp) -> None:
		inp.mouse_click = False
		inp.right_click = False
		inp.mouse_up = False
		inp.key_esc_press = False
		inp.key_return_press = False

	# -- drag ----------------------------------------------------------------

	def _try_start_drag(self, inp, resizable_only: bool = False) -> bool:
		root = self.ensure_slot()
		layout(root, 0, 0, self.tauon.window_size[0], self.tauon.window_size[1], self.gui.scale)
		grab = BOUNDARY_GRAB * self.gui.scale
		hit = self._boundary_at(root, inp.mouse_position[0], inp.mouse_position[1], grab, resizable_only)
		if hit is not None:
			orient, stack, index = hit
			# A Square Max child has no stored size to edit (its length tracks
			# the cross extent), so a drag on its boundary would shift weights it
			# ignores and visibly do nothing. Dragging is an explicit manual
			# override: convert it to a plain axis lock at its current size and
			# resize that (Square Max can be re-enabled from the menu).
			for child in (stack.children[index], stack.children[index + 1]):
				if child.square and _fixed_on(child, stack.orient, self.gui.scale) is None:
					child.square = False
					if stack.orient == "v":
						child.lock_v = True
						child.fixed_h = max(1, round(child.slot_rect[3] / self.gui.scale))
					else:
						child.lock_h = True
						child.fixed_w = max(1, round(child.slot_rect[2] / self.gui.scale))
			self.drag = {"stack": stack, "index": index, "axis": stack.orient,
				"last": (inp.mouse_position[0], inp.mouse_position[1])}
			return True
		return False

	def _iter_boundaries(self, node: Node, grab: float):
		"""Yield (orient, grab_rect, stack, index) for every internal stack
		boundary, outermost first. Single source of truth for both the
		resize-cursor hit-test and the hover field registration, so the two stay
		byte-aligned — any mismatch makes the cursor stick (cursor set on a pixel
		that no field covers, so leaving it never triggers a repaint)."""
		if isinstance(node, Stack):
			for i, c in enumerate(node.children[:-1]):
				x, y, w, h = node.rect
				# Slot rect, not the gutter-inset content rect: the hot spot sits
				# on the true boundary between segments regardless of gutters.
				sx, sy, sw, sh = c.slot_rect
				if node.orient == "v":
					yield ("v", (x, sy + sh - grab, w, grab * 2), node, i)
				else:
					yield ("h", (sx + sw - grab, y, grab * 2, h), node, i)
			for c in node.children:
				yield from self._iter_boundaries(c, grab)
		elif isinstance(node, TabStack):
			child = node.active_child()
			if child is not None:
				yield from self._iter_boundaries(child, grab)

	def _tab_rects(self, node: TabStack) -> list[tuple[int, int, int, int]]:
		"""Selector rectangles, with a scaled gap between adjacent tabs."""
		x, y, w, h = node.rect
		n = len(node.children)
		if n == 0:
			return []
		gap = max(1, round(TAB_GAP * self.gui.scale))
		left_edge = round(x)
		right_edge = round(x + w)
		usable_w = max(0, right_edge - left_edge - gap * (n - 1))
		base_w, extra = divmod(usable_w, n)
		top = round(y)
		bottom = round(y + min(h, TAB_BAR_HEIGHT * self.gui.scale))
		rects = []
		left = left_edge
		for index in range(n):
			tab_w = base_w + (1 if index < extra else 0)
			rects.append((left, top, tab_w, max(0, bottom - top)))
			left += tab_w + gap
		return rects

	def _iter_visible_tab_stacks(self, node: Node) -> Iterator[TabStack]:
		"""Yield tab containers reached through the currently selected pages."""
		if isinstance(node, Stack):
			for child in node.children:
				yield from self._iter_visible_tab_stacks(child)
		elif isinstance(node, TabStack):
			yield node
			child = node.active_child()
			if child is not None:
				yield from self._iter_visible_tab_stacks(child)

	def _active_tab_bridge_rect(
			self, node: TabStack, tab_rects: list[tuple[int, int, int, int]],
		) -> tuple[int, int, int, int] | None:
		"""Return the fill joining the active selector to its bordered page."""
		if not node.border or not 0 <= node.active < len(tab_rects):
			return None
		left, top, tab_w, tab_height = tab_rects[node.active]
		bottom = top + tab_height
		if bottom >= round(node.rect[1] + node.rect[3]):
			return None
		line = max(1, round(self.gui.scale))
		return (left + line, bottom, max(0, tab_w - line * 2), line)

	def _tab_at(self, node: Node, mx: float, my: float) -> tuple[TabStack, int] | None:
		"""Return the visible tab selector under the pointer, outermost first."""
		if isinstance(node, TabStack):
			x, y, w, h = node.rect
			tab_h = min(h, TAB_BAR_HEIGHT * self.gui.scale)
			if node.children and x <= mx < x + w and y <= my < y + tab_h:
				for index, (tx, ty, tw, th) in enumerate(self._tab_rects(node)):
					if tx <= mx < tx + tw and ty <= my < ty + th:
						return node, index
				# The inter-tab gap is chrome too: consume the click without
				# changing the selected page.
				return node, node.active
			child = node.active_child()
			return self._tab_at(child, mx, my) if child is not None else None
		if isinstance(node, Stack):
			for child in node.children:
				hit = self._tab_at(child, mx, my)
				if hit is not None:
					return hit
		return None

	def _boundary_at(self, node: Node, mx: float, my: float, grab: float,
			resizable_only: bool = False):
		"""First boundary under the point. With ``resizable_only`` only stacks
		flagged resizable count (the view-mode path), so a non-resizable outer
		boundary can't shadow a resizable nested one."""
		for orient, rect, stack, index in self._iter_boundaries(node, grab):
			if resizable_only and not stack.resizable:
				continue
			rx, ry, rw, rh = rect
			if rx <= mx < rx + rw and ry <= my < ry + rh:
				return (orient, stack, index)
		return None

	def _drag_move(self, inp) -> None:
		d = self.drag
		stack: Stack = d["stack"]
		i = d["index"]
		axis = d["axis"]
		lx, ly = d["last"]
		mx, my = inp.mouse_position[0], inp.mouse_position[1]
		delta = (my - ly) if axis == "v" else (mx - lx)
		d["last"] = (mx, my)
		if delta == 0:
			return
		a = stack.children[i]
		b = stack.children[i + 1]
		a_locked = a.lock_v if axis == "v" else a.lock_h
		b_locked = b.lock_v if axis == "v" else b.lock_h
		scale = self.gui.scale
		min_px = 24 * scale

		def px(n: Node) -> float:
			# Slot lengths, not gutter-inset content lengths: weights split slot
			# space, so using content sizes here overshoots by the gutter total
			# and lets the min/max clamp invert (total - min_px < min_px) into a
			# negative weight — the boundary then jumps the opposite way.
			return n.slot_rect[3] if axis == "v" else n.slot_rect[2]

		if a_locked:
			# Covers both-locked too: the boundary follows the mouse by editing
			# the leading child's px; the trailing child keeps its px and slides.
			cur = (a.fixed_h if axis == "v" else a.fixed_w) * scale
			newpx = max(min_px, cur + delta)
			if axis == "v":
				a.fixed_h = round(newpx / scale)
			else:
				a.fixed_w = round(newpx / scale)
		elif b_locked:
			cur = (b.fixed_h if axis == "v" else b.fixed_w) * scale
			newpx = max(min_px, cur - delta)
			if axis == "v":
				b.fixed_h = round(newpx / scale)
			else:
				b.fixed_w = round(newpx / scale)
		else:
			pa, pb = px(a), px(b)
			total_px = pa + pb
			total_w = a.weight + b.weight
			new_pa = min(max(min_px, pa + delta), total_px - min_px)
			a.weight = total_w * (new_pa / total_px)
			b.weight = total_w - a.weight
		self.gui.request_frame()

	# -- context menu (native Menu system) ----------------------------------
	#
	# The MenuItem objects are built once in build_custom_layout_menu() (t_main)
	# and wired to the callbacks below. They act on self.menu_target, which is
	# set when the menu is activated. Submenu items receive their value via the
	# MenuItem ``args`` field, so callbacks are (reference, value); main-item
	# callbacks take no arguments. show_test/disable_test predicates receive the
	# menu reference (unused — they read self.menu_target).

	def _close_menu(self) -> None:
		"""Close our native context menus if one of them is the active one."""
		closed = False
		for menu in (self.menu, self.tab_menu):
			if menu is not None and menu.active:
				menu.active = False
				closed = True
		if closed:
			from tauon.t_modules.t_main import Menu  # local import avoids cycle
			for m in Menu.instances:
				if m.active:
					break
			else:
				Menu.active = False

	# -- action callbacks --
	def _menu_add_stack(self, ref, payload) -> None:
		orient, count = payload
		if self.menu_target is not None:
			self.act_add_stack(self.menu_target, orient, count)

	def _menu_add_tabs(self, ref, count) -> None:
		if self.menu_target is not None:
			self.act_add_tab_stack(self.menu_target, count)

	def _menu_add_widget(self, ref, kind) -> None:
		if self.menu_target is not None:
			self.act_add_widget(self.menu_target, kind)

	def _menu_remove_widget(self) -> None:
		if self.menu_target is not None:
			self.act_remove_widget(self.menu_target)

	def _menu_insert(self, ref, side) -> None:
		if self.menu_target is not None:
			self.act_insert_cell(self.menu_target, side)

	def _menu_delete_cell(self) -> None:
		target = self.menu_target
		if target is None or not self.can_delete_cell(target):
			return
		root = self.ensure_slot()
		parent = find_parent(root, target)
		if isinstance(parent, TabStack) and self._has_widgets(target):
			self._confirm_remove_tab(parent, parent.children.index(target))
			return
		if not isinstance(target, Leaf) and self._has_widgets(target):
			self.tauon.gui.message_box_confirm_callback = self.act_delete_cell
			self.tauon.gui.message_box_no_callback = None
			self.tauon.gui.message_box_confirm_reference = (target,)
			self.tauon.show_message(_("Delete these cells and the widgets in them?"), mode="confirm")
			return
		self.act_delete_cell(target)

	@staticmethod
	def _has_widgets(node: Node) -> bool:
		return any(isinstance(lf, Leaf) and lf.widget is not None for lf in iter_leaves(node))

	def _confirm_remove_tab(self, tabs: TabStack, index: int) -> None:
		self.tauon.gui.message_box_confirm_callback = self.act_remove_tab
		self.tauon.gui.message_box_no_callback = None
		self.tauon.gui.message_box_confirm_reference = (tabs, index)
		self.tauon.show_message(
			_("Remove tab '%s' and everything on it?") % self._tab_title(tabs.children[index], index),
			mode="confirm")

	# Tab-strip menu (right-click a tab selector in edit mode).
	def _menu_add_tab(self, ref=None) -> None:
		if self.tab_menu_target is not None:
			tabs, index = self.tab_menu_target
			self.act_add_tab(tabs, index)

	def _menu_remove_tab(self, ref=None) -> None:
		if self.tab_menu_target is None:
			return
		tabs, index = self.tab_menu_target
		if not 0 <= index < len(tabs.children) or len(tabs.children) <= 1:
			return
		if self._has_widgets(tabs.children[index]):
			self._confirm_remove_tab(tabs, index)
		else:
			self.act_remove_tab(tabs, index)

	def _menu_move_tab_left(self, ref=None) -> None:
		if self.tab_menu_target is not None:
			self.act_move_tab(*self.tab_menu_target, -1)

	def _menu_move_tab_right(self, ref=None) -> None:
		if self.tab_menu_target is not None:
			self.act_move_tab(*self.tab_menu_target, 1)

	def _t_tab_editable(self, ref=None) -> bool:
		return self.gui.custom_edit and self.tab_menu_target is not None

	def _t_tab_removable(self, ref=None) -> bool:
		return self._t_tab_editable() and len(self.tab_menu_target[0].children) > 1

	def _t_tab_can_move_left(self, ref=None) -> bool:
		return self._t_tab_editable() and self.tab_menu_target[1] > 0

	def _t_tab_can_move_right(self, ref=None) -> bool:
		return self._t_tab_editable() and self.tab_menu_target[1] < len(self.tab_menu_target[0].children) - 1

	def _t_can_delete_cell(self, ref=None) -> bool:
		return self.can_delete_cell(self.menu_target)

	def _t_has_parent(self, ref=None) -> bool:
		root = self.slots[self.active_slot]
		return root is not None and self.menu_target is not None and find_parent(root, self.menu_target) is not None

	def remove_stack_label(self) -> str:
		"""Label for Remove Stack naming what it removes."""
		root = self.slots[self.active_slot]
		parent = find_parent(root, self.menu_target) if root is not None and self.menu_target is not None else None
		if parent is None:
			return _("Remove Stack")
		if parent is root:
			return _("Remove Whole Layout…")
		if isinstance(parent, TabStack):
			return _("Remove Tabs (%d)") % len(parent.children)
		if parent.orient == "h":
			return _("Remove Columns (%d)") % len(parent.children)
		return _("Remove Rows (%d)") % len(parent.children)

	# -- hover previews for the edit menu (see menu_previews) --
	def _pv_remove_stack(self):
		root = self.slots[self.active_slot]
		if root is None or self.menu_target is None:
			return None
		parent = find_parent(root, self.menu_target)
		if parent is None:
			return None
		return ("danger", parent, _("Everything here is removed"))

	def _pv_delete_cell(self):
		if not self.can_delete_cell(self.menu_target):
			return None
		parent = find_parent(self.slots[self.active_slot], self.menu_target)
		if isinstance(parent, TabStack):
			return ("danger", self.menu_target, _("This tab is removed"))
		return ("danger", self.menu_target, _("Neighbours grow into this space"))

	def _pv_remove_widget(self):
		if not self._t_has_widget():
			return None
		return ("danger", self.menu_target, _("Leaves an empty cell"))

	def _pv_lock(self, axis: str):
		node = self._resolved_lock_node(axis)
		if node is None:
			return None
		if node is self.menu_target:
			text = _("Height lock") if axis == "v" else _("Width lock")
		else:
			text = _("Height lock applies to this whole stack") if axis == "v" else _("Width lock applies to this whole stack")
		return ("affected", node, text)

	def _pv_resizable(self):
		stack = self._resizable_stack_node()
		if stack is None:
			return None
		return ("affected", stack, _("Edges inside here drag in view mode"))

	def _pv_border(self):
		node = self._border_node()
		if node is None or node is self.menu_target:
			return None
		return ("affected", node, _("The tab switcher owns the border"))

	def _pv_insert(self, side: str):
		return ("insert", self.menu_target, side) if self.menu_target is not None else None

	def _pv_split(self, orient: str, count: int):
		return ("split", self.menu_target, (orient, count)) if self.menu_target is not None else None

	def _menu_remove_stack(self) -> None:
		if self.menu_target is not None:
			self.act_remove_stack(self.menu_target)

	def _menu_lock_v(self) -> None:
		if self.menu_target is not None:
			self.act_set_lock(self.menu_target, "v")

	def _menu_lock_h(self) -> None:
		if self.menu_target is not None:
			self.act_set_lock(self.menu_target, "h")

	def _menu_lock_aspect(self) -> None:
		if self.menu_target is not None:
			self.act_set_lock(self.menu_target, "a")

	def _menu_square_max(self) -> None:
		if self.menu_target is not None:
			self.act_toggle_square(self.menu_target)

	def _menu_stack_resizable(self) -> None:
		stack = self._resizable_stack_node()
		if stack is not None:
			self.act_toggle_stack_resizable(stack)

	def _menu_border(self) -> None:
		node = self._border_node()
		if node is not None:
			self.act_toggle_border(node)

	# Gutter / padding incrementor rows (see Menu.add_incrementor). The getters
	# return the current value to display; the +/- steppers adjust by 1px, clamped.
	def _menu_gutter_value(self, ref=None) -> int:
		return self.menu_target.gutter if self.menu_target is not None else 0

	def _menu_gutter_minus(self, ref=None) -> None:
		if self.menu_target is not None:
			self.act_set_gutter(self.menu_target, max(0, self.menu_target.gutter - 1))

	def _menu_gutter_plus(self, ref=None) -> None:
		if self.menu_target is not None:
			self.act_set_gutter(self.menu_target, min(CL_INSET_MAX, self.menu_target.gutter + 1))

	def _menu_padding_value(self, ref=None) -> int:
		return self.menu_target.padding if self.menu_target is not None else 0

	def _menu_padding_minus(self, ref=None) -> None:
		if self.menu_target is not None:
			self.act_set_padding(self.menu_target, max(0, self.menu_target.padding - 1))

	def _menu_padding_plus(self, ref=None) -> None:
		if self.menu_target is not None:
			self.act_set_padding(self.menu_target, min(CL_INSET_MAX, self.menu_target.padding + 1))

	def _menu_template(self, ref, name) -> None:
		self.tauon.gui.message_box_confirm_callback = self._confirm_load_template
		self.tauon.gui.message_box_no_callback = None
		self.tauon.gui.message_box_confirm_reference = (name,)
		self.tauon.show_message(_("Load '%s' template? Replaces this layout.") % name, mode="confirm")

	def _confirm_load_template(self, name) -> None:
		self.act_load_template(name)

	def _confirm_clear_slot(self) -> None:
		"""Confirm before Remove Stack takes out the root — i.e. everything."""
		self.tauon.gui.message_box_confirm_callback = self.act_clear_slot
		self.tauon.gui.message_box_no_callback = None
		self.tauon.gui.message_box_confirm_reference = ()
		self.tauon.show_message(
			_("Remove the whole layout? Leaves an empty slot."), mode="confirm")

	def _open_rename_box(self, text: str, callback: Callable[[str], None]) -> None:
		"""Open the shared rename box (the playlist one) on arbitrary text."""
		tauon = self.tauon
		gui = self.gui
		# Drop back to view mode: edit mode's input handling interferes with
		# the rename box's text entry, and a rename doesn't need it.
		gui.custom_edit = False
		gui.request_frame()
		box = tauon.rename_playlist_box
		box.done_callback = callback
		box.x = tauon.inp.mouse_position[0]
		box.y = tauon.inp.mouse_position[1]
		# Same on-screen clamping rename_playlist() applies (the box's render
		# clamps x itself).
		box.y = min(box.y, round(350 * gui.scale))
		if box.y < gui.panelY:
			box.y = gui.panelY + round(10 * gui.scale)
		tauon.rename_text_area.set_text(text)
		tauon.rename_text_area.highlight_all()
		gui.rename_playlist_box = True

	def _menu_rename(self, ref=None) -> None:
		"""Rename the active layout slot."""
		self._open_rename_box(self.slot_title(self.active_slot), self.act_rename_slot)

	def _menu_rename_tab(self, ref=None) -> None:
		"""Rename the tab the tab menu was opened on."""
		page = self._tab_menu_page()
		if page is None:
			return
		self._open_rename_box(self._tab_title(page, self.tab_menu_target[1]), self.act_rename_tab)

	def _menu_reset_tab_name(self, ref=None) -> None:
		"""Drop the explicit name so the label goes back to being derived."""
		page = self._tab_menu_page()
		if page is None or not page.tab_title:
			return
		page.tab_title = ""
		self.save_slots()
		self.gui.request_frame()

	def _tab_menu_page(self) -> Node | None:
		"""The page node the tab menu was opened on, if it is still there."""
		if self.tab_menu_target is None:
			return None
		tabs, index = self.tab_menu_target
		if not 0 <= index < len(tabs.children):
			return None
		return tabs.children[index]

	def _t_tab_named(self, ref=None) -> bool:
		page = self._tab_menu_page()
		return page is not None and bool(page.tab_title)

	def _menu_new_slot(self, ref=None) -> None:
		self.act_new_slot()

	def _menu_delete_slot(self, ref=None) -> None:
		self.tauon.gui.message_box_confirm_callback = self._confirm_delete_slot
		self.tauon.gui.message_box_no_callback = None
		self.tauon.gui.message_box_confirm_reference = ()
		self.tauon.show_message(
			_("Delete layout '%s'?") % self.slot_title(self.active_slot), mode="confirm")

	def _confirm_delete_slot(self) -> None:
		self.act_delete_slot()

	# -- test predicates (receive the menu reference; read self.menu_target) --
	def _t_has_widget(self, ref=None) -> bool:
		return isinstance(self.menu_target, Leaf) and self.menu_target.widget is not None

	def _resolved_lock_node(self, axis: str) -> Node | None:
		"""The node the Lock V/H menu items would act on for the current
		menu_target (see _lock_target)."""
		if self.menu_target is None:
			return None
		root = self.slots[self.active_slot]
		if root is None:
			return None
		return self._lock_target(root, self.menu_target, axis)

	def _t_locked_v(self, ref=None) -> bool:
		node = self._resolved_lock_node("v")
		return node is not None and node.lock_v

	def _t_unlocked_v(self, ref=None) -> bool:
		node = self._resolved_lock_node("v")
		return node is not None and not node.lock_v

	def _t_locked_h(self, ref=None) -> bool:
		node = self._resolved_lock_node("h")
		return node is not None and node.lock_h

	def _t_unlocked_h(self, ref=None) -> bool:
		node = self._resolved_lock_node("h")
		return node is not None and not node.lock_h

	def _t_aspect_on(self, ref=None) -> bool:
		return self.menu_target is not None and self.menu_target.aspect

	def _t_aspect_off(self, ref=None) -> bool:
		return self.menu_target is not None and not self.menu_target.aspect

	def _t_square_on(self, ref=None) -> bool:
		return self.menu_target is not None and self.menu_target.square

	def _t_square_off(self, ref=None) -> bool:
		return self.menu_target is not None and not self.menu_target.square

	def _resizable_stack_node(self) -> Stack | None:
		"""The stack the resizable toggle acts on: the right-clicked segment's
		immediate parent stack (same targeting as Remove Stack), or the segment
		itself when the click landed on a stack's background."""
		if self.menu_target is None:
			return None
		if isinstance(self.menu_target, Stack):
			return self.menu_target
		root = self.ensure_slot()
		parent = find_parent(root, self.menu_target)
		return parent if isinstance(parent, Stack) else None

	def _t_stack_resizable_on(self, ref=None) -> bool:
		stack = self._resizable_stack_node()
		return stack is not None and stack.resizable

	def _t_stack_resizable_off(self, ref=None) -> bool:
		stack = self._resizable_stack_node()
		return stack is not None and not stack.resizable

	def _border_node(self) -> Node | None:
		"""Border owner for the menu target; direct tab pages delegate to tabs."""
		if self.menu_target is None:
			return None
		root = self.ensure_slot()
		parent = find_parent(root, self.menu_target)
		return parent if isinstance(parent, TabStack) else self.menu_target

	def _t_border_on(self, ref=None) -> bool:
		node = self._border_node()
		return node is not None and node.border

	def _t_border_off(self, ref=None) -> bool:
		node = self._border_node()
		return node is not None and not node.border

	def top_panel_rect(self) -> tuple[float, float, float, float] | None:
		"""Where the active layout's Header Bar (top panel) widget actually
		paints, or None when custom mode is off, no top panel is placed, or its
		segment is too small to draw. The widget itself renders reframed to a
		(0, 0) origin, so callers needing real on-screen geometry come here: the
		main loop's window-menu right-click fallback, and the placement of the
		top-panel visualisers, which are drawn onto the window over the layout.
		"""
		if not self.gui.custom_mode:
			return None
		return self._header_rect

	def _find_top_panel_rect(self, root: Node) -> tuple[float, float, float, float] | None:
		"""Locate the Header Bar in a laid-out tree. render() calls this once a
		frame; everything else reads the cache through top_panel_rect()."""
		for lf in iter_visible_leaves(root):
			if isinstance(lf, Leaf) and isinstance(lf.widget, TopPanelWidget):
				rect = self._leaf_paint_rect(lf)
				if rect is not None and AERO_TOP_EXTRA:
					# Candy Factory: the row centred in the taller glass, so the
					# window controls and visualisers line up with the tabs
					x, y, w, h = rect
					row = self.gui.panelY2
					return (x, y + round((h - row) / 2), w, row)
				return rect
		return None

	def tracklist_rect(self) -> tuple[int, int, int, int] | None:
		"""The active layout's Tracklist widget segment rect as last drawn, or
		None when custom mode is off / no tracklist is placed / it hasn't drawn
		yet. Column sizing (Auto Resize, update_set) runs from menu callbacks
		outside the widget's draw, where gui.plw holds the preset width — this
		gives those the real segment geometry.
		"""
		if not self.gui.custom_mode:
			return None
		root = self.slots[self.active_slot]
		if root is None:
			return None
		for lf in iter_visible_leaves(root):
			if isinstance(lf, Leaf) and isinstance(lf.widget, TracklistWidget):
				return lf.widget._last_rect
		return None

	def gallery_locate(self, playlist_no: int, highlight: bool = False, force: bool = False) -> bool:
		"""Locate an album in a custom-layout gallery widget (Gallery: Classic,
		Compact, or Albumflow) the way the preset gallery's show-playing does.
		Classic and Compact run tauon.goto_album with the widget's segment
		geometry applied; Albumflow moves its selected cover directly. Returns
		True when a gallery widget handled the locate, so the caller can skip the
		preset album-mode path.
		"""
		gui = self.gui
		if not gui.custom_mode:
			return False
		root = self.slots[self.active_slot]
		if root is None:
			return False
		if threading.current_thread() is not threading.main_thread():
			if not any(isinstance(lf, Leaf) and isinstance(lf.widget, GalleryWidget) for lf in iter_visible_leaves(root)):
				return False
			# Gallery geometry is shared with widget rendering on the UI thread.
			self._pending_gallery_locates.put((root, playlist_no, highlight, force))
			gui.request_frame()
			self.tauon.wake()
			return True
		tauon = self.tauon
		handled = False
		result = None
		for lf in iter_visible_leaves(root):
			if not (isinstance(lf, Leaf) and isinstance(lf.widget, GalleryWidget)):
				continue
			widget = lf.widget
			if isinstance(widget, AlbumflowWidget):
				widget.locate(tauon, playlist_no)
				handled = True
				continue
			# The widget's drawable rect: gutter-inset content rect, then the
			# padding inset (same clamped math as _draw_leaf).
			cx, cy, cw, ch = content_rect(lf, gui.scale)
			pad = lf.padding * gui.scale
			cw -= min(pad, cw / 2) * 2
			ch -= min(pad, ch / 2) * 2
			if cw <= 0 or ch <= 0:
				continue  # no layout pass yet this session
			saved_win = (tauon.window_size[0], tauon.window_size[1], gui.panelY, gui.panelBY)
			saved = (gui.rspw, gui.lsp, gui.album_v_slide_value,
				tauon.album_mode_art_size, gui.album_h_gap, gui.album_v_gap,
				gui.gallery_forced_row_len)
			# Mirror GalleryWidget.draw's reframing: the segment is the window.
			tauon.window_size[0] = round(cw)
			tauon.window_size[1] = round(ch)
			gui.panelY = 0
			gui.panelBY = 0
			gui.rspw = round(cw)
			gui.lsp = False
			gui.album_v_slide_value = max(0, gui.album_v_slide_value - round(30 * gui.scale))
			grid = widget._grid_overrides(tauon, cw)
			# A Compact grid keeps its own scroll/row state: swap it in so
			# goto_album moves THIS widget's view — unless the locate came from
			# within this widget's own render (gallery click → show_current),
			# where its state is already live and the draw saves it back.
			own_scroll = grid is not None and widget is not GalleryWidget._rendering
			saved_scroll = (gui.album_scroll_px, gui.gallery_layout, gui.gallery_anchor)
			if grid is not None:
				art, h_gap, v_gap, n, margin = grid
				tauon.album_mode_art_size = art
				gui.album_h_gap = h_gap
				gui.album_v_gap = v_gap
				gui.gallery_forced_row_len = n
				gui.album_v_slide_value = margin
				if own_scroll:
					gui.album_scroll_px = widget.scroll_px
					gui.gallery_layout = widget.gallery_layout
					gui.gallery_anchor = widget.gallery_anchor
			try:
				result = tauon.goto_album(playlist_no, force=force)
			finally:
				if own_scroll:
					widget.scroll_px = gui.album_scroll_px
					widget.gallery_layout = gui.gallery_layout
					widget.gallery_anchor = gui.gallery_anchor
					gui.album_scroll_px, gui.gallery_layout, gui.gallery_anchor = saved_scroll
				tauon.window_size[0], tauon.window_size[1], gui.panelY, gui.panelBY = saved_win
				(gui.rspw, gui.lsp, gui.album_v_slide_value,
					tauon.album_mode_art_size, gui.album_h_gap, gui.album_v_gap,
					gui.gallery_forced_row_len) = saved
			handled = True
		if not handled:
			return False
		if highlight:
			gui.gallery_animate_highlight_on = result
			tauon.gallery_select_animate_timer.set()
		gui.request_frame()
		return True

	def _process_gallery_locates(self, root: Node) -> None:
		while True:
			try:
				requested_root, playlist_no, highlight, force = self._pending_gallery_locates.get_nowait()
			except Empty:
				return
			if requested_root is root:
				self.gallery_locate(playlist_no, highlight=highlight, force=force)

	def kind_disabled(self, kind: str) -> bool:
		"""Disable-test for an Add-widget item: True if the (single-instance)
		widget already exists in the active layout."""
		spec = SPEC_BY_KIND.get(kind)
		if spec is None or not spec.single_instance:
			return False
		root = self.slots[self.active_slot]
		return root is not None and count_kind(root, kind) > 0

	def has_visible_widget(self, kind: str) -> bool:
		"""Return whether the active custom layout is currently drawing ``kind``.

		Only the selected page of a tab stack counts: widgets on hidden pages
		cannot take responsibility for work normally performed while drawing.
		"""
		if not self.gui.custom_mode:
			return False
		self.ensure_loaded()
		root = self.slots[self.active_slot]
		return root is not None and count_visible_kind(root, kind) > 0

	# -- rendering -----------------------------------------------------------

	def render(self) -> None:
		tauon = self.tauon
		gui = self.gui
		ddt = self.ddt
		inp = tauon.inp
		ww, wh = tauon.window_size[0], tauon.window_size[1]

		# View mode: restore the real mouse that handle_input() stashed, so the
		# widgets receive it during their own render. Edit mode keeps widgets
		# inert (the edit tools use the real mouse directly).
		interactive = not gui.custom_edit
		if interactive and self._held_mouse is not None:
			mc, rc, md, mu, mw, mx, my = self._held_mouse
			inp.mouse_click, inp.right_click, inp.mouse_down, inp.mouse_up = mc, rc, md, mu
			inp.mouse_wheel = mw
			inp.mouse_position[0], inp.mouse_position[1] = mx, my
		self._held_mouse = None

		# Cover the standard layout rendered underneath. With the art
		# background active the panel colour carries alpha and would let the
		# standard UI ghost through, so lay down the opaque base + blurred
		# art again and let the translucent widget fills blend over that.
		self._sync_aero_gap()
		aero = tauon.aero if tauon.aero.active else None
		if aero is not None:
			# Candy Factory: the sky again (over anything the standard layout drew).
			# Layered, the sky and panels are on the backdrop: clear the content
			# instead, or it would hide them
			if aero.layered:
				ddt.clear_rect((0, 0, ww, wh))
			else:
				aero.draw_sky()
			aero.panel_index = 0
		elif gui.have_art_bg:
			tauon.style_overlay.display(background=True)
		else:
			# A window-transparency style leaves the panel colour translucent, so
			# blending it over the standard layout underneath would both ghost
			# that layout through and leave two translucent layers stacked.
			# Replace the pixels instead, for exactly one layer of base.
			if tauon.prefs.transparent_mode:
				ddt.clear_rect((0, 0, ww, wh))
			ddt.rect((0, 0, ww, wh), tauon.colours.playlist_panel_background)

		root = self.ensure_slot()
		# Make sure the active slot's columns config is applied. Covers a restart
		# straight into custom mode (state.p restores the flag without calling
		# enter()) and any path that changed active_slot without swapping columns.
		if self._columns_owner != self.active_slot:
			self._activate_columns(self.active_slot)
		layout(root, 0, 0, ww, wh, gui.scale)
		self._process_gallery_locates(root)

		if gui.have_art_bg:
			self._draw_art_bg_veil(root, ww, wh)
		if aero is not None:
			self._draw_aero_panels(aero, root)

		# The MilkDrop Box widget owns the (singleton) visualiser while it is in
		# the layout: gates the ArtBox / MetaBox milk paths off so both never
		# drive it at once. Set before drawing so it holds regardless of the
		# widgets' draw order within this frame.
		gui.milkdrop_in_widget = count_visible_kind(root, "milkdrop") > 0

		# Same ownership idea for the Sticks visualiser, but the gui.vis mode
		# switch lives in update_layout_do(), so poke a layout update when the
		# widget appears/disappears.
		sticks = count_visible_kind(root, "vis_sticks") > 0
		if sticks != gui.vis4_in_widget:
			gui.vis4_in_widget = sticks
			gui.update_layout = True
		spectro = count_visible_kind(root, "vis_spectrogram") > 0
		if spectro != gui.spectrogram_in_widget:
			gui.spectrogram_in_widget = spectro
			gui.update_layout = True
		glass = count_visible_kind(root, "vis_glass") > 0
		if glass != gui.glass_spec_in_widget:
			gui.glass_spec_in_widget = glass
			gui.update_layout = True

		# The top-panel visualisers (level meter / spectrum / scrolling
		# spectrogram) are drawn by the frame loop into the Header Bar. Same
		# deal: the gui.vis switch lives in update_layout_do(), so poke a layout
		# update when a Header Bar appears or disappears.
		header = count_visible_kind(root, "top_panel") > 0
		if header != gui.top_panel_in_widget:
			gui.top_panel_in_widget = header
			gui.update_layout = True
		# Geometry for everything drawn onto the Header Bar from outside it (the
		# window controls, the visualisers, the corner button) and for the drag
		# grip's hit-test.
		self._header_rect = self._find_top_panel_rect(root) if header else None

		for leaf in iter_visible_leaves(root):
			if isinstance(leaf, Leaf):
				parent = find_parent(root, leaf)
				tab_border = isinstance(parent, TabStack) and parent.border
				if leaf.widget is not None:
					leaf.widget.glass_panel = self._glass_panel(root, leaf) if aero is not None else None
				self._draw_leaf(leaf, interactive, tab_border)

		# A visible TracklistWidget clears pl_update when it consumes the redraw.
		# Without one (an empty layout, or a tracklist on a hidden tab), leaving
		# the flag set makes the main loop request another full frame forever.
		if count_visible_kind(root, "tracklist") == 0:
			gui.pl_update = False

		# Tab chrome is last among the layout content so the switcher's single,
		# non-overlapping frame remains the final border at its outer edges.
		self._draw_tab_bars(root)
		if aero is not None:
			aero.flush_glints()

		# Widgets receive the deferred mouse-up event above so a later widget can
		# accept a track drop. Once every widget has had that chance, end the drag
		# just as the standard TopPanel path does.
		if interactive and inp.mouse_up:
			inp.quick_drag = False

		if gui.custom_edit:
			self._draw_edit_overlay(root)
		else:
			self._view_resize_hints(root)
			if self.drag is not None:
				# Re-apply the real held-button state a view-mode boundary drag
				# swallowed from the widgets, so next frame's handle_input still
				# sees the button down and the drag continues.
				inp.mouse_down = self._drag_held_down

		# Corner edit-toggle button, on top, in both view and edit mode.
		self._draw_corner_edit_button()

	def _tab_title(self, node: Node, index: int) -> str:
		"""A page's selector label: the name set by Rename Tab if there is one,
		otherwise derived from the widgets the page contains."""
		if node.tab_title:
			return node.tab_title
		names = [
			_(leaf.widget.name)
			for leaf in iter_leaves(node)
			if isinstance(leaf, Leaf) and leaf.widget is not None
		]
		if len(names) == 1:
			return names[0]
		if names:
			return _("Tab %d") % (index + 1)
		return _("Empty Tab")

	def _draw_tab_bars(self, node: Node) -> None:
		"""Draw visible tab strips through the same offscreen path as widgets.

		This matters when panel colours are translucent: drawing a selector
		directly onto the main target produces a different result from widgets
		such as Track: Titles, which are first drawn onto a transparent texture.
		"""
		tab_stacks = list(self._iter_visible_tab_stacks(node))
		if not tab_stacks:
			return
		aero = self.tauon.aero
		if aero.active:
			# Candy Factory: the tab group already sits on one glass panel, so the
			# selectors are glass pills on it, drawn straight onto the frame.
			for tabs in tab_stacks:
				self._draw_aero_tab_bar(aero, tabs)
			return
		left = min(round(tabs.rect[0]) for tabs in tab_stacks)
		top = min(round(tabs.rect[1]) for tabs in tab_stacks)
		right = max(round(tabs.rect[0] + tabs.rect[2]) for tabs in tab_stacks)
		bottom = max(round(tabs.rect[1] + tabs.rect[3]) for tabs in tab_stacks)
		area = sdl3.FRect(left, top, right - left, bottom - top)

		renderer = self.renderer
		scratch = self._get_scratch()
		prev = sdl3.get_render_target(renderer)
		sdl3.set_render_target(renderer, scratch)
		sdl3.set_render_draw_blend_mode(renderer, sdl3.SDL_BLENDMODE_NONE)
		sdl3.set_render_draw_color(renderer, 0, 0, 0, 0)
		sdl3.render_fill_rect(renderer, area)
		sdl3.set_render_draw_blend_mode(renderer, sdl3.SDL_BLENDMODE_BLEND)
		try:
			for tabs in tab_stacks:
				self._draw_tab_bar_to_target(tabs)
		finally:
			sdl3.set_render_target(renderer, prev)

		sdl3.render_texture(renderer, scratch, area, area)

	def _draw_aero_tab_bar(self, aero, node: TabStack) -> None:
		"""Candy Factory tab strip: no frame (the glass panel's rims are the
		border), pill selectors in the skin's tab style, centred in the strip.
		Pills sit concentric with the panel's rounded top corners. The active pill
		has no accent underline; the glass pill alone marks it."""
		n = len(node.children)
		if n == 0:
			return
		ddt = self.ddt
		pad = aero.s(3)
		mx, my = self.tauon.inp.mouse_position
		tab_rects = self._tab_rects(node)
		for index, (child, rect) in enumerate(zip(node.children, tab_rects)):
			left, top, tab_w, tab_height = rect
			self.tauon.fields.add(rect)
			pl = pad if index == 0 else 0
			pr = pad if index == n - 1 else 0
			pill = (left + pl, top + pad, tab_w - pl - pr, tab_height - pad * 2)
			if pill[2] <= 0 or pill[3] <= 0:
				continue
			active = index == node.active
			hover = left <= mx < left + tab_w and top <= my < top + tab_height
			aero.tab(pill, active, hover, underline=False)
			title = self._tab_title(child, index)
			colour = to_colour(aero.TEXT if active or hover else aero.MUTED)
			text_w = ddt.get_text_w(title, 12)
			text_h = ddt.get_text_w(title, 12, height=True)
			inner = max(0, pill[2] - round(aero.s(20)))
			text_x = pill[0] + max(round(aero.s(10)), (pill[2] - text_w) // 2)
			text_y = round(pill[1] + (pill[3] - text_h) / 2)
			ddt.text((text_x, text_y), title, colour, 12, max_w=inner)

	def _draw_tab_bar_to_target(self, node: TabStack) -> None:
		"""Draw one tab strip onto the current render target."""
		x, y, w, h = node.rect
		n = len(node.children)
		if n == 0:
			return
		ddt = self.ddt
		gui = self.gui
		colours = self.tauon.colours
		border = SEGMENT_BORDER_COLOUR
		# Side panels, galleries, metadata, queue, and similar widgets share
		# this fill; matching it makes the selector strip read as their chrome.
		bg = colours.side_panel_background
		# menu_text is a menu role, corrected against menu_background, not
		# against the panel fill borrowed for this strip; on a light theme the
		# two disagree and the labels vanish.
		title_colour = alpha_mod(ensure_contrast(alpha_blend(colours.menu_text, bg), bg), 255)
		line = max(1, round(gui.scale))
		tab_rects = self._tab_rects(node)
		active_bridge = self._active_tab_bridge_rect(node, tab_rects)
		outer_left = round(x)
		outer_top = round(y)
		outer_right = round(x + w)
		outer_bottom = round(y + h)

		def draw_line(rect: tuple[int, int, int, int]) -> None:
			"""Draw one positive-area border segment."""
			if rect[2] > 0 and rect[3] > 0:
				ddt.rect(rect, border)

		for index, (child, rect) in enumerate(zip(node.children, tab_rects)):
			left, top, tab_w, tab_height = rect
			right = left + tab_w
			self.tauon.fields.add(rect)
			# Fill selectors individually so the inter-tab gap remains
			# completely untouched (important over art/translucent panels).
			ddt.rect(rect, bg)
			bottom = top + tab_height
			if node.border:
				# Each horizontal segment excludes the vertical strokes at its
				# ends. First/last tab sides are already the outer frame.
				draw_line((left + line, top, max(0, tab_w - line * 2), line))
				side_h = (
					min(tab_height + line, max(0, outer_bottom - top))
					if bottom < outer_bottom
					else max(0, outer_bottom - top - line)
				)
				if left != outer_left:
					draw_line((left, top, line, side_h))
				if right != outer_right:
					draw_line((right - line, top, line, side_h))
				if index != node.active and bottom < outer_bottom:
					draw_line((left + line, bottom, max(0, tab_w - line * 2), line))
			title = self._tab_title(child, index)
			text_h = ddt.get_text_w(title, 12, height=True)
			ddt.text(
				(left + round(10 * gui.scale), round(top + (tab_height - text_h) / 2)),
				title,
				title_colour,
				12,
				bg=bg,
				max_w=max(0, tab_w - round(20 * gui.scale)),
			)
		if active_bridge is not None:
			# Visually open the selected tab through the page border. The shared
			# geometry is also removed from the art veil below.
			ddt.rect(active_bridge, bg)
		if node.border:
			# Draw the outer frame after the per-tab backgrounds, otherwise the
			# first and last selector fills cover its left/right strokes. The
			# horizontal bottom still excludes the side-owned corner pixels.
			draw_line((outer_left, outer_top, line, max(0, outer_bottom - outer_top)))
			draw_line((outer_right - line, outer_top, line, max(0, outer_bottom - outer_top)))
			draw_line((
				outer_left + line,
				outer_bottom - line,
				max(0, outer_right - outer_left - line * 2),
				line,
			))
		if node.border:
			# Close the small inter-tab gaps at the content boundary. These
			# segments start/end outside the tab-side strokes, so no border
			# pixel is blended twice.
			for current, following in zip(tab_rects, tab_rects[1:]):
				gap_left = current[0] + current[2]
				gap_right = following[0]
				gap_bottom = current[1] + current[3]
				if gap_bottom < outer_bottom:
					draw_line((gap_left, gap_bottom, max(0, gap_right - gap_left), line))
	def _view_resize_hints(self, root: Node) -> None:
		"""View-mode counterpart of the edit overlay's boundary handling, for
		stacks marked resizable: register their boundary hot spots as hover
		fields (so crossing them repaints) and show the resize cursor."""
		gui = self.gui
		inp = self.tauon.inp
		grab = BOUNDARY_GRAB * gui.scale
		found = False
		for _orient, brect, stack, _idx in self._iter_boundaries(root, grab):
			if stack.resizable:
				self.tauon.fields.add(brect)
				found = True
		if not found:
			return
		from tauon.t_modules.t_main import Menu  # local import avoids cycle
		if Menu.active or gui.message_box or gui.rename_playlist_box:
			return
		if self.drag is not None:
			# Keep the cursor while dragging even when the pointer outruns the
			# hot spot.
			gui.cursor_want = 12 if self.drag["axis"] == "v" else 1
			return
		hit = self._boundary_at(root, inp.mouse_position[0], inp.mouse_position[1], grab, resizable_only=True)
		if hit is not None:
			gui.cursor_want = 12 if hit[0] == "v" else 1

	# -- corner edit-toggle button ------------------------------------------

	def _corner_rect(self) -> tuple[int, int, int, int]:
		"""Edit-toggle rect: the Header Bar's first slot, aligned to where the
		standard corner panel button sits (clearing the window controls) — the
		standard TopPanel skips drawing its own there in custom mode. Anchored
		to the Header Bar widget wherever it is placed, falling back to the
		window's top-left corner when the layout has none.
		"""
		gui = self.gui
		tauon = self.tauon
		scale = gui.scale
		wwx = 0
		if tauon.prefs.left_window_control and tauon.draw_border and not gui.compact_bar:
			if gui.macstyle:
				wwx = 24
				if tauon.draw_min_button:
					wwx += 20
				if tauon.draw_max_button:
					wwx += 20
			else:
				wwx = 26
				if tauon.draw_min_button:
					wwx += 35
				if tauon.draw_max_button:
					wwx += 33
			wwx = round(wwx * scale)
		ax = ay = 0.0
		hdr = self.top_panel_rect()
		if hdr is not None:
			# The Header Bar's menu button holds the first slot
			ax, ay = hdr[0] + 33 * scale, hdr[1]
		yy = gui.panelY - gui.panelY2
		return (round(ax + wwx + 9 * scale), round(ay + yy + 3 * scale),
			round(34 * scale), round(25 * scale))

	def window_controls_rect(self) -> tuple[float, float, float, float]:
		"""Hover / hit zone of the min, max and close buttons: on the Header Bar
		widget when the layout has one, else along the window's top edge."""
		gui = self.gui
		scale = gui.scale
		hdr = self.top_panel_rect()
		if hdr is None:
			left, right, top = 0.0, float(self.tauon.window_size[0]), 0.0
		else:
			left, right, top = hdr[0], hdr[0] + hdr[2], hdr[1]
		x = left if self.tauon.prefs.left_window_control else right - 110 * scale
		return (x, top + 2, 95 * scale, 45 * scale)

	def grip_band(self) -> tuple[float, float, float, float]:
		"""The strip the window drag grip occupies in custom mode.

		Normally the Header Bar widget's own rect, wherever it has been placed.
		With no Header Bar the whole top strip of the window becomes grip
		instead — there is no tab strip up there to leave clickable, and the
		layout would otherwise have no draggable area at all.
		"""
		hdr = self.top_panel_rect()
		if hdr is not None:
			return hdr
		return (0.0, 0.0, float(self.tauon.window_size[0]), float(self.gui.panelY))

	def grip_holes(self) -> list[tuple[float, float, float, float]]:
		"""Rects inside grip_band() that must stay pressable rather than acting
		as the drag grip: the corner layout button and the window controls.
		A grip swallows the click, so without these the buttons drawn over the
		bar would be dead (and the hover-reveal ones unreachable).
		"""
		tauon = self.tauon
		gui = self.gui
		holes: list[tuple[float, float, float, float]] = [self._corner_reveal_rect()]
		if tauon.draw_border:
			# Same anchor and size the main loop uses for the window controls'
			# own hover zone, so the hole can't drift from the buttons.
			bx, by, bw, _bh = self.grip_band()
			w = round(110 * gui.scale)
			hx = bx if tauon.prefs.left_window_control else bx + bw - w
			holes.append((hx, by, float(w), round(45 * gui.scale)))
		return holes

	def _corner_reveal_rect(self) -> tuple[int, int, int, int]:
		"""Hover zone that reveals the button when no Header Bar sits behind it.
		Padded out from the button so it can be found without pixel-hunting."""
		x, y, w, h = self._corner_rect()
		pad = round(14 * self.gui.scale)
		return (max(0, x - pad), max(0, y - pad), w + pad * 2, h + pad * 2)

	def _corner_button_hit(self, mx: float, my: float) -> bool:
		if not self.gui.custom_mode:
			return False
		x, y, w, h = self._corner_rect()
		# Same edges as coll(), so it can't share a pixel with the menu button's hit box
		return x < mx <= x + w and y <= my <= y + h

	def _draw_corner_edit_button(self) -> None:
		gui = self.gui
		ddt = self.ddt
		colours = self.tauon.colours
		# With no Header Bar behind it the button would float over whatever is
		# up there, so reveal it on hover instead — the same treatment the
		# window controls get. Edit mode keeps it visible unconditionally: it is
		# the way back out, and hiding that is a trap.
		if not gui.custom_edit and self.top_panel_rect() is None:
			zone = self._corner_reveal_rect()
			# Registered every frame so moving into the zone triggers a redraw
			# (and the button appears) — same fields requirement as everything
			# else that reacts to hover.
			self.tauon.fields.add(zone)
			if not self.tauon.coll(zone):
				return
		x, y, w, h = self._corner_rect()
		# Redraw on entry, for hover-switching from the main menu
		self.tauon.fields.add((x, y, w, h))
		# Match the standard corner panel-switcher button it replaces: the same
		# dimmed corner_button colour, corner_button_active while edit mode is
		# on or the layout menu is open, and no background or hover treatment.
		menu = getattr(self.tauon, "layout_menu", None)
		active = gui.custom_edit or (menu is not None and menu.active)
		col = colours.corner_button_active if active else colours.corner_button
		# Over an art background, take the menu disc's tint, then drop back by
		# the lift that tint gives over black art, so the pair keep the same
		# relative levels they have there.
		overlay = self.tauon.style_overlay
		sample = overlay.sample_background(x + w / 2, y + h / 2)
		if sample is not None:
			panel = colours.top_panel_background
			on_black = overlay.tint_from_sample(col, ColourRGBA(0, 0, 0, 255), 0.2, panel)
			lift = rgb_to_hls(on_black.r, on_black.g, on_black.b)[1] - rgb_to_hls(col.r, col.g, col.b)[1]
			col = rgb_add_hls(overlay.tint_from_sample(col, sample, 0.2, panel), 0, -lift, 0)
		# Same 3-panel layout glyph as the View Switcher icon, just smaller.
		gw = round(18 * gui.scale)
		gh = round(13 * gui.scale)
		gx = x + round((w - gw) / 2)
		gy = y + round((h - gh) / 2)
		draw_layout_glyph(ddt, gui.scale, gx, gy, gw, gh, col)

	def _leaf_paint_rect(self, leaf: Leaf) -> tuple[float, float, float, float] | None:
		"""The rect the leaf's widget actually paints: the content rect snapped
		to whole pixels, inset by padding, shrunk to a centred square for aspect
		leaves. None when nothing paints (empty segment, or below the widget's
		minimum size — _draw_leaf fills those itself). Shared between _draw_leaf
		and the art-background veil so its holes can't drift from the widgets."""
		widget = leaf.widget
		if widget is None:
			return None
		gui = self.gui
		cx, cy, cw, ch = content_rect(leaf, gui.scale)
		# Snap to whole pixels up front so the border (drawn by _draw_leaf at
		# these exact coords) and the widget's own draw rect land on the same
		# edges. Widgets like the Art Box round their rect independently (and
		# blit the visualiser at those rounded coords); with a fractional cx/cy
		# that rounding pushed the art/visualiser a pixel past the float border
		# — flush at padding 0, but a 1px overhang here, a 1px gap once padded.
		cx, cy, cw, ch = round(cx), round(cy), round(cw), round(ch)
		# Padding: inset the widget's drawable rect inside the border (which is
		# drawn at cx/cy/cw/ch). Clamped so it can never invert on tiny segments.
		pad = leaf.padding * gui.scale
		px = min(pad, cw / 2)
		py = min(pad, ch / 2)
		dx, dy, dw, dh = cx + px, cy + py, cw - px * 2, ch - py * 2
		if dw < widget.min_w * gui.scale or dh < widget.min_h * gui.scale:
			return None
		if leaf.aspect:
			# Keep a square content region (Art Box-style), centred.
			side = min(dw, dh)
			dx = cx + (cw - side) / 2
			dy = cy + (ch - side) / 2
			dw = dh = side
		return dx, dy, dw, dh

	def _leaf_padding_fill(self, leaf: Leaf, paint: tuple[float, float, float, float] | None
			) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int], ColourRGBA] | None:
		"""(outer, inner, colour) for a padded leaf whose widget has its own
		background: the padding ring between outer and inner takes that colour,
		so it doesn't show the layout background. inner is rounded the way the
		widgets round their rect. None under Candy Factory (the glass is the fill)."""
		widget = leaf.widget
		if paint is None or widget is None or leaf.padding <= 0 or self.tauon.aero.active:
			return None
		colour = widget.background(self.tauon)
		if colour is None:
			return None
		gui = self.gui
		cx, cy, cw, ch = (round(v) for v in content_rect(leaf, gui.scale))
		pad = leaf.padding * gui.scale
		ix, iy = round(paint[0]), round(paint[1])
		inner = (ix, iy, round(paint[2]), round(paint[3]))
		# The ring is the padding around the painted rect (an aspect leaf's
		# letterbox beyond it stays layout background)
		ox = max(cx, round(paint[0] - pad))
		oy = max(cy, round(paint[1] - pad))
		ox2 = min(cx + cw, round(paint[0] + paint[2] + pad))
		oy2 = min(cy + ch, round(paint[1] + paint[3] + pad))
		return (ox, oy, ox2 - ox, oy2 - oy), inner, colour

	def _draw_leaf(self, leaf: Leaf, interactive: bool, tab_border: bool = False) -> None:
		tauon = self.tauon
		gui = self.gui
		ddt = self.ddt
		cx, cy, cw, ch = content_rect(leaf, gui.scale)
		cx, cy, cw, ch = round(cx), round(cy), round(cw), round(ch)
		widget = leaf.widget

		if widget is None:
			return  # empty segment: just background

		# A direct tab page delegates its outer border to the TabStack. Treat it
		# as bordered for widgets that otherwise paint their own frame (Art Box),
		# but don't draw the Leaf border over the switcher's translucent lines.
		widget.leaf_border = leaf.border or tab_border
		paint = self._leaf_paint_rect(leaf)
		if paint is None:
			ddt.rect((cx, cy, cw, ch), ColourRGBA(40, 20, 20, 255))
			ddt.text_background_colour = ColourRGBA(40, 20, 20, 255)
			ddt.text((round(cx + cw / 2), round(cy + ch / 2) - 8 * gui.scale, 2),
				"Size too small", ColourRGBA(200, 120, 120, 255), 211)
		else:
			dx, dy, dw, dh = paint
			fill = self._leaf_padding_fill(leaf, paint)
			if fill is not None:
				# Strips only: under the art background the colour is translucent,
				# so it must not stack under the widget's own fill
				(ox, oy, ow, oh), (ix, iy, iw, ih), colour = fill
				for rect in (
						(ox, oy, ow, iy - oy),
						(ox, iy + ih, ow, oy + oh - iy - ih),
						(ox, iy, ix - ox, ih),
						(ix + iw, iy, ox + ow - ix - iw, ih)):
					if rect[2] > 0 and rect[3] > 0:
						ddt.rect(rect, colour)
			if not widget.offscreen:
				widget.draw(tauon, dx, dy, dw, dh, (cx, cy, cw, ch))
			else:
				self._draw_offscreen(widget, dx, dy, dw, dh, interactive, (cx,cy,cw,ch))

		if leaf.border and not tab_border and not tauon.aero.active:
			b = max(1, round(1 * gui.scale))
			ddt.rect((cx, cy, cw, b), SEGMENT_BORDER_COLOUR)
			ddt.rect((cx, cy + ch - b, cw, b), SEGMENT_BORDER_COLOUR)
			ddt.rect((cx, cy, b, ch), SEGMENT_BORDER_COLOUR)
			ddt.rect((cx + cw - b, cy, b, ch), SEGMENT_BORDER_COLOUR)

	def _draw_offscreen(self, widget: Widget, x: float, y: float, w: float, h: float,
			interactive: bool, content_rect: tuple[int, int, int, int] | None = None) -> None:
		"""Render an offscreen widget into the scratch texture at a (0, 0) origin,
		then blit to (x, y). The widget draws — and, when interactive, handles
		input — in a reframed coordinate space: window width narrowed to the
		segment, mouse translated to the segment-local origin, and a fields offset
		so its hover regions are registered at real screen coordinates.
		"""
		tauon = self.tauon
		gui = self.gui
		inp = tauon.inp
		renderer = self.renderer
		scratch = self._get_scratch()
		iw, ih = max(1, round(w)), max(1, round(h))
		ox, oy = round(x), round(y)

		saved_w = tauon.window_size[0]
		saved_h = tauon.window_size[1]
		saved_mouse = (inp.mouse_position[0], inp.mouse_position[1])
		# The whole family of stored input positions must move into the local
		# space together — widget code compares them against local geometry
		# (e.g. TopPanel tests mouse_up_position against tab rects, PlaylistBox
		# runs click-vs-drag proximity tests on drag_source_position). Leaving
		# any of them in screen space makes those tests miss (or hit the wrong
		# tab) whenever the widget sits away from the window origin — clicking
		# a Header Bar tab could enter tab-drag mode instead of just switching.
		saved_up = (inp.mouse_up_position[0], inp.mouse_up_position[1])
		saved_click = (inp.click_location[0], inp.click_location[1])
		saved_last_click = (inp.last_click_location[0], inp.last_click_location[1])
		saved_drag_source = tuple(gui.drag_source_position)
		saved_drag_source_persist = tuple(gui.drag_source_position_persist)
		saved_view = inp.view_offset
		saved_view_window = inp.view_window
		if saved_view_window is None:
			inp.view_window = (saved_w, saved_h)
		# Narrow the window to the segment so the widget lays out within it as if
		# it were the whole window. This also lets bottom/right-anchored widgets
		# (e.g. the Playback panel at window_size[1] - panelBY) land at the scratch
		# origin so the (0,0,iw,ih) blit captures them.
		tauon.window_size[0] = iw
		tauon.window_size[1] = ih
		# Establish the view transform (screen = local + (ox, oy)). Fields,
		# Menu.activate() and any widget code that calls inp.to_screen/to_local
		# now convert correctly between this widget's local space and the screen.
		inp.view_offset = (ox, oy)
		local_click = local_drag_source = local_drag_source_persist = None
		if interactive:
			inp.mouse_position[0], inp.mouse_position[1] = inp.to_local(*saved_mouse)
			inp.mouse_up_position[0], inp.mouse_up_position[1] = inp.to_local(*saved_up)
			local_click = inp.to_local(*saved_click)
			inp.click_location[0], inp.click_location[1] = local_click
			inp.last_click_location[0], inp.last_click_location[1] = inp.to_local(*saved_last_click)
			local_drag_source = inp.to_local(*saved_drag_source)
			local_drag_source_persist = inp.to_local(*saved_drag_source_persist)
			gui.drag_source_position = local_drag_source
			gui.drag_source_position_persist = local_drag_source_persist
		else:
			inp.mouse_position[0] = -99999
			inp.mouse_position[1] = -99999

		prev = sdl3.get_render_target(renderer)
		sdl3.set_render_target(renderer, scratch)
		sdl3.set_render_draw_color(renderer, 0, 0, 0, 0)
		sdl3.render_clear(renderer)
		try:
			widget.draw(tauon, 0, 0, iw, ih, content_rect)
		finally:
			sdl3.set_render_target(renderer, prev)
			tauon.window_size[0] = saved_w
			tauon.window_size[1] = saved_h
			inp.view_offset = saved_view
			inp.view_window = saved_view_window
			# Restore the mouse position (but not the click flags — a widget that
			# consumed the click should keep it consumed for later overlays).
			inp.mouse_position[0], inp.mouse_position[1] = saved_mouse
			if interactive:
				# A value the widget rewrote during the render is a local-space
				# point (set_drag_source copies click_location; the gallery
				# resets click_location) — map it back to screen. Untouched
				# values just get their saved screen coordinates back.
				def unmap(cur: tuple, local: tuple, saved: tuple) -> tuple:
					if tuple(cur) != tuple(local):
						return (cur[0] + ox, cur[1] + oy)
					return saved
				gui.drag_source_position = unmap(
					gui.drag_source_position, local_drag_source, saved_drag_source)
				gui.drag_source_position_persist = unmap(
					gui.drag_source_position_persist, local_drag_source_persist,
					saved_drag_source_persist)
				inp.click_location[0], inp.click_location[1] = unmap(
					(inp.click_location[0], inp.click_location[1]), local_click, saved_click)
				inp.mouse_up_position[0], inp.mouse_up_position[1] = saved_up
				inp.last_click_location[0], inp.last_click_location[1] = saved_last_click

		src = sdl3.FRect(0, 0, iw, ih)
		dst = sdl3.FRect(ox, oy, iw, ih)
		# The widget painted its own panel fill into the scratch, which under a
		# transparency style is already the single translucent layer that panel
		# is meant to have. Blending it onto the layout base would stack a
		# second one, which is what makes custom mode read darker than the
		# standard layout; copy the pixels over the base instead.
		replace = bool(tauon.prefs.transparent_mode) and not gui.have_art_bg
		# Blending onto a cleared target leaves colour already multiplied by
		# alpha; composite it as such, or every soft edge comes out darker
		# (Candy Factory's glows read as dark halos). Candy Factory only, for now.
		premultiplied = tauon.aero.active and not replace
		if replace:
			sdl3.set_texture_blend_mode(scratch, sdl3.SDL_BLENDMODE_NONE)
		elif premultiplied:
			sdl3.set_texture_blend_mode(scratch, sdl3.SDL_BLENDMODE_BLEND_PREMULTIPLIED)
		sdl3.render_texture(renderer, scratch, src, dst)
		if replace or premultiplied:
			sdl3.set_texture_blend_mode(scratch, sdl3.SDL_BLENDMODE_BLEND)

	def _sync_aero_gap(self) -> None:
		global AERO_GAP, AERO_EDGE, AERO_TOP_EXTRA
		aero = self.tauon.aero
		active = aero.active
		AERO_GAP = float(aero.gutter()) if active else 0.0
		AERO_EDGE = float(aero.edge_gap()) if active else 0.0
		AERO_TOP_EXTRA = float(aero.si(aero.TOP_H) - aero.si(30)) if active else 0.0

	@staticmethod
	def _glass_panel(root: Node, leaf: Leaf) -> tuple[int, int, int, int]:
		"""The rect of the glass panel _draw_aero_panels puts under `leaf`: the
		outermost tab group holding it, else the leaf's own."""
		panel: Node = leaf
		node = find_parent(root, leaf)
		while node is not None:
			if isinstance(node, TabStack):
				panel = node
			node = find_parent(root, node)
		x, y, w, h = (round(v) for v in panel.rect)
		return (x, y, w, h)

	def _draw_aero_panels(self, aero, node: Node) -> None:
		"""A glass panel under every widget, and one under each tab group
		(its tab bar included). Empty cells are left as open sky."""
		scale = self.gui.scale
		if isinstance(node, TabStack):
			x, y, w, h = (round(v) for v in node.rect)
			aero.panel((x, y, w, h), tall=h > 120 * scale)
			return
		if isinstance(node, Stack):
			for child in node.children:
				self._draw_aero_panels(aero, child)
			return
		if isinstance(node, Leaf) and node.widget is not None:
			x, y, w, h = (round(v) for v in node.rect)
			aero.panel((x, y, w, h), tall=h > 120 * scale)

	def _draw_art_bg_veil(self, root: Node, ww: int, wh: int) -> None:
		"""Dim the art background between widgets. Widgets dim their own rects
		with translucent panel fills, but the gutters, border gaps and empty
		segments have no fill and would show the art at full brightness. Fill
		the scratch texture with the panel colour, punch zero-alpha holes at
		each widget's painted rect, and composite over the art — one continuous
		veil, so the gaps match widget interiors with no bright seams.

		Runs after layout() (the holes need the leaf rects) and before the
		leaves draw, so the offscreen widgets are free to reuse the scratch
		texture afterwards."""
		renderer = self.renderer
		veil = self._get_scratch()
		sdl3.set_render_target(renderer, veil)
		# Blend NONE writes store the exact straight-alpha colour (and zeros in
		# the holes) for the texture's BLENDMODE_BLEND composite below
		sdl3.set_render_draw_blend_mode(renderer, sdl3.SDL_BLENDMODE_NONE)
		colour = self.tauon.colours.playlist_panel_background
		sdl3.set_render_draw_color(renderer, colour.r, colour.g, colour.b, colour.a)
		area = sdl3.FRect(0, 0, ww, wh)
		sdl3.render_fill_rect(renderer, area)
		sdl3.set_render_draw_color(renderer, 0, 0, 0, 0)
		for leaf in iter_visible_leaves(root):
			if not isinstance(leaf, Leaf):
				continue
			paint = self._leaf_paint_rect(leaf)
			if paint is None:
				continue
			# A filled padding ring dims itself like the widget, so it is a hole too
			fill = self._leaf_padding_fill(leaf, paint)
			if fill is not None:
				paint = fill[0]
			sdl3.render_fill_rect(renderer, sdl3.FRect(paint[0], paint[1], paint[2], paint[3]))

		# Tab backgrounds use the same offscreen panel fill as widgets, so they
		# also need the same un-veiled art underneath that fill.
		for tabs in self._iter_visible_tab_stacks(root):
			tab_rects = self._tab_rects(tabs)
			bridge = self._active_tab_bridge_rect(tabs, tab_rects)
			for rect in (*tab_rects, bridge):
				if rect is None:
					continue
				sdl3.render_fill_rect(
					renderer, sdl3.FRect(rect[0], rect[1], rect[2], rect[3]))
		sdl3.set_render_draw_blend_mode(renderer, sdl3.SDL_BLENDMODE_BLEND)
		sdl3.set_render_target(renderer, self.gui.main_texture)
		sdl3.render_texture(renderer, veil, area, area)

	def _get_scratch(self):
		"""Lazily create (and resize) the offscreen scratch texture, kept separate
		from gui.tracklist_texture (the Tracklist widget's cache)."""
		size = self.gui.max_window_tex
		if self._scratch is None or self._scratch_size != size:
			if self._scratch is not None:
				sdl3.destroy_texture(self._scratch)
			self._scratch = sdl3.create_texture(
				self.renderer, sdl3.SDL_PIXELFORMAT_ARGB8888, sdl3.SDL_TEXTUREACCESS_TARGET, size, size)
			sdl3.set_texture_blend_mode(self._scratch, sdl3.SDL_BLENDMODE_BLEND)
			self._scratch_size = size
		return self._scratch

	def _draw_edit_overlay(self, root: Node) -> None:
		gui = self.gui
		ddt = self.ddt
		inp = self.tauon.inp
		ww, wh = self.tauon.window_size[0], self.tauon.window_size[1]
		ddt.rect((0, 0, ww, wh), ColourRGBA(170, 225, 90, 10))

		grab = BOUNDARY_GRAB * gui.scale
		# Register hover regions so the GUI repaints as the mouse moves across
		# segments and resize boundaries. Tauon only redraws when the set of
		# fields under the cursor changes (see fields.test() in the main loop),
		# so these must be added every render regardless of current hover state.
		for lf in iter_visible_leaves(root):
			self.tauon.fields.add(tuple(lf.slot_rect))
			self.tauon.fields.add(tuple(lf.rect))
		for _orient, brect, _stack, _idx in self._iter_boundaries(root, grab):
			self.tauon.fields.add(brect)

		self._draw_empty_cells(root)
		self._draw_widget_labels(root)

		menu_active = self.menu is not None and self.menu.active
		mx, my = inp.mouse_position[0], inp.mouse_position[1]

		if self.widget_drag is not None:
			# Drag-to-move feedback: dim the source, show where it would land
			# (centre = swap / move in, edge = insert a new cell on that side),
			# and the dragged widget's name by the cursor.
			gui.cursor_want = 3  # hand
			ddt.rect(self.widget_drag.rect, ColourRGBA(170, 225, 90, 35))
			drop = self._drop_target(root, mx, my)
			name = _(self.widget_drag.widget.name) if self.widget_drag.widget else ""
			if drop is None:
				hint = _("Release over another cell, or an edge of one, to move %s") % name
			else:
				target, zone = drop
				if zone == "c":
					self._draw_stack_frame(root, target)
					self._draw_frame(target.rect, DROP_COLOUR, 2)
					ddt.rect(target.rect, alpha_mod(DROP_COLOUR, 28))
				elif zone != "-":
					self._draw_move_preview(root, target, zone)
				hint = self._drop_hint(target, zone, name)
			self._draw_cursor_tag(name, mx, my)
			self._draw_hint_strip(root, drop[0] if drop else None, hint)
			return

		if self.drag is not None:
			# Hold the resize cursor while a drag is live, even when the pointer
			# outruns the grab band between frames.
			gui.cursor_want = 12 if self.drag["axis"] == "v" else 1
			self._draw_boundary_line(self.drag["axis"], self.drag["stack"], self.drag["index"])
			self._draw_hint_strip(root, self.drag["stack"],
				self._resize_hint(self.drag["stack"], self.drag["index"]))
			return

		# While the menu is open keep the right-clicked cell in focus;
		# otherwise follow the pointer.
		hint = HINT_SEP.join((_("Right-click a cell to edit"), _("Drag a widget to move it"), _("Esc to finish")))
		if menu_active:
			seg = self.menu_target
			hint = _("Hover a menu item to see what it changes")
		else:
			hit = self._boundary_at(root, mx, my, grab)
			if hit is not None:
				# 12 = custom NS-resize cursor (see dispatch in main loop); 1 =
				# EW-resize (cursor_shift). cursor_top_side (9) isn't an NS cursor
				# on macOS/Linux, so we use our own.
				gui.cursor_want = 12 if hit[0] == "v" else 1
				# Over a draggable boundary: the red line marks the edge that
				# would move, and the frame shows which stack it belongs to.
				self._draw_stack_frame(root, hit[1].children[hit[2]])
				self._draw_boundary_line(hit[0], hit[1], hit[2])
				self._draw_hint_strip(root, hit[1], self._resize_hint(hit[1], hit[2]))
				return
			seg = cell_at(root, mx, my)
		if seg is not None:
			self._draw_stack_frame(root, seg)
			# Lime highlight on the focused cell itself.
			self._draw_frame(seg.rect, ColourRGBA(170, 225, 90, 220), 2)
			ddt.rect(seg.rect, ColourRGBA(170, 225, 90, 18))
		if menu_active:
			self._draw_menu_preview()
		self._draw_hint_strip(root, seg, hint)

	# -- edit overlay pieces ------------------------------------------------

	def _draw_frame(self, rect, colour: ColourRGBA, thickness: float) -> None:
		ddt = self.ddt
		x, y, w, h = (round(v) for v in rect)
		b = max(1, round(thickness * self.gui.scale))
		ddt.rect((x, y, w, b), colour)
		ddt.rect((x, y + h - b, w, b), colour)
		ddt.rect((x, y + b, b, h - b * 2), colour)
		ddt.rect((x + w - b, y + b, b, h - b * 2), colour)

	def _draw_dashed_frame(self, rect, colour: ColourRGBA) -> None:
		ddt = self.ddt
		scale = self.gui.scale
		x, y, w, h = (round(v) for v in rect)
		b = max(1, round(scale))
		dash = round(6 * scale)
		step = dash + round(4 * scale)
		for i in range(x, x + w, step):
			seg = min(dash, x + w - i)
			ddt.rect((i, y, seg, b), colour)
			ddt.rect((i, y + h - b, seg, b), colour)
		for j in range(y, y + h, step):
			seg = min(dash, y + h - j)
			ddt.rect((x, j, b, seg), colour)
			ddt.rect((x + w - b, j, b, seg), colour)

	def _draw_tag(self, text: str, x: float, y: float, colour: ColourRGBA,
			max_w: float | None = None) -> tuple[int, int]:
		"""A small dark name tag (the widget-label style) with its top-left at
		(x, y). Returns its size."""
		ddt = self.ddt
		scale = self.gui.scale
		tag_h = round(18 * scale)
		tag_w = ddt.get_text_w(text, 12) + round(12 * scale)
		if max_w is not None:
			tag_w = min(tag_w, round(max_w))
		if tag_w <= round(12 * scale):
			return 0, 0
		xx, yy = round(x), round(y)
		ddt.rect_a((xx, yy), (tag_w, tag_h), TAG_BACKGROUND)
		ddt.text((xx + round(6 * scale), yy), text, colour, 12,
			bg=TAG_BACKGROUND, max_w=tag_w - round(10 * scale))
		return tag_w, tag_h

	def _draw_empty_cells(self, root: Node) -> None:
		"""Edit mode: mark every visible empty cell, which otherwise reads as
		plain background."""
		scale = self.gui.scale
		outline = ColourRGBA(200, 200, 200, 70)
		for lf in iter_visible_leaves(root):
			if not isinstance(lf, Leaf) or lf.widget is not None:
				continue
			x, y, w, h = lf.rect
			if w < 4 * scale or h < 4 * scale:
				continue
			self._draw_dashed_frame(lf.rect, outline)
			text = _("Empty cell · click to add")
			if self.ddt.get_text_w(text, 12) + 24 * scale > w:
				text = _("Empty")
			tag_w = self.ddt.get_text_w(text, 12) + round(12 * scale)
			tag_h = round(18 * scale)
			if tag_w + 8 * scale > w or tag_h + 8 * scale > h:
				continue
			self._draw_tag(text, x + (w - tag_w) / 2, y + (h - tag_h) / 2, ColourRGBA(170, 170, 170, 255))

	def _container_label(self, node: Node) -> str:
		if isinstance(node, TabStack):
			return _("Tabs")
		if isinstance(node, Stack):
			return _("Columns") if node.orient == "h" else _("Rows")
		if isinstance(node, Leaf) and node.widget is not None:
			return _(node.widget.name)
		return _("Empty cell")

	def _draw_stack_frame(self, root: Node, cell: Node) -> None:
		"""Show what the cell belongs to: its parent stack framed in cyan, the
		other members outlined, and a legend naming the stack ("Columns · 3")."""
		parent = find_parent(root, cell)
		if parent is None:
			return
		ddt = self.ddt
		scale = self.gui.scale
		if isinstance(parent, Stack):
			for sib in parent.children:
				if sib is cell:
					continue
				ddt.rect(sib.rect, alpha_mod(STACK_COLOUR, 14))
				self._draw_frame(sib.rect, alpha_mod(STACK_COLOUR, 130), 1)
		self._draw_frame(parent.slot_rect, STACK_COLOUR, 2)
		x, y, w, h = parent.slot_rect
		legend = "%s · %d" % (self._container_label(parent), len(parent.children))
		tag_w = ddt.get_text_w(legend, 12) + round(12 * scale)
		pad = round(4 * scale)
		self._draw_tag(legend, x + w - tag_w - pad, y + pad, STACK_COLOUR)

	def _draw_insert_marker(self, root: Node, node: Node, side: str) -> None:
		"""Preview an insert beside ``node``: the new cell filled where it will
		appear, and the cells giving up space outlined at their new size."""
		new, others = self._insert_preview(root, node, side)
		for rect in others:
			self._draw_frame(rect, alpha_mod(DROP_COLOUR, 150), 1)
		self.ddt.rect(new, alpha_mod(DROP_COLOUR, 45))
		self._draw_frame(new, DROP_COLOUR, 2)
		x, y, w, h = new
		text = _("New cell")
		tag_w = self.ddt.get_text_w(text, 12) + round(12 * self.gui.scale)
		tag_h = round(18 * self.gui.scale)
		if tag_w < w and tag_h < h:
			self._draw_tag(text, x + (w - tag_w) / 2, y + (h - tag_h) / 2, DROP_COLOUR)

	def _draw_move_preview(self, root: Node, target: Leaf, side: str) -> None:
		"""Show the layout as it will be after an edge drop: the current layout
		dimmed, every resulting cell outlined and named on top, and the moved
		widget's new cell highlighted."""
		after = self._simulate_move(root, self.widget_drag, target, side)
		layout(after, *root.slot_rect, self.gui.scale)
		ddt = self.ddt
		ddt.rect(root.slot_rect, ColourRGBA(0, 0, 0, 170))
		moved = self.widget_drag.widget
		for lf in iter_visible_leaves(after):
			if not isinstance(lf, Leaf):
				continue
			landed = lf.widget is moved
			colour = DROP_COLOUR if landed else ColourRGBA(200, 200, 200, 150)
			ddt.rect(lf.rect, alpha_mod(DROP_COLOUR, 45) if landed else ColourRGBA(255, 255, 255, 10))
			self._draw_frame(lf.rect, colour, 2 if landed else 1)
			x, y, w, h = lf.rect
			text = _(lf.widget.name) if lf.widget is not None else _("Empty")
			tag_w = ddt.get_text_w(text, 12) + round(12 * self.gui.scale)
			tag_h = round(18 * self.gui.scale)
			if tag_w < w and tag_h < h:
				self._draw_tag(text, x + (w - tag_w) / 2, y + (h - tag_h) / 2,
					DROP_COLOUR if landed else ColourRGBA(200, 200, 200, 255))

	def _draw_split_marker(self, node: Node, orient: str, count: int) -> None:
		"""Preview a split into ``count`` rows/columns: divider lines over the cell."""
		x, y, w, h = node.rect
		t = max(1, round(2 * self.gui.scale))
		self.ddt.rect(node.rect, alpha_mod(DROP_COLOUR, 24))
		for i in range(1, count):
			if orient == "h":
				self.ddt.rect((round(x + w * i / count - t / 2), y, t, h), DROP_COLOUR)
			else:
				self.ddt.rect((x, round(y + h * i / count - t / 2), w, t), DROP_COLOUR)

	def _draw_menu_preview(self) -> None:
		"""Highlight what the hovered menu item would act on, which is often not
		the right-clicked cell (Remove Stack, locks, resizable, tab borders)."""
		item = self.menu.hover_item if self.menu is not None else None
		fn = self.menu_previews.get(item) if item is not None else None
		preview = fn() if fn is not None else None
		if preview is None:
			return
		style, node, extra = preview
		if node is None:
			return
		if style == "insert":
			self._draw_insert_marker(self.slots[self.active_slot], node, extra)
			return
		if style == "split":
			self._draw_split_marker(node, *extra)
			return
		colour = DANGER_COLOUR if style == "danger" else AFFECTED_COLOUR
		rect = node.slot_rect
		self.ddt.rect(rect, alpha_mod(colour, 45 if style == "danger" else 22))
		self._draw_frame(rect, colour, 2)
		if extra:
			pad = round(4 * self.gui.scale)
			self._draw_tag(extra, rect[0] + pad, rect[1] + rect[3] - round(22 * self.gui.scale), colour)

	def _breadcrumb(self, root: Node, node: Node) -> str:
		"""Path from the root to ``node``: "Rows 2/3 › Columns 1/2 › Art Box"."""
		parts = []
		chain = ancestors(root, node)
		for i, container in enumerate(chain):
			child = chain[i + 1] if i + 1 < len(chain) else node
			index = container.children.index(child)
			parts.append("%s %d/%d" % (self._container_label(container), index + 1, len(container.children)))
		parts.append(self._container_label(node))
		return CRUMB_SEP.join(parts)

	def _size_note(self, root: Node, node: Node) -> str:
		"""How ``node`` is sized along its parent stack's axis."""
		parent = find_parent(root, node)
		if not isinstance(parent, Stack):
			return ""
		scale = self.gui.scale
		wide = parent.orient == "h"
		length = round((node.slot_rect[2] if wide else node.slot_rect[3]) / scale)
		if _fixed_on(node, parent.orient, scale) is not None:
			note = (_("Fixed width: %d px") if wide else _("Fixed height: %d px")) % length
		elif node.square:
			note = _("Square Max: %d px") % length
		else:
			note = (_("Flexible width: %d px") if wide else _("Flexible height: %d px")) % length
		if parent.resizable:
			note += HINT_SEP + _("resizable in view mode")
		return note

	def _resize_hint(self, stack: Stack, index: int) -> str:
		scale = self.gui.scale
		axis = 2 if stack.orient == "h" else 3
		a, b = stack.children[index], stack.children[index + 1]
		return _("Drag to resize") + HINT_SEP + "%s %d px  |  %s %d px" % (
			self._container_label(a), round(a.slot_rect[axis] / scale),
			self._container_label(b), round(b.slot_rect[axis] / scale))

	def _drop_hint(self, target: Leaf, zone: str, name: str) -> str:
		other = self._container_label(target)
		if zone == "-":
			return _("%s is already there") % name
		if zone == "c":
			if target.widget is None:
				return _("Release to move %s into this empty cell") % name
			return _("Release to swap %s with %s") % (name, other)
		text = {
			"l": _("Release to move %s left of %s"),
			"r": _("Release to move %s right of %s"),
			"t": _("Release to move %s above %s"),
			"b": _("Release to move %s below %s"),
		}[zone]
		return text % (name, other)

	def _draw_cursor_tag(self, name: str, mx: float, my: float) -> None:
		"""The dragged widget's name by the cursor."""
		ddt = self.ddt
		black = ColourRGBA(0, 0, 0, 255)
		tx = round(mx + 20 * self.gui.scale)
		ty = round(my - 20 * self.gui.scale)
		pad = round(4 * self.gui.scale)
		tw = ddt.get_text_w(name, 211)
		th = ddt.get_text_w(name, 211, height=True)
		ddt.rect((tx - pad, ty - pad, tw + pad * 2, th + pad * 2), black)
		ddt.text_background_colour = black
		ddt.text((tx, ty), name, ColourRGBA(235, 235, 235, 255), 211, bg=black)

	def _wrap_at_separators(self, text: str, font: int, avail: float) -> list[str]:
		"""Break a strip row into lines no wider than ``avail``, only at its
		separators (so translated text of any length stays whole). A single
		part wider than ``avail`` gets a line to itself and is ellipsized."""
		if self.ddt.get_text_w(text, font) <= avail:
			return [text]
		sep = CRUMB_SEP if CRUMB_SEP in text else HINT_SEP
		lines: list[str] = []
		for part in text.split(sep):
			if lines and self.ddt.get_text_w(lines[-1] + sep + part, font) <= avail:
				lines[-1] += sep + part
			else:
				lines.append(part)
		return lines

	def _draw_hint_strip(self, root: Node, node: Node | None, hint: str) -> None:
		"""Floating strip naming where the focused cell sits in the layout
		(breadcrumb + how it is sized) with the next action. Sized to its text,
		up to the window width; rows that don't fit wrap at their separators.
		Bottom centre, moved to the top when the pointer is in the lower part
		of the window."""
		ddt = self.ddt
		scale = self.gui.scale
		ww, wh = self.tauon.window_size[0], self.tauon.window_size[1]
		rows: list[tuple[str, ColourRGBA, int]] = []
		if node is not None:
			rows.append((self._breadcrumb(root, node), ColourRGBA(225, 225, 225, 255), 211))
			note = self._size_note(root, node)
			if note:
				rows.append((note, alpha_mod(STACK_COLOUR, 255), 12))
		rows.append((hint, ColourRGBA(150, 150, 150, 255), 12))
		pad_x = round(14 * scale)
		pad_y = round(8 * scale)
		line_h = round(20 * scale)
		avail = ww - round(32 * scale) - pad_x * 2
		lines = [
			(line, colour, font, ddt.get_text_w(line, font))
			for text, colour, font in rows
			for line in self._wrap_at_separators(text, font, avail)
		]
		inner = min(avail, max(tw for *_rest, tw in lines))
		w = inner + pad_x * 2
		h = line_h * len(lines) + pad_y * 2
		x = round((ww - w) / 2)
		margin = round(16 * scale)
		y = wh - h - margin
		if self.tauon.inp.mouse_position[1] > wh * 0.6:
			y = round(52 * scale)
		ddt.rect((x, y, w, h), HINT_BACKGROUND)
		self._draw_frame((x, y, w, h), ColourRGBA(255, 255, 255, 25), 1)
		for i, (text, colour, font, _tw) in enumerate(lines):
			ddt.text((x + pad_x, y + pad_y + i * line_h + round(2 * scale)), text, colour, font,
				bg=HINT_BACKGROUND, max_w=inner)

	def _draw_boundary_line(self, orient: str, stack: "Stack", index: int) -> None:
		"""Solid red line over a resize boundary's hit zone, spanning the full
		extent of the two segments that share it. Red is the green hover
		highlight colour (170, 225, 90) with its hue rotated to 0 — same
		saturation and value — so the drag affordance stays visually related to
		the segment highlight while clearly meaning "this edge drags"."""
		ddt = self.ddt
		scale = self.gui.scale
		child = stack.children[index]
		sx, sy, sw, sh = child.slot_rect
		x, y, w, h = stack.rect
		red = ColourRGBA(225, 90, 90, 255)
		thick = max(1, round(3 * scale))
		inset = round(5 * scale)  # shorten the line by 5px on each end
		if orient == "v":
			ly = round(sy + sh - thick / 2)
			ddt.rect((x + inset, ly, w - inset * 2, thick), red)
		else:
			lx = round(sx + sw - thick / 2)
			ddt.rect((lx, y + inset, thick, h - inset * 2), red)

	def _draw_widget_labels(self, root: Node) -> None:
		"""Name tag in the top-left corner of every widget segment (edit mode),
		in the same style as the album-art hover metadata tags."""
		ddt = self.ddt
		scale = self.gui.scale
		pad = round(6 * scale)
		tag_h = round(18 * scale)
		for lf in iter_visible_leaves(root):
			if lf.widget is None or not lf.widget.edit_label:
				continue
			x, y, w, h = lf.rect
			if w < 50 * scale or h < tag_h + pad * 2:
				continue
			name = _(lf.widget.name)
			tag_w = min(ddt.get_text_w(name, 12) + round(12 * scale), round(w) - pad * 2)
			xx = round(x) + pad
			yy = round(y) + pad
			ddt.rect_a((xx, yy), (tag_w, tag_h), ColourRGBA(8, 8, 8, 255))
			ddt.text((xx + round(6 * scale), yy), name, ColourRGBA(200, 200, 200, 255), 12,
				bg=ColourRGBA(30, 30, 30, 255), max_w=tag_w - round(10 * scale))
