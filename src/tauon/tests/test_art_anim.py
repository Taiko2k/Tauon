# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import io
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from tauon.t_modules.t_art_anim import (
	ANIM_DEFAULT_DELAY,
	ANIM_FRAME_LIMIT,
	ANIM_TICK,
	fits_texture_budget,
	frame_at,
	read_animation,
)

if TYPE_CHECKING:
	from pathlib import Path

COLOURS = ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0))


def _frames(count: int = 4, size: int = 16) -> list[Image.Image]:
	return [Image.new("RGB", (size, size), COLOURS[i % len(COLOURS)]) for i in range(count)]


def _encode(fmt: str, frames: list[Image.Image], **kwargs: object) -> Image.Image:
	buffer = io.BytesIO()
	frames[0].save(buffer, fmt, save_all=True, append_images=frames[1:], **kwargs)
	buffer.seek(0)
	return Image.open(buffer)


def test_still_image_is_not_animated() -> None:
	assert read_animation(_encode("PNG", _frames(1))) is None
	assert read_animation(Image.new("RGB", (16, 16), (10, 20, 30))) is None


def test_gif_frames_are_decoded_with_their_own_delays() -> None:
	anim = read_animation(_encode("GIF", _frames(), duration=[100, 250, 100, 400], loop=0))

	assert anim is not None
	assert len(anim.frames) == 4
	assert anim.delays == [0.1, 0.25, 0.1, 0.4]
	assert anim.duration == pytest.approx(0.85)
	# Frames come back composited and in RGB, ready to resize
	assert [frame.mode for frame in anim.frames] == ["RGB"] * 4
	assert [frame.getpixel((0, 0)) for frame in anim.frames] == list(COLOURS)


def test_apng_frames_are_decoded() -> None:
	anim = read_animation(_encode("PNG", _frames(), duration=120, loop=0))

	assert anim is not None
	assert len(anim.frames) == 4
	assert anim.delays == [0.12] * 4
	assert [frame.getpixel((0, 0)) for frame in anim.frames] == list(COLOURS)


def test_zero_and_tiny_delays_fall_back_to_the_default() -> None:
	# GIFs are commonly authored with a 0 delay, meaning "as fast as you like"
	anim = read_animation(_encode("GIF", _frames(), duration=[0, 10, 20, 0], loop=0))

	assert anim is not None
	assert anim.delays == [ANIM_DEFAULT_DELAY, ANIM_DEFAULT_DELAY, 0.02, ANIM_DEFAULT_DELAY]


def test_too_many_frames_shows_as_a_still() -> None:
	frames = _frames(ANIM_FRAME_LIMIT + 1, size=2)
	assert read_animation(_encode("GIF", frames, duration=20, loop=0)) is None


def test_frame_at_walks_the_delays() -> None:
	delays = [0.1, 0.25, 0.4]

	assert frame_at(delays, 0.0) == pytest.approx((0, 0.1))
	assert frame_at(delays, 0.05) == pytest.approx((0, 0.05))
	# Right on a boundary belongs to the next frame
	assert frame_at(delays, 0.1) == pytest.approx((1, 0.25))
	assert frame_at(delays, 0.3) == pytest.approx((1, 0.05))
	assert frame_at(delays, 0.36) == pytest.approx((2, 0.39))
	# Past the end (float wrap slop) clamps to the last frame rather than failing
	assert frame_at(delays, 0.75)[0] == 2


def test_frame_at_never_reports_no_time_remaining() -> None:
	# 0.35 - 0.1 lands a hair under 0.25, which would otherwise leave a caller
	# stepping by the remaining time stuck on the spot forever
	assert frame_at([0.1, 0.25, 0.4], 0.35 - 0.1)[1] >= ANIM_TICK


def test_frame_at_covers_the_whole_loop_in_order() -> None:
	# Stepping by the reported remaining time reaches every frame in turn and
	# ends, which float error landing just short of a boundary must not break
	delays = [0.1, 0.25, 0.4]
	seen = []
	position = 0.0
	while position < sum(delays) - 1e-9:
		index, remaining = frame_at(delays, position)
		if not seen or seen[-1] != index:
			seen.append(index)
		position += remaining

	assert seen == [0, 1, 2]


def test_texture_budget_rejects_only_the_extreme() -> None:
	# A typical animated cover in the main art box stays well inside budget
	assert fits_texture_budget((500, 500), 60)
	assert not fits_texture_budget((1000, 1000), 200)


def test_animated_source_survives_a_round_trip_through_a_file(tmp_path: Path) -> None:
	# Covers the sidecar case: opened from a path rather than embedded bytes
	path = tmp_path / "cover.gif"
	_frames()[0].save(path, save_all=True, append_images=_frames()[1:], duration=80, loop=0)

	with Image.open(path) as im:
		anim = read_animation(im)

	assert anim is not None
	assert len(anim.frames) == 4
	assert anim.delays == [0.08] * 4
