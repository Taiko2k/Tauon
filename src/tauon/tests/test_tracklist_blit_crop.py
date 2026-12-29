# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import tauon.t_modules.t_main as t_main
from tauon.t_modules.t_main import StandardPlaylist


def make_render(set_bar: bool, artist_panel: bool) -> StandardPlaylist:
	sp = object.__new__(StandardPlaylist)
	sp._clip_rect = None
	sp.renderer = Mock()
	sp.ddt = Mock()
	sp.prefs = SimpleNamespace(transparent_mode=False)
	sp.window_size = [1200, 900]
	sp.tauon = SimpleNamespace(aero=SimpleNamespace(active=False))
	sp.gui = SimpleNamespace(
		playlist_left=100, panelY=40, panelBY=50, plw=800, set_mode=True, set_bar=set_bar,
		combo_mode=False, have_art_bg=False, set_height=30, tracklist_texture=Mock(),
		artist_panel_offset=lambda: 300 if artist_panel else 0)
	return sp


def record_blits(monkeypatch, sp) -> list:
	"""Run one blit against a stub renderer and return the destination rects."""
	seen = []
	stub = SimpleNamespace(
		FRect=lambda x, y, w, h: (x, y, w, h),
		render_texture=lambda renderer, texture, src, dst: seen.append(dst))
	monkeypatch.setattr(t_main, "sdl3", stub)
	sp._blit_tracklist()
	return seen


def test_bar_crop_keeps_artist_band(monkeypatch) -> None:
	# The crop only hides rows behind the columns bar; the artist-info band
	# above it must still blit or the window shows through around the bio.
	sp = make_render(set_bar=True, artist_panel=True)
	assert record_blits(monkeypatch, sp) == [(100, 40, 800, 300), (100, 370, 800, 480)]


def test_bar_crop_without_artist_panel(monkeypatch) -> None:
	# Unchanged behaviour when the artist-info panel is closed.
	sp = make_render(set_bar=True, artist_panel=False)
	assert record_blits(monkeypatch, sp) == [(100, 70, 800, 780)]


def test_no_bar_blits_whole_region(monkeypatch) -> None:
	sp = make_render(set_bar=False, artist_panel=True)
	assert record_blits(monkeypatch, sp) == [(100, 40, 800, 810)]