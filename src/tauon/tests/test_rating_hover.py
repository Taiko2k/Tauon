# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_main import Tauon

ROW_H = 18  # shorter than the widget's 24px hit area, so unclipped rows overlap


def hovered_rows(mouse_y: float, *, clip: bool) -> list[int]:
	"""Draw two adjacent rows' rating widgets and return the rows that took the hover."""
	hovered = []
	for number in (0, 1):
		ry = 100 + ROW_H * number
		gui = SimpleNamespace(
			scale=1, playlist_top=0, panelBY=0, heart_fields=[], tracklist_bg_is_light=False,
			star_row_icon=Mock(w=13), star_half_row_icon=Mock(),
			request_tracklist_redraw=lambda number=number: hovered.append(number))
		fake = SimpleNamespace(
			gui=gui, inp=SimpleNamespace(mouse_position=(130, mouse_y), mouse_click=False, quick_drag=False),
			window_size=(1000, 800), prefs=SimpleNamespace(rating_whole_stars=False, rating_playtime_stars=False),
			star_store=Mock(get_rating=lambda _index: 0), album_star_store=Mock(), colours=Mock(),
			is_level_zero=lambda: True, fields=Mock())
		fake.coll = lambda rect, fake=fake: Tauon.coll(fake, rect)
		Tauon.draw_rating_widget(
			fake, 100, ry + ROW_H // 2 - 6, SimpleNamespace(index=number),
			row=(ry, ROW_H) if clip else None)
	return hovered


@pytest.mark.parametrize("mouse_y", [100 + ROW_H - 1, 100 + ROW_H, 100 + ROW_H + 1, 100 + ROW_H + 0.5])
def test_only_one_row_highlights_between_rows(mouse_y: float) -> None:
	assert len(hovered_rows(mouse_y, clip=True)) == 1


def test_unclipped_rows_overlap() -> None:
	# The bug: without the row bounds, the middle of two rows lights both
	assert hovered_rows(100 + ROW_H, clip=False) == [0, 1]
