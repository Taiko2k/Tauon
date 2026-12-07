# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

from types import SimpleNamespace

from PIL import Image

from tauon.t_modules.t_art_theme import (
	ArtTheme,
	_apply_complete_theme,
	_colour_distance,
	_readable_tint,
	_rgb_to_hls,
	_rgb_tuple,
	generate_routed_art_theme,
	generate_structural_art_theme,
)
from tauon.t_modules.t_art_theme_duotone import (
	block_family,
	colourfulness,
	generate_duotone_art_theme,
	is_flat_theme,
	measure_artwork,
	relative_chroma,
	select_art_theme,
)
from tauon.t_modules.t_extra import ColourRGBA, contrast_ratio


def _striped_image(colours: tuple[tuple[int, int, int], ...], widths: tuple[int, ...]) -> Image.Image:
	image = Image.new("RGB", (sum(widths), 100))
	left = 0
	for colour, width in zip(colours, widths, strict=True):
		image.paste(colour, (left, 0, left + width, image.height))
		left += width
	return image


def _surfaces_read_as_two_panels(theme: ArtTheme) -> bool:
	return _colour_distance(_rgb_tuple(theme.background), _rgb_tuple(theme.side)) >= 0.055


def test_colourfulness_sees_hue_in_both_dark_and_pale_colours() -> None:
	# Each of the two simpler measures fails at one end of the lightness range.
	dark_rust = (77, 50, 50)
	pale_blue = (185, 205, 225)
	assert (max(dark_rust) - min(dark_rust)) / 255 < 0.14  # absolute chroma calls it neutral
	assert relative_chroma(pale_blue) < 0.26  # relative chroma calls it neutral
	assert colourfulness(dark_rust) >= 0.30
	assert colourfulness(pale_blue) >= 0.30


def test_colourfulness_still_rejects_greys_and_compression_noise() -> None:
	assert colourfulness((128, 128, 128)) == 0.0
	assert colourfulness((255, 255, 255)) == 0.0
	assert colourfulness((40, 42, 43)) == 0.0


def test_dark_chromatic_art_keeps_its_hue_instead_of_going_grey() -> None:
	"""A deep navy cover must not be rendered as grey.

	Every swatch of such artwork falls under the structural generator's
	absolute-chroma gate, which classifies the whole cover as neutral.
	"""
	image = _striped_image(((24, 25, 55), (28, 37, 69), (43, 54, 75)), (40, 35, 25))
	theme = generate_duotone_art_theme(image)

	assert not theme.light_mode
	assert colourfulness(_rgb_tuple(theme.background)) >= 0.25
	assert theme.background.b > theme.background.r
	assert _surfaces_read_as_two_panels(theme)


def test_light_art_reaches_visible_tint_despite_high_lightness() -> None:
	"""Light themes must be specified by chroma, not by HLS saturation.

	At lightness 0.9 a saturation of 0.2 lands within a couple of levels of
	grey, which is how pale covers ended up beige.
	"""
	image = _striped_image(((236, 208, 214), (246, 226, 230), (208, 170, 182)), (45, 35, 20))
	theme = generate_duotone_art_theme(image)

	assert theme.light_mode
	assert colourfulness(_rgb_tuple(theme.background)) >= 0.18
	assert _surfaces_read_as_two_panels(theme)


def test_monochrome_art_gets_a_clean_neutral_rather_than_a_stray_tint() -> None:
	image = _striped_image(((28, 28, 28), (96, 96, 96), (168, 168, 168)), (40, 35, 25))
	theme = generate_duotone_art_theme(image)

	for surface in (theme.background, theme.side):
		assert colourfulness(_rgb_tuple(surface)) < 0.20
	assert _surfaces_read_as_two_panels(theme)


def test_light_monochrome_art_gets_a_strong_two_tone_split() -> None:
	"""Tone is the only structure available, so a lot of it must be used."""
	image = _striped_image(((228, 228, 228), (196, 196, 196), (154, 154, 154)), (45, 35, 20))
	theme = generate_duotone_art_theme(image)

	assert theme.light_mode
	# A pale track list against a deep side panel, without Original's near-black.
	assert _colour_distance(_rgb_tuple(theme.background), _rgb_tuple(theme.side)) >= 0.60
	assert theme.background.r > 200
	assert 20 < theme.side.r < 60


def test_selector_rejects_a_white_against_black_original() -> None:
	"""Original's worst failure is a monochrome pair on a colourful cover."""
	image = _striped_image(((255, 255, 255), (0, 0, 0), (54, 142, 74)), (40, 35, 25))
	_theme, route = select_art_theme(image)
	assert route != "original"


def test_selector_output_is_never_two_near_identical_grey_panels() -> None:
	image = _striped_image(((18, 19, 21), (220, 24, 68)), (62, 38))
	theme, _route = select_art_theme(image)
	summary = measure_artwork(image)

	assert summary.chromatic_mass >= 0.10
	washed = _colour_distance(_rgb_tuple(theme.background), _rgb_tuple(theme.side)) < 0.18 and max(
		colourfulness(_rgb_tuple(theme.background)),
		colourfulness(_rgb_tuple(theme.side)),
	) < 0.22
	assert not washed


def test_generated_text_stays_readable_on_both_surfaces() -> None:
	for image in (
		_striped_image(((24, 25, 55), (28, 37, 69)), (60, 40)),
		_striped_image(((236, 208, 214), (208, 170, 182)), (60, 40)),
		_striped_image(((28, 28, 28), (168, 168, 168)), (60, 40)),
	):
		theme = generate_duotone_art_theme(image)
		for surface in (theme.background, theme.side):
			assert contrast_ratio(theme.title, surface) >= 4.5
			assert contrast_ratio(theme.artist, surface) >= 4.0


def test_structural_palette_is_independent_of_duotone() -> None:
	"""The two generators stay separate implementations."""
	image = _striped_image(((24, 25, 55), (28, 37, 69), (43, 54, 75)), (40, 35, 25))
	assert generate_structural_art_theme(image) == generate_structural_art_theme(image)
	assert generate_structural_art_theme(image) != generate_duotone_art_theme(image)


def test_medium_and_dark_coloured_art_is_left_to_the_existing_router() -> None:
	"""The correction is scoped to flat results, not applied across the board.

	The existing router is preferred on artwork that carries real colour at
	medium or dark tone, so those covers must pass through untouched. Two
	hues share this one, so it is not a block cover either.
	"""
	image = _striped_image(((18, 19, 21), (220, 24, 68), (30, 50, 140)), (40, 30, 30))
	incumbent = generate_routed_art_theme(image)
	assert not is_flat_theme(incumbent, measure_artwork(image))

	theme, route = select_art_theme(image)
	assert route == "routed"
	assert theme == incumbent


def test_a_flat_light_result_is_corrected() -> None:
	image = _striped_image(((232, 230, 226), (214, 212, 208), (198, 196, 192)), (45, 35, 20))
	incumbent = generate_routed_art_theme(image)
	assert is_flat_theme(incumbent, measure_artwork(image))

	theme, route = select_art_theme(image)
	assert route != "router"
	assert _colour_distance(_rgb_tuple(theme.background), _rgb_tuple(theme.side)) > _colour_distance(
		_rgb_tuple(incumbent.background),
		_rgb_tuple(incumbent.side),
	)


def test_a_block_cover_keeps_its_colour_on_the_side_panel() -> None:
	"""A vivid yellow cover must not turn cream (#2315)."""
	image = _striped_image(((245, 200, 20), (250, 250, 248)), (70, 30))
	theme, route = select_art_theme(image)

	assert route == "block"
	assert not theme.light_mode
	assert colourfulness(_rgb_tuple(theme.side)) >= 0.75
	assert theme.background.r < 50
	for text in (theme.title, theme.artist, theme.accent):
		assert contrast_ratio(text, theme.background) >= 4.5


def test_block_theme_text_on_the_side_follows_the_side_colour() -> None:
	"""The track list is dark but the yellow side panel needs dark text."""
	image = _striped_image(((245, 200, 20), (250, 250, 248)), (70, 30))
	theme, _route = select_art_theme(image)
	colours = SimpleNamespace()
	_apply_complete_theme(colours, theme)

	assert colours.lyrics_panel_background == theme.side
	for name in ("side_bar_line1", "side_bar_line2", "lyrics", "artist_bio_text"):
		assert contrast_ratio(getattr(colours, name), theme.side) >= 4.2, name
	assert colours.active_lyric != colours.lyrics


def test_mostly_dark_art_is_not_treated_as_a_block() -> None:
	"""Dark covers keep the router's deep tones even when one hue dominates."""
	image = _striped_image(((10, 10, 12), (220, 24, 68)), (60, 40))
	summary = measure_artwork(image)
	assert max(family.coverage for family in summary.families) >= 0.40

	assert block_family(summary) is None
	_theme, route = select_art_theme(image)
	assert route != "block"


def test_dark_text_from_a_yellow_hue_is_brown_not_olive() -> None:
	text = _readable_tint((ColourRGBA(240, 230, 185, 255),), 0.14, 0.30, False, 5.4)
	hue, _lightness, _saturation = _rgb_to_hls(text)
	assert 0.05 <= hue <= 0.09
