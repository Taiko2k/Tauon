# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from tauon.t_modules.t_wayland_blur import region_rects


def covers(rects: list[tuple[int, int, int, int]], x: int, y: int) -> bool:
	return any(rx <= x < rx + rw and ry <= y < ry + rh for rx, ry, rw, rh in rects)


def test_square_window_uses_one_rect_the_size_of_the_window() -> None:
	# Not an oversized rect the compositor clips: Hyprland 0.56 clips such a
	# rect to the surface size from when the effect object was made
	assert region_rects(800, 600, 0) == [(0, 0, 800, 600)]


def test_rounded_region_keeps_out_of_the_cut_corners() -> None:
	rects = region_rects(400, 300, 12)
	# The very corner pixel is cut away by Tauon's own rounding
	assert not covers(rects, 0, 0)
	assert not covers(rects, 399, 0)
	assert not covers(rects, 0, 299)
	assert not covers(rects, 399, 299)


def test_rounded_region_covers_the_straight_edges() -> None:
	rects = region_rects(400, 300, 12)
	assert covers(rects, 200, 0)     # top edge, mid span
	assert covers(rects, 200, 299)   # bottom edge
	assert covers(rects, 0, 150)     # left edge, below the arc
	assert covers(rects, 399, 150)   # right edge
	assert covers(rects, 200, 150)   # middle


def test_rounded_region_stays_inside_the_surface() -> None:
	width, height, radius = 400, 300, 12
	for x, y, w, h in region_rects(width, height, radius):
		assert x >= 0
		assert y >= 0
		assert x + w <= width
		assert y + h <= height


def test_radius_larger_than_the_window_is_clamped() -> None:
	# A tiny window with a big radius must not produce negative spans
	for _x, _y, w, h in region_rects(10, 8, 30):
		assert w > 0
		assert h > 0


def test_empty_window_produces_no_region() -> None:
	assert region_rects(0, 0, 10) == []
