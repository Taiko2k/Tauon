# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""Drag tracks out of Tauon into other apps on Windows (#562).

SDL can take drops but can't start a drag. When an internal track drag
leaves the window with the button held, start() hands the tracks' files to
the launcher (src/tauon_native/windows_drag.cpp), which runs the shell's
modal drag loop until they're dropped. Tauon doesn't draw meanwhile.

Local files only, as on the other platforms; the drag can't come back in as
an internal drag.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from tauon.t_modules import t_native as sdl3
from tauon.t_modules.t_macos_drag import dragged_track_paths

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon

# SDL reports a drop back on Tauon after the modal loop returns
OWN_DROP_GRACE = 2.0


class WindowsDragOut:
	"""Hands an internal track drag to the shell once it leaves the window"""

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.unavailable = sdl3.windows_drag_start is None
		self.ended_at = -OWN_DROP_GRACE
		# The drag starts next frame; this one is drawn with the internal drag ended
		self.pending = False

	def start(self) -> bool:
		"""Drag the selected tracks' files until they're dropped; True if the drag ran.
		The first call only ends the internal drag and sets pending, so the frame the
		window freezes on shows no drag icon or drop indicators."""
		start_native = sdl3.windows_drag_start
		if self.unavailable or start_native is None:
			return False
		paths = dragged_track_paths(self.tauon)
		if not paths:
			return False
		hwnd = sdl3.get_window_pointer_property(self.tauon.t_window, sdl3.SDL_PROP_WINDOW_WIN32_HWND_POINTER)
		if not hwnd:
			return False
		if not self.pending:
			self.pending = True
			self.tauon.inp.quick_drag = False
			self.tauon.gui.request_frame()
			return False
		self.pending = False
		logging.info("Drag out: starting with %d file(s)", len(paths))
		try:
			effect = start_native(hwnd, paths)
		except Exception:
			logging.exception("Failed to start a drag out of Tauon")
			self.unavailable = True
			return False
		self.ended_at = time.monotonic()
		if effect < 0:
			logging.warning("Drag out: the shell couldn't start the drag")
			return False
		logging.info("Drag out of Tauon ended (effect %d)", effect)
		self.tauon.gui.request_frame()
		return True

	def owns_drop(self) -> bool:
		"""Whether a drop SDL reports is our own drag landing back on Tauon"""
		return time.monotonic() - self.ended_at < OWN_DROP_GRACE
