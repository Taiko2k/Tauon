# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com
"""Themes can set the gallery album title and artist colours (issue #2273).

Unset, both keep the colours derived from the gallery background.
"""

from __future__ import annotations

import os

os.environ["SDL_DISABLE_METADATA"] = "1"  # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]    = "0"  # Disable doc generation

from types import SimpleNamespace

from tauon.t_modules import t_main
from tauon.t_modules.t_themeload import load_theme, save_theme

C = t_main.ColourRGBA


def fake_tauon(colours: t_main.ColoursClass) -> SimpleNamespace:
	tauon = SimpleNamespace(
		colours=colours,
		prefs=SimpleNamespace(use_card_style=False),
		gui=SimpleNamespace(gallery_show_text=True),
		# Stand-in ink that is easy to recognise
		muted_ink=lambda colour, bg: C(1, 2, 3, 255),
	)
	tauon.gallery_text_colours = t_main.Tauon.gallery_text_colours.__get__(tauon)
	return tauon


def test_unset_keys_keep_derived_colours() -> None:
	colours = t_main.ColoursClass()
	colours.post_config()
	assert colours.gallery_title_text is None
	assert colours.gallery_artist_text is None
	title, artist = fake_tauon(colours).gallery_text_colours()
	assert artist == C(1, 2, 3, 255)  # the derived muted ink
	assert title != artist


def test_theme_keys_override() -> None:
	colours = t_main.ColoursClass()
	colours.post_config()
	colours.gallery_title_text = C(200, 10, 10, 255)
	colours.gallery_artist_text = C(10, 200, 10, 255)
	assert fake_tauon(colours).gallery_text_colours() == (C(200, 10, 10, 255), C(10, 200, 10, 255))


def test_round_trip(tmp_path) -> None:
	path = tmp_path / "t.ttheme"
	colours = t_main.ColoursClass()
	save_theme(colours, path)
	assert "gallery title text" not in path.read_text()
	assert "gallery artist text" not in path.read_text()

	path.write_text(
		"C80A0AFF    gallery title text\n"
		"10,200,10,255    gallery artist text\n"
		"30,30,30,255    gallery background\n",
		encoding="utf-8")
	loaded = t_main.ColoursClass()
	load_theme(loaded, path)
	assert loaded.gallery_title_text == C(200, 10, 10, 255)
	assert loaded.gallery_artist_text == C(10, 200, 10, 255)
	assert loaded.gallery_background == C(30, 30, 30, 255)
