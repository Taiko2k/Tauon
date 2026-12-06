# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""Drag tracks out of Tauon into other apps on macOS (#562).

SDL can take drops but can't start a drag. When an internal track drag
leaves the window with the button held, arm() hands the tracks' files to
the launcher's AppKit drag source (src/tauon_native/macos_drag.mm), which
starts the drag on the next mouse-drag event. That source is native because
AppKit calls it during the drag, and a PyObjC one waited on the GIL.

Prototype: local files only (network tracks have no file, CUE tracks drag
their whole file), and the drag can't come back in as an internal drag.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from tauon.t_modules import t_native as sdl3

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon


class MacOSDragOut:
	"""Hands an internal track drag to AppKit once it leaves the window"""

	def __init__(self, tauon: Tauon) -> None:
		self.tauon = tauon
		self.unavailable = sdl3.macos_drag_arm is None
		self.ended_count = 0
		self.watching = False

	def arm(self) -> bool:
		"""Start a drag of the selected tracks on the next mouse drag; True if armed"""
		arm_native = sdl3.macos_drag_arm
		if self.unavailable or arm_native is None:
			return False
		paths = self.selected_paths()
		if not paths:
			return False
		window = sdl3.get_window_pointer_property(self.tauon.t_window, sdl3.SDL_PROP_WINDOW_COCOA_WINDOW_POINTER)
		if not window:
			return False
		try:
			armed = arm_native(window, paths)
		except Exception:
			logging.exception("Failed to start a drag out of Tauon")
			self.unavailable = True
			return False
		if armed:
			logging.info("Drag out: armed with %d file(s)", len(paths))
			self.watching = True
		return armed

	def poll(self) -> None:
		"""Log drags as they start and end; cheap enough to call every frame"""
		if not self.watching or sdl3.macos_drag_state is None:
			return
		armed, dragging, ended_count, operation, start_delay = sdl3.macos_drag_state()
		if ended_count != self.ended_count:
			self.ended_count = ended_count
			logging.info(
				"Drag out of Tauon ended (operation %d), AppKit took %s to start it",
				operation, f"{start_delay * 1000:.0f} ms" if start_delay >= 0 else "unknown time")
			self.tauon.gui.request_frame()
		if not armed and not dragging:
			self.watching = False

	def selected_paths(self) -> list[str]:
		return dragged_track_paths(self.tauon)


def dragged_track_paths(tauon: Tauon) -> list[str]:
	"""Files of the tracks being dragged, in order, without repeats"""
	pctl = tauon.pctl
	paths: list[str] = []
	seen: set[str] = set()
	for position in tauon.gui.shift_selection:
		if not 0 <= position < len(pctl.default_playlist):
			continue
		track = pctl.get_track(pctl.default_playlist[position])
		path = track.fullpath
		if track.is_network or not path or path in seen or not os.path.isfile(path):
			continue
		seen.add(path)
		paths.append(path)
	return paths
