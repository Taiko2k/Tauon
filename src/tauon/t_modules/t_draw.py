"""Tauon Music Box - Basic Drawing and Text Drawing Functions Module"""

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

import io
import logging
import math
import re
import time
from collections import OrderedDict
from typing import TYPE_CHECKING

from PIL import Image, ImageFilter

from tauon.t_modules import t_native as sdl3
from tauon.t_modules.t_enums import TextAnchor
from tauon.t_modules.t_extra import ColourRGBA, Timer, alpha_blend, coll_rect
from tauon.t_modules.t_image import ImageData

if TYPE_CHECKING:
	from io import BytesIO

	from tauon.t_modules.t_main import Tauon

try:
	from jxlpy import JXLImagePlugin

	logging.info("Found jxlpy for JPEG XL support")
except ImportError as e:
	# Also covers a jxlpy built against an older libjxl
	logging.warning(f"Unable to import jxlpy, JPEG XL support will be disabled: {e}")
except Exception as e:
	logging.warning(f"Unknown error trying to import jxlpy, JPEG XL support will be disabled: {e}")


import sys

if sys.platform == "win32":
	import os

	os.environ["PANGOCAIRO_BACKEND"] = "fc"

import cairo
import gi

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Pango, PangoCairo

# Characters Pango starts a new paragraph at
_PARAGRAPH_BREAK = re.compile("[\n\r\u2029]")


def font_family_has_condensed(name: str) -> bool:
	"""Whether an installed family has a face narrower than normal width."""
	for family in PangoCairo.FontMap.get_default().list_families():
		if family.get_name() == name:
			return any(face.describe().get_stretch() < Pango.Stretch.NORMAL for face in family.list_faces())
	return False


class FontCatalogue:
	"""Installed families that can set the interface text: ones that draw Latin
	letters and digits themselves, leaving out hidden, symbol and other-script
	fonts. Checking every family takes around half a second, so step() does it
	a few at a time."""

	def __init__(self) -> None:
		self.families: list[tuple[str, bool]] = []  # (name, monospace), sorted by name
		self.done = False
		self._pending: list[Pango.FontFamily] | None = None
		self._context: Pango.Context | None = None

	def step(self, budget: float = 0.006) -> bool:
		"""Check families for up to budget seconds. Returns True once all are in."""
		if self.done:
			return True
		fontmap = PangoCairo.FontMap.get_default()
		if self._pending is None:
			self._pending = sorted(fontmap.list_families(), key=lambda f: f.get_name().casefold(), reverse=True)
			self._context = fontmap.create_context()
		end = time.perf_counter() + budget
		while self._pending and time.perf_counter() < end:
			family = self._pending.pop()
			name = family.get_name()
			if self._usable(fontmap, name):
				self.families.append((name, family.is_monospace()))
		if not self._pending:
			self.done = True
			self._context = None
		return self.done

	def _usable(self, fontmap: Pango.FontMap, name: str) -> bool:
		if name.startswith(".") or "," in name:
			return False
		# set_family, as a parsed string would read trailing words like "Roman" as a style
		desc = Pango.FontDescription()
		desc.set_family(name)
		desc.set_size(11 * Pango.SCALE)
		font = fontmap.load_font(self._context, desc)
		# A substitute coming back means the family can't be used by name
		if font is None or font.describe().get_family() != name:
			return False
		return all(font.has_char(c) for c in "Aa0")

# Font options a layout was set up for
_TEXT_DEFAULT = 0
_TEXT_SUBPIXEL = 1
_TEXT_GRAY = 2


class QuickThumbnail:
	def __init__(self, tauon: Tauon) -> None:
		self.ddt = tauon.ddt
		self.renderer = tauon.renderer
		self.items: list[QuickThumbnail] = []
		self.queue: list[QuickThumbnail] = []
		self.rect = sdl3.FRect(0.0, 0.0)
		self.texture = None
		self.surface = None
		self.size = 50
		self.alive = False
		self.url = None

	def destruct(self) -> None:
		if self.surface:
			self.surface = None
		if self.texture:
			sdl3.destroy_texture(self.texture)
			self.texture = None
		self.alive = False

	def read_and_thumbnail(self, f: str, width: int, height: int) -> None:
		g = io.BytesIO()
		g.seek(0)
		im = Image.open(f)
		im.thumbnail((width, height), Image.Resampling.LANCZOS)
		im.save(g, "PNG")
		g.seek(0)
		self.surface = self.ddt.load_image(g)
		# self.items.append(self)
		self.alive = True

	def prime(self) -> None:
		texture = sdl3.create_texture_from_surface(self.renderer, self.surface)
		self.surface = None
		self.rect.w, self.rect.h = sdl3.get_texture_size(texture)
		self.texture = texture

	def draw(self, x: int, y: int) -> bool | None:
		if len(self.items) > 30:
			img = self.items[0]
			img.destruct()
			self.items.remove(img)
		if not self.alive:
			if self not in self.queue:
				self.queue.append(self)
			return False
		if not self.texture:
			self.prime()
		self.rect.x = round(x)
		self.rect.y = round(y)
		sdl3.render_texture(self.renderer, self.texture, None, self.rect)

		return True


perf = Timer()


class TDraw:
	def __init__(self, renderer: sdl3.LP_SDL_Renderer) -> None:
		# All
		self.renderer = renderer
		self.scale = 1
		self.force_subpixel_text = False

		# Drawing
		self.sdlrect = sdl3.FRect(10.0, 10.0, 10.0, 10.0)

		# Text and Fonts
		self.source_rect = sdl3.FRect(0.0, 0.0, 0.0, 0.0)
		self.dest_rect = sdl3.FRect(0.0, 0.0, 0.0, 0.0)

		self.surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 0, 0)
		self.context = cairo.Context(self.surf)
		# self.layout is used for measurement (get_text_wh); self.draw_layout is a
		# persistent layout for the render path (and single-line measurement),
		# reused instead of allocating a fresh layout on every cache miss
		# (avoids GObject alloc + GC churn while scrolling).
		self.layout = PangoCairo.create_layout(self.context)
		self.draw_layout = PangoCairo.create_layout(self.context)
		# Text draw_layout holds, and the font options it was last targeted with
		# (_TEXT_DEFAULT, _TEXT_SUBPIXEL or _TEXT_GRAY). PangoCairo.update_layout
		# lays the text out again even when nothing changed, so a draw straight
		# after measuring skips it when the options match.
		self._draw_layout_text: str | None = None
		self._draw_layout_options: int | None = None
		# Measures with the draw path's subpixel font options (metrics are the same)
		self._subpixel_context: cairo.Context | None = None

		self.text_background_colour = ColourRGBA(0, 0, 0, 255)
		# When set, text is drawn twice: first in this colour one pixel lower
		# (a CSS-style text-shadow), then normally
		self.text_shadow: ColourRGBA | None = None
		# When set, (colour, radius px): a soft blurred halo of the text drawn
		# under it, like Aero's text glow, so text reads on bright surfaces
		self.text_glow: tuple[ColourRGBA, float] | None = None
		self._glow_cache: OrderedDict = OrderedDict()
		# When set, a blur radius in px: text is drawn as a soft, out-of-focus copy
		self.text_blur: float = 0
		# Opacity multiplier for text (and its glow and shadow), 0 to 1
		self.text_fade: float = 1.0
		# Fractional px added to text's y, for smooth motion (textures are linear filtered)
		self.text_y_offset: float = 0
		self._blur_cache: OrderedDict = OrderedDict()
		self.pretty_rect: tuple[int, int, int, int] | None = None
		self.real_bg: bool = False
		self.alpha_bg: bool = False
		self.force_gray: bool = False
		self.f_dict: dict[float, tuple[str, int, float]] = {}
		self.font_desc_cache: dict[float, Pango.FontDescription] = {}
		# Per font handle: (baseline Pango units, baseline px, cap height px), see font_metrics
		self._font_metrics_cache: dict[float, tuple[int, int, int]] = {}
		self._layout_baseline_units = 0  # set by get_y_offset
		# Rendered-text textures, in LRU order (oldest first).
		self.ttc: OrderedDict[
			tuple[int, str, int, int, int, int, int, int, int, int],
			list[sdl3.FRect | sdl3.LP_SDL_Texture | int | bool],
		] = OrderedDict()
		# The item cap is recomputed every frame (see new_frame) to fit the text
		# actually on screen rather than a fixed guess. The main UI and the track
		# list are counted separately because the track list re-renders on its own
		# cadence (only when gui.pl_update fires); the cap is their sum plus 50%
		# headroom.
		self._frame_text_draws = 0      # non-track-list cacheable draws this frame
		self._tracklist_text_draws = 0  # cacheable draws in the last track-list render
		self._counting_tracklist = False
		self.max_text_texture_cache_items = 0
		self.text_wh_cache: OrderedDict[tuple[str, int, int, bool], tuple[int, int]] = OrderedDict()
		self.max_text_wh_cache_items = 2048

		self.was_truncated = False

		self._locate_cache: dict[tuple[str, int], Pango.Layout] = {}
		self._geometry_layout: Pango.Layout | None = None

	def load_image(self, g: BytesIO) -> ImageData:
		with Image.open(g) as image:
			if image.mode != "RGBA":
				image = image.convert("RGBA")
			return ImageData(image.width, image.height, image.tobytes())

	def rect_s(self, rectangle: tuple[int, int, int, int], colour: ColourRGBA, thickness: int) -> None:
		sdl3.set_render_draw_color(self.renderer, colour.r, colour.g, colour.b, colour.a)
		x, y, w, h = (round(x) for x in rectangle)
		th = math.floor(thickness)
		self.sdlrect.x = x - th
		self.sdlrect.y = y - th
		self.sdlrect.w = th
		self.sdlrect.h = h + th
		sdl3.render_fill_rect(self.renderer, self.sdlrect)  # left
		self.sdlrect.x = x - th
		self.sdlrect.y = y + h
		self.sdlrect.w = w + th
		self.sdlrect.h = th
		sdl3.render_fill_rect(self.renderer, self.sdlrect)  # bottom
		self.sdlrect.x = x
		self.sdlrect.y = y - th
		self.sdlrect.w = w + th
		self.sdlrect.h = th
		sdl3.render_fill_rect(self.renderer, self.sdlrect)  # top
		self.sdlrect.x = x + w
		self.sdlrect.y = y
		self.sdlrect.w = th
		self.sdlrect.h = h + th
		sdl3.render_fill_rect(self.renderer, self.sdlrect)  # right

	def rect_si(self, rectangle: tuple[int, int, int, int], colour: ColourRGBA, thickness: int) -> None:
		sdl3.set_render_draw_color(self.renderer, colour.r, colour.g, colour.b, colour.a)
		x, y, w, h = (round(x) for x in rectangle)
		th = math.floor(thickness)
		self.sdlrect.x = x
		self.sdlrect.y = y
		self.sdlrect.w = th
		self.sdlrect.h = h
		sdl3.render_fill_rect(self.renderer, self.sdlrect)  # left
		self.sdlrect.x = x
		self.sdlrect.y = y + (h - th)
		self.sdlrect.w = w
		self.sdlrect.h = th
		sdl3.render_fill_rect(self.renderer, self.sdlrect)  # bottom
		self.sdlrect.x = x
		self.sdlrect.y = y
		self.sdlrect.w = w
		self.sdlrect.h = th
		sdl3.render_fill_rect(self.renderer, self.sdlrect)  # top
		self.sdlrect.x = x + (w - th)
		self.sdlrect.y = y
		self.sdlrect.w = th
		self.sdlrect.h = h
		sdl3.render_fill_rect(self.renderer, self.sdlrect)  # right

	def rect_a(self, location_xy: list[int], size_wh: list[int], colour: ColourRGBA) -> None:
		self.rect((location_xy[0], location_xy[1], size_wh[0], size_wh[1]), colour)

	def clear_rect(self, rectangle: tuple[int, int, int, int]) -> None:
		sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_NONE)
		sdl3.set_render_draw_color(self.renderer, 0, 0, 0, 0)

		self.sdlrect.x = float(rectangle[0])
		self.sdlrect.y = float(rectangle[1])
		self.sdlrect.w = float(rectangle[2])
		self.sdlrect.h = float(rectangle[3])

		sdl3.render_fill_rect(self.renderer, self.sdlrect)
		sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)

	def rect(self, rectangle: tuple[int, int, int, int], colour: ColourRGBA) -> None:
		sdl3.set_render_draw_color(self.renderer, colour.r, colour.g, colour.b, colour.a)

		self.sdlrect.x = float(rectangle[0])
		self.sdlrect.y = float(rectangle[1])
		self.sdlrect.w = float(rectangle[2])
		self.sdlrect.h = float(rectangle[3])

		# if fill:
		sdl3.render_fill_rect(self.renderer, self.sdlrect)
		# else:
		# 	sdl3.SDL_RenderDrawRect(self.renderer, self.sdlrect)

	def progress_fill(self, x: float, y: float, w: float, h: float, fraction: float, colour: ColourRGBA) -> int:
		"""Fill `fraction` of a bar in device pixels, the leading partial column
		faded in by how much of it is covered. Returns the whole-pixel width."""
		left = round(x)
		width = round(w)
		end = left + width * min(1.0, max(0.0, fraction))
		whole = math.floor(end)
		if whole > left:
			self.rect((left, y, whole - left, h), colour)
		edge = end - whole
		if edge > 0 and whole < left + width:
			self.rect((whole, y, 1, h), ColourRGBA(colour.r, colour.g, colour.b, round(colour.a * edge)))
		return whole - left

	def rect_abs(self, rectangle: tuple[int, int, int, int], colour: ColourRGBA) -> None:
		"""x1, y1, x2, y2"""
		sdl3.set_render_draw_color(self.renderer, colour.r, colour.g, colour.b, colour.a)

		x1 = min(rectangle[0], rectangle[2])
		y1 = min(rectangle[1], rectangle[3])
		x2 = max(rectangle[0], rectangle[2])
		y2 = max(rectangle[1], rectangle[3])
		self.sdlrect.x = float(x1)
		self.sdlrect.y = float(y1)
		self.sdlrect.w = float(x2-x1)
		self.sdlrect.h = float(y2-y1)

		# if fill:
		sdl3.render_fill_rect(self.renderer, self.sdlrect)
		# else:
		# 	sdl3.SDL_RenderDrawRect(self.renderer, self.sdlrect)

	def bordered_rect(
		self, rectangle: tuple[int, int, int, int], fill_colour: ColourRGBA, outer_colour: ColourRGBA, border_size: int
	) -> None:
		self.sdlrect.x = round(rectangle[0]) - border_size
		self.sdlrect.y = round(rectangle[1]) - border_size
		self.sdlrect.w = round(rectangle[2]) + border_size + border_size
		self.sdlrect.h = round(rectangle[3]) + border_size + border_size
		sdl3.set_render_draw_color(self.renderer, outer_colour.r, outer_colour.g, outer_colour.b, outer_colour.a)
		sdl3.render_fill_rect(self.renderer, self.sdlrect)
		self.sdlrect.x = round(rectangle[0])
		self.sdlrect.y = round(rectangle[1])
		self.sdlrect.w = round(rectangle[2])
		self.sdlrect.h = round(rectangle[3])
		sdl3.set_render_draw_color(self.renderer, fill_colour.r, fill_colour.g, fill_colour.b, fill_colour.a)
		sdl3.render_fill_rect(self.renderer, self.sdlrect)

	def line(self, x1: int, y1: int, x2: int, y2: int, colour: ColourRGBA) -> None:
		sdl3.set_render_draw_color(self.renderer, colour.r, colour.g, colour.b, colour.a)
		sdl3.render_line(self.renderer, round(x1), round(y1), round(x2), round(y2))

	def get_text_w(self, text: str, font: int, height: bool = False) -> int:
		x, y = self.get_text_wh(text, font, 3000)
		if height:
			return y
		return x

	def clear_text_cache(self) -> None:
		for so in self.ttc.values():
			sdl3.destroy_texture(so[1])

		self.ttc.clear()
		self.text_wh_cache.clear()
		for so in self._blur_cache.values():
			sdl3.destroy_texture(so[0])
		self._blur_cache.clear()

	def new_frame(self) -> None:
		"""Resize the text-texture cache to fit the text on screen.

		Called once at the start of each rendered frame. The cap is the number
		of cacheable text draws in the main UI last frame plus the track list's
		last render, with 50% headroom, so everything visible stays cached
		instead of thrashing against a fixed limit."""
		self.max_text_texture_cache_items = int((self._frame_text_draws + self._tracklist_text_draws) * 1.5)
		# Never carry a blur into the next frame if a draw was interrupted
		self.text_blur = 0
		self.text_fade = 1.0
		self.text_y_offset = 0
		self._frame_text_draws = 0
		self._counting_tracklist = False

	def begin_tracklist_count(self) -> None:
		"""Start counting track-list text draws separately (see new_frame)."""
		self._tracklist_text_draws = 0
		self._counting_tracklist = True

	def end_tracklist_count(self) -> None:
		self._counting_tracklist = False

	def prime_font(self, name: str, size: float, user_handle: float, offset: int = 0) -> None:
		self.f_dict[user_handle] = (name + " " + str(size * self.scale), offset, size * self.scale)
		self.font_desc_cache[user_handle] = Pango.FontDescription(self.f_dict[user_handle][0])
		self._font_metrics_cache.pop(user_handle, None)
		self.text_wh_cache.clear()

	def font_metrics(self, font: float) -> tuple[int, int, int]:
		"""(baseline in Pango units, baseline px, cap height px) for a font handle.

		The cap height is measured from a rendered H, so it includes hinting."""
		cached = self._font_metrics_cache.get(font)
		if cached is not None:
			return cached
		if font not in self.f_dict:
			return 0, round(13 * self.scale), round(10 * self.scale)

		layout = PangoCairo.create_layout(self.context)
		layout.set_font_description(self._font_description(font))
		layout.set_text("H", -1)
		w, h = layout.get_pixel_size()
		baseline_units = layout.get_baseline()
		baseline = round(baseline_units / Pango.SCALE)
		surf = cairo.ImageSurface(cairo.FORMAT_A8, max(1, w), max(1, h))
		context = cairo.Context(surf)
		PangoCairo.update_layout(context, layout)
		PangoCairo.show_layout(context, layout)
		surf.flush()
		data = surf.get_data()
		stride = surf.get_stride()
		top = None
		for row in range(min(baseline, h)):
			if max(data[row * stride: row * stride + w]) >= 128:
				top = row
				break
		surf.finish()
		if top is None:
			# Nothing over half coverage (tiny sizes): fall back to Pango's ink extents
			ink, _logical = layout.get_pixel_extents()
			top = ink.y
		result = (baseline_units, baseline, max(1, baseline - top))
		self._font_metrics_cache[font] = result
		return result

	def text_baseline(self, font: float, y: float, anchor: TextAnchor) -> int:
		"""The whole-pixel baseline text() uses for y under anchor. Exact halves
		round up the screen. LEGACY gives the baseline for text in the font itself."""
		baseline_units, baseline, cap = self.font_metrics(font)
		if anchor == TextAnchor.BASELINE:
			return math.ceil(y - 0.5)
		if anchor == TextAnchor.CAP:
			return math.ceil(y + cap - 0.5)
		if anchor == TextAnchor.MIDDLE:
			return math.ceil(y + cap / 2 - 0.5)
		return round(y) - round(round(baseline_units / 1000) - 13 * self.scale) + baseline

	def cap_height(self, font: float) -> int:
		return self.font_metrics(font)[2]

	def caps_span(self, font: float, baseline: int, height: float) -> int:
		"""Top of a band `height` tall centred on the capitals of text on baseline."""
		return math.ceil(baseline - self.cap_height(font) / 2 - height / 2 - 0.5)

	def caret_span(self, font: float, baseline: int) -> tuple[int, int]:
		"""(top, height) of a text caret: the cap height plus a margin above and below."""
		cap = self.cap_height(font)
		pad = max(1, round(cap * 0.2))
		return baseline - cap - pad, cap + pad * 2

	def legacy_top_room(self, font: float) -> int:
		"""How far a LEGACY text texture for font reaches above its y."""
		baseline_units, baseline, _cap = self.font_metrics(font)
		return baseline - self.text_baseline(font, 0, TextAnchor.LEGACY)

	def _font_description(self, font: int) -> Pango.FontDescription:
		cached = self.font_desc_cache.get(font)
		if cached is not None:
			return cached

		font_description = Pango.FontDescription(self.f_dict[font][0])
		self.font_desc_cache[font] = font_description
		return font_description

	def _measure_context(self) -> cairo.Context:
		if not self.force_subpixel_text:
			return self.context
		if self._subpixel_context is None:
			context = cairo.Context(self.surf)
			options = context.get_font_options()
			options.set_antialias(cairo.ANTIALIAS_SUBPIXEL)
			context.set_font_options(options)
			self._subpixel_context = context
		return self._subpixel_context

	def get_text_wh(self, text: str, font: int, max_x: int, wrap: bool = False, line_gap: int = 0) -> tuple[int, int] | None:
		"""line_gap: extra pixels between wrapped rows (room for furigana)."""
		cache_key = (text, font, max_x, wrap, line_gap)
		cached = self.text_wh_cache.get(cache_key)
		if cached is not None:
			self.text_wh_cache.move_to_end(cache_key)
			return cached

		if not wrap and not line_gap and not _PARAGRAPH_BREAK.search(text):
			# Measure on draw_layout set up as the draw path will use it, so a cache
			# miss draw reuses this layout. Paragraph breaks are excluded: there the
			# draw path's height of -1 measures differently from the height of 0 here.
			layout = self.draw_layout
			options = _TEXT_SUBPIXEL if self.force_subpixel_text else _TEXT_DEFAULT
			if self._draw_layout_options != options:
				PangoCairo.update_layout(self._measure_context(), layout)
				self._draw_layout_options = options
			layout.set_auto_dir(False)
			layout.set_spacing(0)
			layout.set_alignment(Pango.Alignment.LEFT)
			layout.set_ellipsize(Pango.EllipsizeMode.END)
			layout.set_width(max_x * Pango.SCALE)
			layout.set_height(-1)
			layout.set_font_description(self._font_description(font))
			try:
				layout.set_text(text, -1)
				self._draw_layout_text = text
			except Exception:
				logging.exception(f"Exception in get_text_wh for: {text}")
				layout.set_text(text.encode("utf-8", "replace").decode("utf-8"), -1)
				self._draw_layout_text = None
			result = layout.get_pixel_size()
			self.text_wh_cache[cache_key] = result
			if len(self.text_wh_cache) > self.max_text_wh_cache_items:
				self.text_wh_cache.popitem(last=False)
			return result

		self.layout.set_font_description(self._font_description(font))
		self.layout.set_ellipsize(Pango.EllipsizeMode.END)
		self.layout.set_width(max_x * Pango.SCALE)
		self.layout.set_spacing(round(line_gap) * Pango.SCALE)
		if wrap:
			self.layout.set_wrap(Pango.WrapMode.WORD_CHAR)
			self.layout.set_height(20000 * Pango.SCALE)
		else:
			self.layout.set_height(0)

		try:
			self.layout.set_text(text, -1)
		except Exception:
			logging.exception(f"Exception in get_text_wh for: {text}")
			self.layout.set_text(text.encode("utf-8", "replace").decode("utf-8"), -1)

		result = self.layout.get_pixel_size()
		if cache_key is not None:
			self.text_wh_cache[cache_key] = result
			if len(self.text_wh_cache) > self.max_text_wh_cache_items:
				self.text_wh_cache.popitem(last=False)
		return result

	def get_y_offset(self, text: str, font: int, max_x: int, wrap: bool = False) -> int:
		"""HACKY"""
		self.layout.set_spacing(0)
		self.layout.set_font_description(self._font_description(font))
		self.layout.set_ellipsize(Pango.EllipsizeMode.END)
		self.layout.set_width(max_x * Pango.SCALE)
		if wrap:
			self.layout.set_height(20000 * Pango.SCALE)
		else:
			self.layout.set_height(0)

		try:
			self.layout.set_text(text, -1)
		except Exception:
			logging.exception(f"Exception in get_y_offset for: {text}")
			self.layout.set_text(text.encode("utf-8", "replace").decode("utf-8"), -1)

		self._layout_baseline_units = self.layout.get_baseline()
		y_off = self._layout_baseline_units / 1000
		y_off = round(round(y_off) - 13 * self.scale)  # 13 for compat with way text position used to work

		return y_off

	def __render_text(self, key: dict, x: int, y: int, range_top: int, range_height: int, align: int) -> None:
		sd = key

		if sd[3]:
			self.was_truncated = True

		# Callers reset y on every draw, so the shift doesn't accumulate
		sd[0].y += self.text_y_offset

		if align == 1:
			sd[0].x = round(x) - sd[0].w

		elif align == 2:
			sd[0].x -= int(sd[0].w / 2)

		if range_height is not None and range_height < sd[0].h:
			if range_top < 0:
				range_top = 0

			if range_top > sd[0].h - range_height:
				range_top = sd[0].h - range_height

			self.source_rect.y = round(range_top)
			self.source_rect.w = sd[0].w
			self.source_rect.h = round(range_height)

			self.dest_rect.x = sd[0].x
			self.dest_rect.y = sd[0].y
			self.dest_rect.w = sd[0].w
			self.dest_rect.h = round(range_height)

			# sdl3.SDL_RenderCopyEx(self.renderer, sd[1], self.source_rect, self.dest_rect, 0, None, 0)
			sdl3.render_texture(self.renderer, sd[1], self.source_rect, self.dest_rect)
			return

		sdl3.render_texture(self.renderer, sd[1], None, sd[0])

	def __draw_text_cairo(
		self,
		location: list[int],
		text: str,
		colour: ColourRGBA,
		font: int,
		max_x: int,
		bg: ColourRGBA,
		align: int = 0,
		max_y: int | None = None,
		wrap: bool = False,
		range_top: int = 0,
		range_height: int | None = None,
		real_bg: bool = False,
		key: tuple[int, str, int, int, int, int, int, int, int, int] | None = None,
		centre: bool = False,
		line_gap: int = 0,
		baseline: int | None = None,
	) -> int:
		"""baseline: when set, where the text's baseline goes, in place of location's y."""
		# perf.set()
		force_cache = False
		if key:
			force_cache = True

		self.was_truncated = False

		# Slack past max_x before ellipsizing; callers' widths are tuned to it.
		max_x += 12
		max_x = round(max_x)

		alpha_bg = self.alpha_bg
		force_gray = self.force_gray
		# real_bg = True

		if bg.a < 246:
			alpha_bg = True
			force_gray = True

		x = round(location[0])
		y = round(location[1])

		if self.pretty_rect:
			w, h = self.get_text_wh(text, font, max_x, wrap, line_gap)
			quick_box = [x, y if baseline is None else baseline - self.font_metrics(font)[1], w, h]

			if align == 1:
				quick_box[0] = x - quick_box[2]
			elif align == 2:
				quick_box[0] -= int(quick_box[2] / 2)

			if coll_rect(self.pretty_rect, quick_box):
				# self.rect_r(quick_box, [0, 0, 0, 100], True)
				# if self.real_bg:
				# real_bg = True
				alpha_bg = True
			else:
				# Off the image only the caller's blanket alpha_bg is dropped; a see-through
				# background still needs transparent text
				alpha_bg = bg.a < 246

		if alpha_bg:
			bg = ColourRGBA(0, 0, 0, 0)

		if max_y is not None:
			max_y = round(max_y)

		if len(text) == 0:
			return 0

		if key is None:
			key = (max_x, text, font, colour.r, colour.g, colour.b, colour.a, bg.r, bg.g, bg.b)
			if centre:
				key = (*key, "centre")
			if line_gap:
				key = (*key, "gap", line_gap)

		if not real_bg or force_cache:
			if self._counting_tracklist:
				self._tracklist_text_draws += 1
			else:
				self._frame_text_draws += 1
			sd = self.ttc.get(key)
			if sd:
				sd[0].x = round(x)
				sd[0].y = round(y) - sd[2] if baseline is None else baseline - sd[4]

				self.__render_text(sd, x, y, range_top, range_height, align)
				self.ttc.move_to_end(key)

				if wrap:
					return sd[0].h
				return sd[0].w

		if not self.pretty_rect:  # Would have already done this if True
			w, h = self.get_text_wh(text, font, max_x, wrap, line_gap)

		if w < 1:
			return 0

		h += 4  # Compensate for characters that drop past the baseline, Pango doesn't seem to allow for this

		if wrap:
			w = max_x + 1

		if font not in self.f_dict:
			logging.info(f"Font not loaded: {font!s}")
			return 10

		data: bytearray | None = None
		surf = None
		context = None
		layout = None
		c = None
		y_off = 0
		text_baseline = 0

		try:
			if real_bg:
				box_y = y - self.get_y_offset(text, font, max_x, wrap)
				if baseline is not None:
					box_y = baseline - round(self._layout_baseline_units / Pango.SCALE)
				box = sdl3.Rect(x, box_y, w, h)

				if align == 1:
					box.x = x - box.w
				elif align == 2:
					box.x -= int(box.w / 2)

				pixels, pitch = sdl3.read_render_pixels(self.renderer, box, alpha_bg)
				data = bytearray(pixels)
			else:
				pitch = w * 4
				data = bytearray(pitch * h)

			if alpha_bg:
				surf = cairo.ImageSurface.create_for_data(data, cairo.FORMAT_ARGB32, w, h, pitch)
			else:
				surf = cairo.ImageSurface.create_for_data(data, cairo.FORMAT_RGB24, w, h, pitch)

			context = cairo.Context(surf)

			if force_gray:
				options = context.get_font_options()
				options.set_antialias(cairo.ANTIALIAS_GRAY)
				options.set_hint_style(cairo.HINT_STYLE_SLIGHT)
				context.set_font_options(options)
				layout_options = _TEXT_GRAY
			elif self.force_subpixel_text:
				options = context.get_font_options()
				# options.set_antialias(cairo.ANTIALIAS_NONE)
				# options.set_antialias(cairo.ANTIALIAS_GRAY)
				options.set_antialias(cairo.ANTIALIAS_SUBPIXEL)
				context.set_font_options(options)
				layout_options = _TEXT_SUBPIXEL
			else:
				layout_options = _TEXT_DEFAULT

			layout = self.draw_layout
			if self._draw_layout_options != layout_options:
				PangoCairo.update_layout(context, layout)
				self._draw_layout_options = layout_options
			layout.set_auto_dir(False)
			layout.set_spacing(round(line_gap) * Pango.SCALE)
			if wrap:
				layout.set_wrap(Pango.WrapMode.WORD_CHAR)
			# Centres each wrapped line in the full width; the layout is shared, so always reset
			layout.set_alignment(Pango.Alignment.CENTER if centre else Pango.Alignment.LEFT)

			if max_y is not None:
				layout.set_ellipsize(Pango.EllipsizeMode.END)
				layout.set_width(max_x * Pango.SCALE)
				layout.set_height(max_y * Pango.SCALE)
			else:
				layout.set_ellipsize(Pango.EllipsizeMode.END)
				layout.set_width(max_x * Pango.SCALE)

				# Set the height once: any change discards the measured layout
				if wrap:  # Compensate for height measurement being 1-2 lines too short. Pango bug?
					layout.set_height(h * Pango.SCALE + round(400000 * self.scale))
				else:
					layout.set_height(-1)

			# Attributes don't seem to be implemented in gi?
			# attrs = Pango.AttrList()
			# attrs.insert(Pango.Attribute(Pango.Underline.SINGLE))
			# layout.set_attributes(attrs)

			context.rectangle(0, 0, w, h)

			if not real_bg and not alpha_bg:
				context.set_source_rgb(bg.r / 255, bg.g / 255, bg.b / 255)
				# context.set_source_rgba(0, 0, 0, 0)
				context.fill()

			context.set_source_rgba(colour.r / 255, colour.g / 255, colour.b / 255, colour.a / 255)

			# desc = Pango.FontDescription(self.f_dict[font][0])
			# desc.set_family("Arial")

			layout.set_font_description(self._font_description(font))

			# Pango re-lays out on every set_text, even with the same text
			if self._draw_layout_text != text:
				try:
					layout.set_text(text, -1)
					self._draw_layout_text = text
				except Exception:
					logging.exception(f"Text error on text: {text}")
					layout.set_text(text.encode("utf-8", "replace").decode(), -1)
					self._draw_layout_text = None

			# logging.info(layout.get_direction(0))

			baseline_units = layout.get_baseline()
			y_off = baseline_units / 1000
			y_off = round(round(y_off) - 13 * self.scale)  # 13 for compat with way text position used to work
			text_baseline = round(baseline_units / Pango.SCALE)

			PangoCairo.show_layout(context, layout)

			# A second, partial-strength pass over the translucent path boosts
			# partial-coverage AA edge pixels (adding weight without touching
			# metrics); 0.25 alpha keeps it subtle rather than a full re-draw
			if force_gray:
				context.set_source_rgba(colour.r / 255, colour.g / 255, colour.b / 255, 0.25)
				PangoCairo.show_layout(context, layout)

			self.was_truncated = layout.is_ellipsized()
			surf.flush()
			surf.finish()
			surf = None
			layout = None
			context = None
			colour_key = (bg.r, bg.g, bg.b) if not real_bg and not alpha_bg else None
			c = sdl3.create_texture_from_cairo(self.renderer, w, h, pitch, data, alpha_bg, colour_key)

			if alpha_bg:
				blend_mode = sdl3.compose_custom_blend_mode(
					sdl3.SDL_BLENDFACTOR_ONE,
					sdl3.SDL_BLENDFACTOR_ONE_MINUS_SRC_ALPHA,
					sdl3.SDL_BLENDOPERATION_ADD,
					sdl3.SDL_BLENDFACTOR_ONE,
					sdl3.SDL_BLENDFACTOR_ONE_MINUS_SRC_ALPHA,
					sdl3.SDL_BLENDOPERATION_ADD,
				)
				sdl3.set_texture_blend_mode(c, blend_mode)
		finally:
			layout = None
			context = None
			if surf is not None:
				surf.finish()
			data = None

		dst = sdl3.FRect(round(x), round(y))
		dst.w = round(w)
		dst.h = round(h)
		dst.y = round(y) - y_off if baseline is None else baseline - text_baseline

		pack = [dst, c, y_off, self.was_truncated, text_baseline]
		texture_cached = False

		try:
			self.__render_text(pack, x, y, range_top, range_height, align)

			# Don't cache if using real background data
			if not real_bg:
				self.ttc[key] = pack
				texture_cached = True
				while self.ttc and len(self.ttc) > self.max_text_texture_cache_items:
					old_key, so = self.ttc.popitem(last=False)
					sdl3.destroy_texture(so[1])
		finally:
			if c is not None and not texture_cached:
				sdl3.destroy_texture(c)

		if wrap:
			return dst.h
		return dst.w

	def text(
		self,
		location: list[int],
		text: str,
		colour: ColourRGBA,
		font: int,
		max_w: int = 4000,
		bg: ColourRGBA | None = None,
		range_top: int = 0,
		range_height: int | None = None,
		real_bg: bool = False,
		key: tuple[int, str, int, int, int, int, int, int, int, int] | None = None,
		line_gap: int = 0,
		anchor: TextAnchor = TextAnchor.LEGACY,
	) -> int | None:
		"""line_gap: extra pixels between wrapped rows (align 4 and 5 only).
		anchor: what location's y means; wrapped text anchors on its first line."""
		# logging.info((text, font))

		if not text:
			return 0

		baseline = None if anchor == TextAnchor.LEGACY else self.text_baseline(font, location[1], anchor)

		max_w = max(1, max_w)

		if bg is None:
			bg = self.text_background_colour

		fade = max(0.0, self.text_fade)
		if fade < 1:
			colour = ColourRGBA(colour.r, colour.g, colour.b, round(colour.a * fade))

		if self.text_blur > 0:
			return self.__draw_text_blurred(location, text, colour, font, max_w, line_gap, self.text_blur, baseline)

		# Under everything: the glow, then the shadow (neither drawn for the other)
		glow = self.text_glow
		if glow is not None and (len(location) < 3 or location[2] in (0, 1, 2)):
			align = location[2] if len(location) > 2 else 0
			glow_colour, radius = glow
			if fade < 1:
				glow_colour = ColourRGBA(glow_colour.r, glow_colour.g, glow_colour.b, round(glow_colour.a * fade))
			self.__draw_text_glow(location[0], location[1], text, font, max_w, align, glow_colour, radius, baseline)
		if self.text_shadow is not None:
			shadow = self.text_shadow
			self.text_shadow = None
			self.text_glow = None
			try:
				drop = max(1, round(self.scale))
				self.text((location[0], location[1] + drop, *location[2:]), text, shadow, font,
					max_w, bg, range_top, range_height, real_bg, None, line_gap, anchor)
			finally:
				self.text_shadow = shadow
				self.text_glow = glow

		# Translucent text is blended into an opaque background; a clear one has no colour
		# to blend toward, so the text keeps its alpha and is drawn see-through
		if colour.a != 255 and bg.a:
			colour = alpha_blend(colour, bg)
			colour = ColourRGBA(colour.r, colour.g, colour.b, 255)
		align = 0
		if len(location) > 2:
			if location[2] == 1:
				align = 1
			if location[2] == 2:
				align = 2
			if location[2] in (4, 5):
				max_h = None
				if len(location) > 4:
					max_h = location[4]

				return self.__draw_text_cairo(
					location,
					text,
					colour,
					font,
					location[3],
					bg,
					max_y=max_h,
					wrap=True,
					range_top=range_top,
					range_height=range_height,
					centre=location[2] == 5,
					line_gap=line_gap,
					baseline=baseline,
				)

		return self.__draw_text_cairo(location, text, colour, font, max_w, bg, align, real_bg=real_bg, key=key, baseline=baseline)

	def __draw_text_blurred(
		self, location: list[int], text: str, colour: ColourRGBA, font: int, max_w: int, line_gap: int, radius: float,
		baseline: int | None = None,
	) -> int:
		"""text() under text_blur: the glyphs rasterised, blurred and drawn see-through."""
		align = location[2] if len(location) > 2 else 0
		wrap = align in (4, 5)
		max_x = round((location[3] if wrap else max_w) + 12)
		if not wrap:
			line_gap = 0
		key = (text, font, max_x, align, line_gap, colour.r, colour.g, colour.b, colour.a, round(radius * 4))
		b = self._blur_cache.get(key)
		if b is None:
			b = self.__make_text_blurred(text, font, max_x, wrap, align == 5, line_gap, colour, radius)
			if b is None:
				return 0
			self._blur_cache[key] = b
			while len(self._blur_cache) > 160:
				_k, old = self._blur_cache.popitem(last=False)
				sdl3.destroy_texture(old[0])
		else:
			self._blur_cache.move_to_end(key)
		tex, bw, bh, pad, y_off, w, h, text_baseline = b
		dx = round(location[0])
		if align == 1:
			dx -= w
		elif align == 2:
			dx -= int(w / 2)
		top = round(location[1]) - y_off if baseline is None else baseline - text_baseline
		sdl3.render_texture(self.renderer, tex, None, sdl3.FRect(dx - pad, top - pad + self.text_y_offset, bw, bh))
		return h if wrap else w

	def __make_text_blurred(
		self, text: str, font: int, max_x: int, wrap: bool, centre: bool, line_gap: int, colour: ColourRGBA, radius: float,
	):
		if font not in self.f_dict:
			return None
		wh = self.get_text_wh(text, font, max_x, wrap, line_gap)
		if not wh or wh[0] < 1:
			return None
		w, h = wh[0], wh[1] + 4
		if wrap:
			w = max_x + 1
		pad = math.ceil(radius * 2.5) + 1
		bw, bh = w + pad * 2, h + pad * 2
		surf = cairo.ImageSurface(cairo.FORMAT_A8, bw, bh)
		ctx = cairo.Context(surf)
		layout = PangoCairo.create_layout(ctx)
		layout.set_auto_dir(False)
		layout.set_font_description(self._font_description(font))
		layout.set_spacing(round(line_gap) * Pango.SCALE)
		layout.set_ellipsize(Pango.EllipsizeMode.END)
		layout.set_width(max_x * Pango.SCALE)
		if wrap:
			layout.set_wrap(Pango.WrapMode.WORD_CHAR)
			layout.set_height(h * Pango.SCALE + round(400000 * self.scale))
		else:
			layout.set_height(-1)
		layout.set_alignment(Pango.Alignment.CENTER if centre else Pango.Alignment.LEFT)
		layout.set_text(text.encode("utf-8", "replace").decode(), -1)
		y_off = round(round(layout.get_baseline() / 1000) - 13 * self.scale)
		text_baseline = round(layout.get_baseline() / Pango.SCALE)
		ctx.move_to(pad, pad)
		PangoCairo.show_layout(ctx, layout)
		surf.flush()
		mask = Image.frombuffer("L", (bw, bh), bytes(surf.get_data()), "raw", "L", surf.get_stride(), 1).copy()
		surf.finish()
		mask = mask.filter(ImageFilter.GaussianBlur(radius))
		k = colour.a / 255
		img = Image.new("RGBA", (bw, bh), (colour.r, colour.g, colour.b, 0))
		img.putalpha(mask.point(lambda v: min(255, round(v * k))))
		tex = sdl3.create_texture_from_rgba(self.renderer, bw, bh, img.tobytes())
		sdl3.set_texture_blend_mode(tex, sdl3.SDL_BLENDMODE_BLEND)
		# See __make_text_glow: never identity mods
		sdl3.set_texture_color_mod(tex, 255, 255, 254)
		return tex, bw, bh, pad, y_off, w, h, text_baseline

	def __draw_text_glow(self, x: float, y: float, text: str, font: int, max_w: int, align: int,
			colour: ColourRGBA, radius: float, baseline: int | None = None) -> None:
		"""The text_glow halo for one line of text, placed to match it."""
		max_x = round(max_w + 12)
		key = (max_x, text, font, colour.r, colour.g, colour.b, colour.a, round(radius * 4))
		g = self._glow_cache.get(key)
		if g is None:
			g = self.__make_text_glow(text, font, max_x, colour, radius)
			if g is None:
				return
			self._glow_cache[key] = g
			while len(self._glow_cache) > 64:
				_k, old = self._glow_cache.popitem(last=False)
				sdl3.destroy_texture(old[0])
		else:
			self._glow_cache.move_to_end(key)
		tex, gw, gh, pad, y_off, w, text_baseline = g
		dx = round(x)
		if align == 1:
			dx -= w
		elif align == 2:
			dx -= int(w / 2)
		top = round(y) - y_off if baseline is None else baseline - text_baseline
		sdl3.render_texture(self.renderer, tex, None, sdl3.FRect(dx - pad, top - pad + self.text_y_offset, gw, gh))

	def __make_text_glow(self, text: str, font: int, max_x: int, colour: ColourRGBA, radius: float):
		"""Rasterise the glyphs (thickened a little so the halo fills in behind
		thin strokes), blur them, and upload in the glow colour."""
		if font not in self.f_dict:
			return None
		wh = self.get_text_wh(text, font, max_x)
		if not wh or wh[0] < 1:
			return None
		w, h = wh[0], wh[1] + 4
		pad = math.ceil(radius * 2.5) + 1
		gw, gh = w + pad * 2, h + pad * 2
		surf = cairo.ImageSurface(cairo.FORMAT_A8, gw, gh)
		ctx = cairo.Context(surf)
		layout = PangoCairo.create_layout(ctx)
		layout.set_auto_dir(False)
		layout.set_font_description(self._font_description(font))
		layout.set_ellipsize(Pango.EllipsizeMode.END)
		layout.set_width(max_x * Pango.SCALE)
		layout.set_height(-1)
		layout.set_text(text.encode("utf-8", "replace").decode(), -1)
		y_off = round(round(layout.get_baseline() / 1000) - 13 * self.scale)
		text_baseline = round(layout.get_baseline() / Pango.SCALE)
		ctx.move_to(pad, pad)
		PangoCairo.layout_path(ctx, layout)
		ctx.set_line_width(max(1.0, radius * 0.8))
		ctx.set_line_join(cairo.LINE_JOIN_ROUND)
		ctx.stroke_preserve()
		ctx.fill()
		surf.flush()
		mask = Image.frombuffer("L", (gw, gh), bytes(surf.get_data()), "raw", "L", surf.get_stride(), 1).copy()
		surf.finish()
		mask = mask.filter(ImageFilter.GaussianBlur(radius))
		k = colour.a / 255
		img = Image.new("RGBA", (gw, gh), (colour.r, colour.g, colour.b, 0))
		img.putalpha(mask.point(lambda v: min(255, round(v * k))))
		tex = sdl3.create_texture_from_rgba(self.renderer, gw, gh, img.tobytes())
		sdl3.set_texture_blend_mode(tex, sdl3.SDL_BLENDMODE_BLEND)
		# Never identity mods: SDL's software renderer then writes opaque
		# alpha into transparent targets (the cached tracklist)
		sdl3.set_texture_color_mod(tex, 255, 255, 254)
		return tex, gw, gh, pad, y_off, w, text_baseline

	def get_wrapped_lines(self, text: str, font: int, max_x: int) -> list[str]:
		"""Preserve paragraph separators while splitting rendered lines."""
		return [line for line, line_y, line_height in self.get_wrapped_layout(text, font, max_x)]

	def get_wrapped_layout(self, text: str, font: int, max_x: float) -> list[tuple[str, int, int]]:
		"""Return rendered lines with their actual pixel positions and heights."""
		if font not in self.f_dict:
			logging.info(f"Font not loaded: {font!s}")
			return [(text, 0, max(1, round(18 * self.scale)))]

		max_x += 12
		max_x = round(max_x)

		layout = self.layout
		layout.set_auto_dir(False)
		layout.set_spacing(0)
		layout.set_font_description(self._font_description(font))
		layout.set_wrap(Pango.WrapMode.WORD_CHAR)
		layout.set_ellipsize(Pango.EllipsizeMode.NONE)
		layout.set_width(max_x * Pango.SCALE)
		layout.set_height(-1)

		encoded = text.encode("utf-8", "replace")
		layout.set_text(encoded.decode(), -1)
		lines = []
		previous_end = 0
		iterator = layout.get_iter()
		while True:
			line = iterator.get_line_readonly()
			end = line.start_index + line.length
			logical = iterator.get_line_extents()[1]
			top = round(logical.y / Pango.SCALE)
			bottom = round((logical.y + logical.height) / Pango.SCALE)
			lines.append((encoded[previous_end:end].decode(), top, max(1, bottom - top)))
			previous_end = end
			if not iterator.next_line():
				break
		return lines

	def wrapped_text_geometry(
		self, text: str, font: int, max_w: int, centre: bool, offsets: list[int], line_gap: int = 0,
	) -> tuple[list[tuple[int, int, int, int]], list[tuple[int, float]]] | None:
		"""Layout of text drawn by text() with align 4 or 5 and width max_w.

		Returns rows as (top, bottom, left, right) and, for each character
		offset, (row, x). All relative to the location given to text().
		"""
		if font not in self.f_dict:
			return None
		if self._geometry_layout is None:
			self._geometry_layout = PangoCairo.create_layout(self.context)
		layout = self._geometry_layout
		# Same settings as the wrapped path of __draw_text_cairo
		layout.set_auto_dir(False)
		layout.set_spacing(round(line_gap) * Pango.SCALE)
		layout.set_font_description(self._font_description(font))
		layout.set_wrap(Pango.WrapMode.WORD_CHAR)
		layout.set_ellipsize(Pango.EllipsizeMode.NONE)
		layout.set_alignment(Pango.Alignment.CENTER if centre else Pango.Alignment.LEFT)
		layout.set_width(round(max_w + 12) * Pango.SCALE)
		layout.set_height(-1)
		layout.set_text(text.encode("utf-8", "replace").decode(), -1)
		y_off = round(round(layout.get_baseline() / 1000) - 13 * self.scale)

		rows = []
		iterator = layout.get_iter()
		while True:
			logical = iterator.get_line_extents()[1]
			rows.append((
				round(logical.y / Pango.SCALE) - y_off,
				round((logical.y + logical.height) / Pango.SCALE) - y_off,
				round(logical.x / Pango.SCALE),
				round((logical.x + logical.width) / Pango.SCALE),
			))
			if not iterator.next_line():
				break

		positions = []
		for offset in offsets:
			index = len(text[:offset].encode("utf-8", "replace"))
			row = layout.index_to_line_x(index, False)[0]
			x = layout.index_to_pos(index).x / Pango.SCALE
			positions.append((min(max(row, 0), len(rows) - 1), x))
		return rows, positions

	def measure_and_locate(self, text: str, font: int, x_pixels: float, y_pixels: float = 0) -> tuple[float, int, bool]:
		"""this function is 100% Genuine Slop™
		provides a faster way of setting your cursor position based on mouse position"""
		key = (text, font)
		layout = self._locate_cache.get(key)
		if layout is None:
			layout = PangoCairo.create_layout(self.context)
			layout.set_font_description(self._font_description(font))
			layout.set_width(-1)
			layout.set_text(text, -1)
			self._locate_cache[key] = layout
			# simple bound so this doesn't grow forever
			if len(self._locate_cache) > 64:
				self._locate_cache.pop(next(iter(self._locate_cache)))

		full_w_pango, _ = layout.get_size()
		full_w_px = full_w_pango / Pango.SCALE

		inside, index, trailing = layout.xy_to_index(
			round(x_pixels * Pango.SCALE),
			round(y_pixels * Pango.SCALE),
		)
		char_index = len(text.encode()[:index].decode())

		return full_w_px, char_index, bool(trailing)
