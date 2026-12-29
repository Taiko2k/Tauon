# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main

Rect = tuple[int, int, int, int]

WHOLE = (100, 40, 800, 810)
ARTIST_BAND = (100, 40, 800, 300)
ROWS_BELOW_BAND = (100, 370, 800, 480)
ROWS = (100, 70, 800, 780)


def drawn_regions(
	monkeypatch: pytest.MonkeyPatch, set_bar: bool, artist_panel: bool, clip: Rect | None = None, art_bg: bool = False,
) -> dict[str, list[Rect]]:
	"""The regions each step of one blit covers, with transparent mode and Candy Factory on."""
	seen: dict[str, list[Rect]] = {"clear": [], "gel": [], "blit": []}
	render = object.__new__(t_main.StandardPlaylist)
	render._clip_rect = clip
	render.renderer = Mock()
	render.ddt = SimpleNamespace(clear_rect=seen["clear"].append)
	render.prefs = SimpleNamespace(transparent_mode=True)
	render.window_size = [1200, 900]
	render.tauon = SimpleNamespace(aero=SimpleNamespace(active=True, draw_tracklist_under=seen["gel"].append))
	render.gui = SimpleNamespace(
		playlist_left=100, panelY=40, panelBY=50, plw=800, set_mode=True, set_bar=set_bar,
		combo_mode=False, have_art_bg=art_bg, set_height=30, tracklist_texture=Mock(),
		artist_panel_offset=lambda: 300 if artist_panel else 0)
	monkeypatch.setattr(t_main, "sdl3", SimpleNamespace(
		FRect=lambda *rect: rect,
		render_texture=lambda _renderer, _texture, _src, dst: seen["blit"].append(dst)))
	render._blit_tracklist()
	return seen


@pytest.mark.parametrize(("set_bar", "artist_panel", "expected"), [
	(True, True, [ARTIST_BAND, ROWS_BELOW_BAND]),
	(True, False, [ROWS]),
	(False, True, [WHOLE]),
	(False, False, [WHOLE]),
])
def test_only_the_columns_bar_strip_is_left_out(
	monkeypatch: pytest.MonkeyPatch, set_bar: bool, artist_panel: bool, expected: list[Rect],
) -> None:
	seen = drawn_regions(monkeypatch, set_bar, artist_panel)
	assert seen == {"clear": expected, "gel": expected, "blit": expected}


def test_custom_layout_leaves_out_the_bar_in_its_widget(monkeypatch: pytest.MonkeyPatch) -> None:
	seen = drawn_regions(monkeypatch, set_bar=True, artist_panel=False, clip=(10, 20, 300, 200))
	assert seen["clear"] == seen["gel"] == seen["blit"] == [(10, 50, 300, 170)]


def test_art_background_is_not_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
	seen = drawn_regions(monkeypatch, set_bar=True, artist_panel=True, art_bg=True)
	assert seen["clear"] == []
	assert seen["blit"] == [ARTIST_BAND, ROWS_BELOW_BAND]
