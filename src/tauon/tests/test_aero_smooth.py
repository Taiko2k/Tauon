"""Candy Factory frames land evenly, and the painted sky moves by fractions of a pixel."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest
from PIL import Image

from tauon.t_modules import t_aero
from tauon.t_modules.t_aero import Aero


def make_aero(hz: float) -> Aero:
	aero = Aero.__new__(Aero)
	aero.tauon = SimpleNamespace(t_window=object())
	aero._refresh_hz = hz
	aero._refresh_checked = math.inf  # skip the display query
	aero._misc = {}
	return aero


@pytest.mark.parametrize(("hz", "fps", "refreshes"), [
	(60, 60, 1), (60, 30, 2), (120, 60, 2), (120, 30, 4), (144, 60, 2), (75, 30, 2),
])
def test_frame_interval_is_due_half_a_refresh_before_a_whole_number_of_refreshes(
	hz: float, fps: float, refreshes: int,
) -> None:
	assert make_aero(hz).frame_interval(fps) == pytest.approx((refreshes - 0.5) / hz)


def test_frame_interval_reads_the_display_rate(monkeypatch: pytest.MonkeyPatch) -> None:
	aero = make_aero(60)
	aero._refresh_checked = -10.0
	monkeypatch.setattr(t_aero.sdl3, "get_display_refresh_rate", lambda _window: 120.0, raising=False)
	assert aero.frame_interval(60) == pytest.approx(1.5 / 120)


def test_frame_interval_falls_back_to_60_hz(monkeypatch: pytest.MonkeyPatch) -> None:
	aero = make_aero(60)
	aero._refresh_checked = -10.0
	monkeypatch.setattr(t_aero.sdl3, "get_display_refresh_rate", lambda _window: 0.0, raising=False)
	assert aero.frame_interval(60) == pytest.approx(0.5 / 60)


def centroid_x(img: Image.Image) -> tuple[float, int]:
	w, h = img.size
	px = img.load()
	sx = sw = 0
	for y in range(h):
		for x in range(w):
			sx += px[x, y] * x
			sw += px[x, y]
	return sx / sw, sw


def test_subpixel_shift_moves_content_by_the_fraction() -> None:
	# A pixel of margin all round, as the helper needs
	img = Image.new("L", (8, 3), 0)
	img.putpixel((3, 1), 200)
	assert list(t_aero._subpixel_shift(img, (6, 1), 0.0, 0.0).get_flattened_data()) == [0, 0, 200, 0, 0, 0]
	assert list(t_aero._subpixel_shift(img, (6, 1), 0.5, 0.0).get_flattened_data()) == [0, 0, 100, 100, 0, 0]
	assert list(t_aero._subpixel_shift(img, (6, 1), 0.25, 0.0).get_flattened_data()) == [0, 0, 150, 50, 0, 0]


@pytest.mark.parametrize("d", [3, 9])
def test_bokeh_glides_evenly_across_pixels(d: int) -> None:
	aero = make_aero(60)
	aero._bokeh_profile = lambda: Image.radial_gradient("L").point(lambda v: 255 - v)
	points = [centroid_x(aero._bokeh_sprite(d, 1.0, f / 4, 0.0)) for f in range(5)]
	steps = [b[0] - a[0] for a, b in zip(points, points[1:])]
	assert steps == pytest.approx([0.25] * 4, abs=0.03)
	energy = [p[1] for p in points]
	assert max(energy) / min(energy) < 1.02


def test_falloff_glides_with_its_centre() -> None:
	aero = make_aero(60)
	xs = [centroid_x(aero._falloff((60, 20), 30 + f / 4, 10, 8))[0] for f in range(5)]
	steps = [b - a for a, b in zip(xs, xs[1:])]
	assert steps == pytest.approx([0.25] * 4, abs=0.05)
