# Copyright © 2026, Tauon contributors
"""Bad PHAzOR peak readings can't leave a level meter channel stuck on (#2206)."""

from __future__ import annotations

import math

import pytest

from tauon.t_modules.t_phazor import LEVEL_METER_SEGMENTS, meter_level


@pytest.mark.parametrize(("peak", "level"), [(0.0, 0.0), (0.5, 6.0), (1.0, 12.0)])
def test_peak_scales_to_segments(peak: float, level: float) -> None:
	assert meter_level(peak) == pytest.approx(level)


@pytest.mark.parametrize("peak", [math.inf, -math.inf, math.nan])
def test_non_finite_peak_is_skipped(peak: float) -> None:
	assert meter_level(peak) == 0.0


@pytest.mark.parametrize("peak", [1.5, 1e12, 3.4e38])
def test_peak_capped_at_full_scale(peak: float) -> None:
	assert meter_level(peak) == LEVEL_METER_SEGMENTS


def test_meter_recovers_after_bad_reading() -> None:
	# Mirrors the hold and decay of the meter drawing in t_main
	held = 0.0
	for peak in (0.4, math.inf, 1e12, 0.3):
		held = max(meter_level(peak), held)
	assert held == LEVEL_METER_SEGMENTS
	held -= 16 * 1.0  # one second of decay while stopped
	assert held < 0.2
