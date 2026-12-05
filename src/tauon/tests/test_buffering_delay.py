# Copyright © 2026, Tauon contributors

from __future__ import annotations

import time

from tauon.t_modules.t_main import GuiVar


def make_gui() -> GuiVar:
	gui = GuiVar.__new__(GuiVar)
	gui._buffering = False
	gui.buffering_since = 0.0
	gui.frame_callback_list = []
	return gui


def test_buffering_is_hidden_until_the_delay_passes() -> None:
	gui = make_gui()
	assert not gui.buffering_visible()
	gui.buffering = True
	assert not gui.buffering_visible()
	assert len(gui.frame_callback_list) == 1  # redraw scheduled for when it should appear
	gui.buffering_since = time.monotonic() - GuiVar.BUFFERING_SHOW_DELAY - 0.01
	assert gui.buffering_visible()


def test_a_brief_stall_restarts_the_delay() -> None:
	gui = make_gui()
	gui.buffering = True
	gui.buffering_since = time.monotonic() - 1
	assert gui.buffering_visible()
	gui.buffering = False
	assert not gui.buffering_visible()
	gui.buffering = True
	assert not gui.buffering_visible()


def test_repeated_true_does_not_reset_the_timer() -> None:
	gui = make_gui()
	gui.buffering = True
	gui.buffering_since = time.monotonic() - 1
	gui.buffering = True
	assert gui.buffering_visible()
