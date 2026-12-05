# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

from types import SimpleNamespace

from PIL import Image

from tauon.t_modules.t_art_theme import apply_art_theme, generate_routed_art_theme, generate_structural_art_theme
from tauon.t_modules.t_extra import contrast_ratio


def _striped_image(colours: tuple[tuple[int, int, int], ...], widths: tuple[int, ...]) -> Image.Image:
	image = Image.new("RGB", (sum(widths), 100))
	left = 0
	for colour, width in zip(colours, widths, strict=True):
		image.paste(colour, (left, 0, left + width, image.height))
		left += width
	return image


def test_router_keeps_structural_palette_for_neutral_art() -> None:
	image = Image.new("RGB", (100, 100), (112, 116, 120))
	assert generate_routed_art_theme(image) == generate_structural_art_theme(image)


def test_router_pairs_dark_structure_with_identity_colour() -> None:
	image = _striped_image(((18, 19, 21), (220, 24, 68)), (62, 38))
	structural = generate_structural_art_theme(image)
	theme = generate_routed_art_theme(image)

	assert theme != structural
	assert max(theme.background.r, theme.background.g, theme.background.b) < 40
	assert theme.side.r > theme.side.g * 2
	assert theme.accent.r > theme.accent.g * 1.8
	assert contrast_ratio(theme.accent, theme.background) >= 4.5


def test_router_assigns_supported_colour_duet_to_separate_roles() -> None:
	image = _striped_image(((224, 199, 158), (55, 104, 132)), (56, 44))
	structural = generate_structural_art_theme(image)
	theme = generate_routed_art_theme(image)

	assert theme != structural
	assert theme.background.r > theme.background.b
	assert theme.side.b > theme.side.r
	assert contrast_ratio(theme.title, theme.background) >= 5.4
	assert contrast_ratio(theme.accent, theme.background) >= 4.5


def test_complete_theme_keeps_bars_together_and_legacy_light_mode_off() -> None:
	image = _striped_image(((18, 19, 21), (220, 24, 68)), (62, 38))
	colours = SimpleNamespace(column_colours=[], column_colours_playing=[])
	apply_art_theme(colours, image)

	assert colours.top_panel_background == colours.bottom_panel_colour
	assert colours.lm is False
	assert contrast_ratio(colours.media_buttons_off, colours.bottom_panel_colour) < 2.2
	assert contrast_ratio(colours.media_buttons_active, colours.bottom_panel_colour) >= 4.5


def test_complete_theme_colours_all_track_text_and_boosts_playing_row() -> None:
	image = _striped_image(((18, 19, 21), (220, 24, 68)), (62, 38))
	colours = SimpleNamespace(column_colours=[], column_colours_playing=[])
	apply_art_theme(colours, image)

	regular_roles = ("title_text", "artist_text", "album_text", "index_text", "bar_time")
	playing_roles = ("index_playing", "time_text", "title_playing", "artist_playing", "album_playing")
	for role in regular_roles:
		# The roles share one accent, but role expansion is allowed to lift that
		# accent's lightness when the raw colour cannot reach 4.5:1, so compare
		# the roles with each other rather than with the pre-repair theme value.
		assert getattr(colours, role) == colours.title_text
		assert contrast_ratio(getattr(colours, role), colours.playlist_panel_background) >= 4.5
	for role in playing_roles:
		assert getattr(colours, role) == colours.title_playing
	playing_contrast = contrast_ratio(colours.title_playing, colours.playlist_panel_background)
	regular_contrast = contrast_ratio(colours.title_text, colours.playlist_panel_background)
	assert playing_contrast >= 5.4
	assert playing_contrast > regular_contrast
