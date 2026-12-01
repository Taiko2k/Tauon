# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com
"""Artist info link pins scroll with the bio instead of overflowing (issue #1411)."""

from __future__ import annotations

import os

os.environ["SDL_DISABLE_METADATA"] = "1"  # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]    = "0"  # Disable doc generation

from types import SimpleNamespace

from tauon.t_modules import t_main

C = t_main.ColourRGBA
X, Y, W, H = 0, 0, 600, 200


def make_box(monkeypatch, links: int, scroll: float = 0):
	monkeypatch.setattr(t_main.sdl3, "get_render_clip_rect", lambda _r: None)
	monkeypatch.setattr(t_main.sdl3, "set_render_clip_rect", lambda _r, _c: None)
	monkeypatch.setattr(t_main.sdl3, "Rect", lambda *a: a)

	box = object.__new__(t_main.ArtistInfoBox)
	state = SimpleNamespace(pins=[], scroll_max=None)
	track = SimpleNamespace(artist="Au/Ra")

	def bar_draw(_x, _y, _w, _h, value, maximum, *_a, **_k):
		state.scroll_max = maximum
		return value

	box.pctl = SimpleNamespace(playing_object=lambda: track, playing_time=10)
	box.gui = SimpleNamespace(scale=1, artist_panel_height=200, cursor_want=0, request_tracklist_redraw=lambda: None)
	box.ddt = SimpleNamespace(
		renderer=None, rect=lambda *a, **k: None, text=lambda *a, **k: None,
		get_text_wh=lambda *a, **k: (100, 40), get_text_w=lambda *a, **k: 100)
	box.inp = SimpleNamespace(right_click=False, mouse_click=False)
	box.coll = lambda _r: False
	box.fields = SimpleNamespace(add=lambda _r: None)
	box.colours = SimpleNamespace(artist_bio_background=C(0, 0, 0, 255), artist_bio_text=C(255, 255, 255, 255))
	box.smooth_scroll = SimpleNamespace(get_scroll=lambda *a: 0)
	box.tauon = SimpleNamespace(artist_info_scroll=SimpleNamespace(draw=bar_draw))
	box.artist_picture_render = SimpleNamespace(show=False, size=None)
	box.mini_box = SimpleNamespace(render=lambda _x, y, _c: state.pins.append(y))
	box.artist_on = box.process_text_artist = t_main.get_first_artist(track.artist)
	box.status = "Ready"
	box.processed_text = "Short bio\n"
	box.th = 0
	box.w = -1
	box.scroll_y = scroll
	box.urls = [(f"https://example.com/{i}", C(120, 200, 60, 255), "W") for i in range(links)]
	return box, state


def test_few_links_no_scroll(monkeypatch) -> None:
	box, state = make_box(monkeypatch, links=3)
	box.draw(X, Y, W, H)
	assert state.scroll_max is None  # no scrollbar
	assert len(state.pins) == 3


def test_many_links_scroll_and_stay_inside(monkeypatch) -> None:
	box, state = make_box(monkeypatch, links=30)
	box.draw(X, Y, W, H)
	# Short text, but the links alone need a scrollbar
	assert state.scroll_max and state.scroll_max > 0
	# Pins past the bottom of the region aren't drawn
	assert len(state.pins) < 30
	assert max(state.pins) < Y + H

	box2, state2 = make_box(monkeypatch, links=30, scroll=10_000)
	box2.draw(X, Y, W, H)
	# Scrolled to the end, the last pin is inside the region
	assert box2.scroll_y == state.scroll_max
	assert max(state2.pins) == 12 + 29 * 19 - box2.scroll_y
	assert max(state2.pins) + 16 <= Y + H
