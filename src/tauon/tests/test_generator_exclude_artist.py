# Copyright © 2026, Tauon contributors

from __future__ import annotations

import builtins

from tauon.t_modules import t_generator as gen

builtins.__dict__.setdefault("_", lambda text: text)


def test_exclude_artist_is_a_filter() -> None:
	step = gen.parse_step('ax"Can"')
	assert step.known
	assert step.kind.id == "exclude_artist"
	assert step.kind.edit == "artist"
	assert gen.lane_of(step) == gen.THEN
	assert step.rebuilt() == 'ax"Can"'


def test_exclude_artist_stays_apart_from_take_artist() -> None:
	assert gen.parse_step('a"Can"').kind.id == "artist"
	assert gen.parse_step('ax"Can"').kind.id == "exclude_artist"


def test_exclude_artist_after_take_has_no_problem() -> None:
	steps = [gen.parse_step(t) for t in ('g"rock"', 'ax"Can"')]
	assert gen.problem(steps) == ""
