# Copyright © 2026, Tauon contributors
"""Candy Factory's glass panels for the standard layout."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tauon.t_modules.t_aero import Aero

LEFT_PANEL = (5, 50, 220, 900)


@pytest.mark.parametrize(("lsp", "combo_mode", "shown"), [
	(True, False, True),
	(True, True, False),
	(False, False, False),
	(False, True, False),
])
def test_left_panel_glass_is_only_laid_where_the_panel_is_drawn(lsp: bool, combo_mode: bool, shown: bool) -> None:
	"""Combo views (showcase, radio) don't draw the left panel (#2501)."""
	aero = Aero.__new__(Aero)
	aero.gui = SimpleNamespace(
		scale=1, top_bar_mode2=False, panelY=50, panelBY=100, custom_mode=False, combo_mode=combo_mode,
		lsp=lsp, lsp_x=LEFT_PANEL[0], lspw=LEFT_PANEL[2], rsp=False, show_playlist=True, playlist_left=5, plw=1190)
	aero.tauon = SimpleNamespace(window_size=[1200, 1050])
	rects = [rect for rect, _tall, _sheen in aero.preset_rects()]
	assert (LEFT_PANEL in rects) is shown
