# Copyright © 2026, Taiko2k captain(dot)gxj(at)gmail.com

"""SDL text input that follows text field focus.

An on-screen keyboard (GNOME's, or one set to appear only on touch) shows when an
app turns text input on, and hides when it turns it off. Tauon used to turn it on
once at launch, so tapping a field never brought one up (#2214).

After a touch, text input is turned on when a field takes focus (tapping it, or
opening something that types straight into a field, like the search) and turned off
when focus leaves the fields. Tapping the focused field turns it on afresh, so a
keyboard dismissed by hand comes back. A field that only has focus because its page
opened (the settings search, the tag editor) sets tap_to_type and waits for a tap.

With a physical keyboard text input also stays on while no field has focus, because
typing a letter anywhere opens the global search. A touch switches that off; the next
key pressed while it is off switches it back on.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
	from collections.abc import Callable

SDLK_SCANCODE_MASK = 1 << 30
TAP_LIFETIME = 1.0  # a tap focuses its field on release, so look for it a while


class TextInputFocus:
	def __init__(
		self, start: Callable[[], object], stop: Callable[[], object],
		clock: Callable[[], float] = time.monotonic,
	) -> None:
		self._start = start
		self._stop = stop
		self._clock = clock
		self.on = False
		self.idle_typing = True  # keep text input on while no field has focus
		self.field: object | None = None  # field that had focus last frame
		self.typing_field: object | None = None  # field text input was turned on for after a touch
		self._drawn: tuple[object, tuple[float, float, float, float]] | None = None
		self._tap: tuple[float, float, float] | None = None  # x, y, time

	def launch(self) -> None:
		self._set(True)

	def field_drawn(self, field: object, rect: tuple[float, float, float, float]) -> None:
		"""A text field with focus drew this frame; rect is where it takes clicks"""
		self._drawn = (field, rect)

	def touched(self, x: float, y: float) -> None:
		"""A finger went down: no typing outside fields until a key is pressed"""
		self.idle_typing = False
		self._tap = (x, y, self._clock())

	def key_pressed(self) -> bool:
		"""A key went down. True if text input was off for it, so its text never arrives."""
		if self.on:
			return False
		self.idle_typing = True
		self._set(True)
		return True

	def end_frame(self) -> None:
		drawn = self._drawn
		self._drawn = None
		field = drawn[0] if drawn is not None else None
		if drawn is None:
			self.typing_field = None
			if self.on != self.idle_typing:
				self._set(self.idle_typing)
		elif self.idle_typing:
			if not self.on:
				self._set(True)
		else:
			tapped = self._tapped(drawn[1])
			took_focus = field is not self.field and not getattr(field, "tap_to_type", False)
			if tapped or took_focus:
				# Restart so the system sees a field take focus and can show its keyboard
				if self.on:
					self._set(False)
				self._set(True)
				self.typing_field = field
			elif field is not self.typing_field and self.on:
				self._set(False)
		self.field = field

	def _tapped(self, rect: tuple[float, float, float, float]) -> bool:
		if self._tap is None:
			return False
		x, y, at = self._tap
		if self._clock() - at > TAP_LIFETIME:
			self._tap = None
			return False
		rx, ry, rw, rh = rect
		if rx <= x < rx + rw and ry <= y < ry + rh:
			self._tap = None
			return True
		return False

	def _set(self, on: bool) -> None:
		if on:
			self._start()
		else:
			self._stop()
		self.on = on


def key_text(key: int) -> str:
	"""The text a keycode stands for, or "" for keys that type nothing. Give it the
	key event's text_key: its key has Latin letters on non-Latin layouts."""
	if key < 32 or key == 127 or key & SDLK_SCANCODE_MASK:
		return ""
	try:
		return chr(key)
	except ValueError:
		return ""
