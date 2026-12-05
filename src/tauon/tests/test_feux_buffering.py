# Copyright © 2026, Tauon contributors

from __future__ import annotations

import pytest

from tauon.t_modules.t_custom import buffering_stripes


def covered(rects: list[tuple[int, int, int, int]]) -> set[tuple[int, int]]:
	return {(x, y) for rx, ry, w, h in rects for x in range(rx, rx + w) for y in range(ry, ry + h)}


@pytest.mark.parametrize("phase", [0.0, 0.3, 0.99])
def test_stripes_stay_inside_the_bar_and_cover_half_of_it(phase: float) -> None:
	rects = list(buffering_stripes(100, 50, 140, 7, 14, phase))
	points = covered(rects)
	assert all(100 <= x < 240 and 50 <= y < 57 for x, y in points)
	assert len(points) == pytest.approx(140 * 7 / 2, rel=0.1)


@pytest.mark.parametrize(("height", "row"), [(44, 1), (44, 2), (45, 2), (7, 2)])
def test_taller_than_the_period_still_fills_every_row(height: int, row: int) -> None:
	points = covered(list(buffering_stripes(10, 20, 140, height, 14, 0.4, row)))
	assert {y for _x, y in points} == set(range(20, 20 + height))
	assert all(10 <= x < 150 for x, _y in points)
	assert len(points) == pytest.approx(140 * height / 2, rel=0.1)


def test_stripes_lean_and_move() -> None:
	first = sorted(x for x, y in covered(list(buffering_stripes(0, 0, 60, 7, 14, 0.0))) if y == 6)
	top = sorted(x for x, y in covered(list(buffering_stripes(0, 0, 60, 7, 14, 0.0))) if y == 0)
	moved = sorted(x for x, y in covered(list(buffering_stripes(0, 0, 60, 7, 14, 0.5))) if y == 6)
	assert first != top
	assert first != moved


def test_stripes_repeat_after_a_full_cycle() -> None:
	start = covered(list(buffering_stripes(0, 0, 60, 7, 14, 0.0)))
	assert start == covered(list(buffering_stripes(0, 0, 60, 7, 14, 1.0)))


@pytest.mark.parametrize("size", [(0, 7), (-5, 7), (60, 0)])
def test_nothing_is_drawn_without_room(size: tuple[int, int]) -> None:
	assert not list(buffering_stripes(0, 0, size[0], size[1], 14, 0.2))
