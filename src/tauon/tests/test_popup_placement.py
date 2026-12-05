import os

os.environ["SDL_DISABLE_METADATA"]         = "1" # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]            = "0" # Disable doc generation

from tauon.t_modules.t_window import fit_to_bounds

# A macOS-shaped usable area: menu bar reserved at the top, Dock at the bottom.
BOUNDS = (0, 30, 1440, 777)


def test_fits_naturally() -> None:
	assert fit_to_bounds(BOUNDS, (100, 400, 200, 300), alt_x=-100, alt_y=100) == (100, 400)


def test_flips_above_anchor_instead_of_running_under_the_dock() -> None:
	# Menu opened at y=800 is 300 tall; the usable area ends at 807, so it flips
	# up to sit above the anchor rather than extending behind the Dock.
	assert fit_to_bounds(BOUNDS, (100, 800, 200, 300), alt_x=-100, alt_y=500) == (100, 500)


def test_slides_up_when_neither_side_fits() -> None:
	# Too tall to flip above the anchor: slid up so its bottom rests on the Dock.
	assert fit_to_bounds(BOUNDS, (100, 700, 200, 700), alt_x=-100, alt_y=0) == (100, 107)


def test_taller_than_the_screen_pins_to_the_top() -> None:
	assert fit_to_bounds(BOUNDS, (100, 700, 200, 900)) == (100, 30)


def test_flips_left_of_anchor_on_horizontal_overflow() -> None:
	assert fit_to_bounds(BOUNDS, (1400, 400, 200, 300), alt_x=1200) == (1200, 400)
