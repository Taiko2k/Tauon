"""The queue list fills whatever rect it is drawn into (t_main.QueueBox).

The Custom Layout's Queue widget draws the panel into its segment with
window_size narrowed to that segment. The list used to be clipped at
window_size[1] - gui.panelBY as well, so inside the widget it lost the preset
bottom bar's height and stopped short of the segment's bottom edge.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"

from tauon.t_modules.t_main import QueueBox  # noqa: E402


def make_box(window_h: int, panel_by: int, rows: int) -> QueueBox:
	box = QueueBox.__new__(QueueBox)
	box.header_h = 30
	box.footer_h = 34
	box.gap = 2
	box.scroll_position = 0
	box.window_size = [300, window_h]
	box.gui = SimpleNamespace(panelBY=panel_by, scale=1.0)
	items = [SimpleNamespace(tracks=None) for _ in range(rows)]
	box.pctl = SimpleNamespace(force_queue=items)
	box.row_height = lambda item: 40
	box.queue_rows = lambda: items
	return box


def test_list_reaches_bottom_of_widget_segment():
	# Widget: the segment is the whole (narrowed) window; the preset's bottom
	# bar height must not shave the list.
	box = make_box(window_h=500, panel_by=51, rows=20)
	top, bottom = QueueBox.list_bounds(box, 0, 500)
	assert (top, bottom) == (30, 500 - 34)
	rows, end_y, more = QueueBox.visible_rows(box, 0, 500)
	assert more
	assert rows[-1][2] + rows[-1][3] >= bottom - 42  # last visible row reaches the footer


def test_preset_rect_is_unchanged():
	# Preset: the queue rect already ends above the bottom bar.
	window_h, panel_y, panel_by = 700, 30, 51
	h = window_h - panel_y - panel_by
	box = make_box(window_h=window_h, panel_by=panel_by, rows=3)
	_top, bottom = QueueBox.list_bounds(box, panel_y, h)
	assert bottom == window_h - panel_by - 34
