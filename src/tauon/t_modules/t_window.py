# Tauon Music Box - secondary window scaffold
#
# Provides on-screen windows that render with their own SDL renderer, *in
# addition to* the main window, sharing the same draw stack.
#
# This is the shared foundation for any UI that needs to live in its own OS
# window rather than being clipped to the main window:
#
#   * Context menus that can extend past the edge of the main window. This
#     matters most on Wayland, where a client cannot position a top-level
#     window at arbitrary screen coordinates - menus must instead be popup
#     surfaces (xdg_popup) anchored to the parent, which the compositor keeps
#     on-screen by flipping/sliding near display edges.
#   * In future, mini-mode views drawn alongside the main window instead of
#     replacing it.
#
# Each SecondaryWindow owns:
#   * an SDL window (a popup/menu child of the main window, so the compositor
#     handles on-screen constraint for us, or a borderless top-level)
#   * its own SDL renderer
#   * its own TDraw instance, and therefore its own glyph/text cache
#
# Drawing code renders into a SecondaryWindow exactly as it renders into the
# main window, by using the window's `ddt`. Image assets are shared across
# renderers via their per-renderer lazy texture cache (see LoadImageAsset /
# WhiteModImageAsset in t_main).

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from tauon.t_modules import t_native as sdl3
from tauon.t_modules.t_draw import TDraw
from tauon.t_modules.t_extra import ColourRGBA

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon


def renderer_key(renderer: sdl3.LP_SDL_Renderer) -> int:
	"""Return the opaque native renderer identity used by texture caches."""
	return hash(renderer)


def fit_to_bounds(
	bounds: tuple[int, int, int, int],
	rect: tuple[int, int, int, int],
	alt_x: int | None = None,
	alt_y: int | None = None,
) -> tuple[int, int]:
	"""Move `rect` (x, y, w, h) so it sits inside `bounds`, preferring a flip.

	`alt_x`/`alt_y` are the mirrored positions on the other side of the anchor -
	what a menu flips to when it does not fit the way it naturally opens. An axis
	that overflows uses its alternative when that one fits, and otherwise slides
	back inside the bounds.
	"""
	def fit(v: int, size: int, lo: int, span: int, alt: int | None) -> int:
		if lo <= v and v + size <= lo + span:
			return v
		if alt is not None and lo <= alt and alt + size <= lo + span:
			return alt
		return max(lo, min(v, lo + span - size))

	x, y, w, h = rect
	bx, by, bw, bh = bounds
	return fit(int(x), int(w), bx, bw, alt_x), fit(int(y), int(h), by, bh, alt_y)


class SecondaryWindow:
	"""A borderless popup window with its own renderer and draw context."""

	def __init__(
		self, tauon: Tauon, *, popup: bool = True, transparent: bool = True, high_dpi: bool = True,
		focusable: bool = True, tooltip: bool = False,
	) -> None:
		self.tauon = tauon
		self.parent: sdl3.LP_SDL_Window = tauon.t_window
		self.popup = popup
		# A tooltip popup never takes input: the pointer passes through it to the
		# main window, so hovering under it does not end the hover that shows it.
		self.tooltip = tooltip
		self.transparent = transparent
		self.high_dpi = high_dpi
		# A non-focusable window never steals keyboard focus from the parent, so
		# the main window stays focused and keeps receiving keyboard input while
		# the popup is up. Mouse focus is independent and still follows the
		# pointer, so the popup still gets its own mouse events. This is what a
		# context menu wants.
		self.focusable = focusable

		self.window: sdl3.LP_SDL_Window | None = None
		self.renderer: sdl3.LP_SDL_Renderer | None = None
		self.ddt: TDraw | None = None

		# All public sizes/positions are in *content pixels* - the same space the
		# main window draws in (gui.scale baked in, matching tauon.window_size).
		# SDL window sizing/positioning and mouse-motion events are in logical
		# *points*, so we convert through the parent window's pixel/point ratio.
		# `scale` is pixels-per-point; the input router multiplies popup event
		# coordinates by it to recover content-pixel coordinates.
		self.scale = 1.0
		self.w = 0
		self.h = 0
		self.pos: tuple[int, int] = (0, 0)
		# Last pointer position seen inside this window, in its own content
		# pixels (window-local). The menu hit-tests against this; it is kept
		# entirely separate from the main window's mouse position.
		self.last_local: tuple[int, int] = (0, 0)
		self.visible = False

	# --- lifecycle -------------------------------------------------------

	def _refresh_scale(self) -> None:
		pt_w, _pt_h = sdl3.get_window_size(self.parent)
		px_w, _px_h = sdl3.get_window_size_in_pixels(self.parent)
		if self.high_dpi and pt_w > 0:
			self.scale = px_w / pt_w
		else:
			self.scale = 1.0

	def usable_bounds(self) -> tuple[int, int, int, int] | None:
		"""Area this window should stay inside, in content pixels relative to the parent.

		This is the display's *usable* area - what is left after the macOS Dock
		and menu bar, or the Windows taskbar - so a menu opened near the bottom of
		the screen is placed above the Dock instead of running underneath it (the
		Dock sits at a higher window level, so it draws over the popup).

		Returns None when the platform places popups itself: on Wayland a popup is
		an xdg_popup that the compositor already constrains to the display, and
		window positions are not queryable there anyway.
		"""
		if sdl3.get_current_video_driver() == b"wayland":
			return None

		# A fullscreen window covers the reserved strips (the Dock hides itself),
		# so constrain against the whole display rather than the usable area.
		fullscreen = bool(sdl3.get_window_flags(self.parent) & sdl3.SDL_WINDOW_FULLSCREEN)
		get_bounds = sdl3.get_display_bounds if fullscreen else sdl3.get_display_usable_bounds
		rect = get_bounds(self.parent)
		if rect is None:
			return None

		# Display bounds are in points and global; popup offsets are in content
		# pixels relative to the parent window's top-left.
		self._refresh_scale()
		wx, wy = sdl3.get_window_position(self.parent)
		return (
			int((rect.x - wx) * self.scale),
			int((rect.y - wy) * self.scale),
			int(rect.w * self.scale),
			int(rect.h * self.scale),
		)

	def _to_points(self, value: int) -> int:
		return int(round(value / self.scale)) if self.scale else int(value)

	def _create(self, w: int, h: int, offset_x: int, offset_y: int) -> bool:
		flags = 0
		if self.high_dpi:
			flags |= sdl3.SDL_WINDOW_HIGH_PIXEL_DENSITY
		if self.transparent:
			flags |= sdl3.SDL_WINDOW_TRANSPARENT
		if not self.focusable:
			flags |= sdl3.SDL_WINDOW_NOT_FOCUSABLE

		if self.popup:
			# POPUP_MENU maps to xdg_popup on Wayland: the position is an offset
			# relative to the parent window, and the compositor constrains it to
			# the display (flipping/sliding near edges) - which is exactly the
			# edge handling we want, against the real screen rather than the
			# main window bounds.
			flags |= sdl3.SDL_WINDOW_TOOLTIP if self.tooltip else sdl3.SDL_WINDOW_POPUP_MENU
			self.window = sdl3.create_popup_window(
				self.parent, self._to_points(offset_x), self._to_points(offset_y),
				self._to_points(w), self._to_points(h), flags,
			)
		else:
			flags |= sdl3.SDL_WINDOW_BORDERLESS | sdl3.SDL_WINDOW_RESIZABLE
			self.window = sdl3.create_window("Tauon", self._to_points(w), self._to_points(h), flags)

		if not self.window:
			logging.error(f"SecondaryWindow: failed to create window - {sdl3.get_error()}")
			return False

		self.renderer = sdl3.create_renderer(self.window, None)
		if not self.renderer:
			logging.error(f"SecondaryWindow: failed to create renderer - {sdl3.get_error()}")
			sdl3.destroy_window(self.window)
			self.window = None
			return False

		sdl3.set_render_draw_blend_mode(self.renderer, sdl3.SDL_BLENDMODE_BLEND)

		self.ddt = TDraw(self.renderer)
		self.ddt.scale = self.tauon.ddt.scale
		# Share the main context's font registry. Font handles (e.g. 412) are
		# primed once on the main ddt via prime_font(); the spec strings are
		# renderer-independent, and these dicts are mutated in place on rescale,
		# so sharing the references keeps the popup's fonts in sync for free.
		self.ddt.f_dict = self.tauon.ddt.f_dict
		self.ddt.font_desc_cache = self.tauon.ddt.font_desc_cache
		self.ddt._font_metrics_cache = self.tauon.ddt._font_metrics_cache

		self.w = int(w)
		self.h = int(h)
		return True

	def show(self, w: int, h: int, offset_x: int, offset_y: int) -> bool:
		"""Create-or-resize the window, position it relative to the parent, show it.

		`w`/`h`/`offset_x`/`offset_y` are in content pixels; offsets are relative
		to the parent window's top-left, matching Wayland popup anchor semantics.
		"""
		self._refresh_scale()

		if self.window is None:
			if not self._create(w, h, offset_x, offset_y):
				return False
			self.pos = (int(offset_x), int(offset_y))
		else:
			# Only touch geometry when it actually changes: Wayland restricts
			# moving/resizing popup surfaces after they are mapped.
			if (int(w), int(h)) != (self.w, self.h):
				sdl3.set_window_size(self.window, self._to_points(w), self._to_points(h))
				self.w = int(w)
				self.h = int(h)
			if (int(offset_x), int(offset_y)) != self.pos:
				sdl3.set_window_position(self.window, self._to_points(offset_x), self._to_points(offset_y))
				self.pos = (int(offset_x), int(offset_y))

		if self.ddt is not None:
			self.ddt.scale = self.tauon.ddt.scale

		# Only show on the visible transition: re-showing every frame re-grabs
		# input focus and churns window state.
		if not self.visible:
			# Seed the pointer to the popup's top-left until real motion arrives.
			self.last_local = (0, 0)
			sdl3.show_window(self.window)
			self.visible = True
		return True

	def _release_input_grab(self) -> None:
		"""Release the global mouse capture.

		capture_mouse is a *global* capture (not tied to this window), which
		SDL acquires during window operations such as resizing. Destroying the
		window does NOT release it, so it must be released explicitly or the OS
		keeps routing all mouse events to this window and the main window goes
		unresponsive.
		"""
		# A tooltip never takes the capture, and releasing it would break a drag
		# in the main window.
		if self.tooltip:
			return
		# SDL popup windows cannot own a per-window mouse grab. Attempting to
		# release one raises "Operation invalid on popup windows" on macOS.
		sdl3.capture_mouse(False)

	def hide(self) -> None:
		if self.window is not None and self.visible:
			self._release_input_grab()
			sdl3.hide_window(self.window)
			# Hiding does not reliably hand input focus back to the parent, so
			# raise it explicitly.
			if not self.tooltip:
				sdl3.raise_window(self.parent)
		self.visible = False

	def destroy(self) -> None:
		self._release_input_grab()
		if self.renderer is not None:
			sdl3.destroy_renderer(self.renderer)
			self.renderer = None
		if self.window is not None:
			sdl3.destroy_window(self.window)
			self.window = None
		self.ddt = None
		self.visible = False

	# --- per-frame drawing ----------------------------------------------

	def begin_frame(self, clear: ColourRGBA = ColourRGBA(0, 0, 0, 0)) -> None:
		"""Make this window's renderer current and clear it."""
		sdl3.set_render_target(self.renderer, None)
		sdl3.set_render_draw_color(self.renderer, clear.r, clear.g, clear.b, clear.a)
		sdl3.render_clear(self.renderer)
		if self.ddt is not None:
			self.ddt.new_frame()

	def end_frame(self) -> None:
		sdl3.render_present(self.renderer)

	def window_id(self) -> int:
		if self.window is None:
			return 0
		return sdl3.get_window_id(self.window)
