# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""FeuxBar's draggable pod divider (t_custom.FeuxBar._drag_divider).

The divider between the now-playing pod and the transport is the user's to
drag: it moves width between the track title and the scrub bar. These drive the
real method with stubbed collaborators, checking that it tracks the pointer,
stays within bounds, keeps its proportions across a UI scale change, and does
not bank width a narrow panel cannot show.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"]    = "0"

from tauon.t_modules.t_custom import FeuxBar

POD3_W = 300  # a plausible right-pod width; held constant across these tests


def make_bar(scale: float = 1.0, pod: float = FeuxBar.POD1_W) -> FeuxBar:
	"""A FeuxBar with just the collaborators _drag_divider touches."""
	bar = FeuxBar.__new__(FeuxBar)
	bar.gui = SimpleNamespace(
		scale=scale, custom_edit=False, cursor_want=0,
		update_on_drag=False, request_frame=lambda: None)
	bar.inp = SimpleNamespace(
		mouse_position=[0, 0], mouse_click=False, d_mouse_click=False,
		mouse_down=False, global_clicked=False)
	bar.tauon = SimpleNamespace(prefs=SimpleNamespace(feux_panel_pod1_w=pod))
	bar.fields = SimpleNamespace(add=lambda _rect: None)
	bar.coll = lambda rect: (
		rect[0] <= bar.inp.mouse_position[0] < rect[0] + rect[2]
		and rect[1] <= bar.inp.mouse_position[1] < rect[1] + rect[3])
	bar.pod1_drag = False
	bar.pod1_grab = 0.0
	return bar


def layout(bar: FeuxBar, w: int, h: int) -> tuple[int, int, int]:
	"""The three terms render() derives before it calls _drag_divider."""
	s = bar._s
	art = max(s(20), h - 2 * s(FeuxBar.PAD))
	grown = art - s(FeuxBar.ART)
	room = max(s(110) + grown, w - POD3_W - s(250))
	base = min(max(bar.tauon.prefs.feux_panel_pod1_w, FeuxBar.POD1_MIN_W), FeuxBar.POD1_MAX_W)
	return min(s(base) + grown, room), grown, room


def press(bar: FeuxBar, x: float, y: float, *, double: bool = False) -> None:
	bar.inp.mouse_position[:] = [x, y]
	bar.inp.mouse_click = True
	bar.inp.d_mouse_click = double
	bar.inp.mouse_down = True


def move(bar: FeuxBar, x: float, y: float) -> None:
	bar.inp.mouse_position[:] = [x, y]
	bar.inp.mouse_click = False
	bar.inp.d_mouse_click = False
	bar.inp.mouse_down = True


def drag_to(bar: FeuxBar, w: int, h: int, grab_x: float, to_x: float) -> float:
	"""Press on the divider, drag to `to_x`, release. Returns the new pod width."""
	divider, grown, room = layout(bar, w, h)
	press(bar, grab_x, h // 2)
	bar._drag_divider(0, h, divider, grown, room)
	move(bar, to_x, h // 2)
	divider, grown, room = layout(bar, w, h)
	bar._drag_divider(0, h, divider, grown, room)
	bar.inp.mouse_down = False
	divider, grown, room = layout(bar, w, h)
	bar._drag_divider(0, h, divider, grown, room)
	assert not bar.pod1_drag, "release should end the drag"
	return bar.tauon.prefs.feux_panel_pod1_w


def test_divider_tracks_the_pointer_one_to_one() -> None:
	for scale in (1.0, 1.5, 2.0):
		# The window scales with the UI, so `room` never caps the sweep and it
		# is the pointer tracking under test rather than the width clamp.
		w = round(1600 * scale)
		for panel_h in (66, 96):
			h = round(panel_h * scale)
			bar = make_bar(scale, pod=350.0)
			start = layout(bar, w, h)[0]
			for dx in (-60, -5, 7, 90):
				bar.tauon.prefs.feux_panel_pod1_w = 350.0
				drag_to(bar, w, h, start, start + dx)
				assert layout(bar, w, h)[0] == start + dx, (scale, panel_h, dx)


def test_grab_offset_is_kept_so_the_line_does_not_jump() -> None:
	# Grabbing 3px off centre and moving 40px right moves the line 40px, not 43.
	bar = make_bar()
	start = layout(bar, 1600, 66)[0]
	drag_to(bar, 1600, 66, start + 3, start + 43)
	assert layout(bar, 1600, 66)[0] == start + 40


def test_drag_is_clamped_to_the_bounds() -> None:
	bar = make_bar()
	assert drag_to(bar, 1600, 66, layout(bar, 1600, 66)[0], -5000) == FeuxBar.POD1_MIN_W
	assert drag_to(bar, 1600, 66, layout(bar, 1600, 66)[0], 5000) == FeuxBar.POD1_MAX_W


def test_the_floor_is_the_default_width() -> None:
	# The drag only ever buys the title more room: dragged left from a width it
	# was already given, it stops at the default rather than eating into it.
	assert FeuxBar.POD1_MIN_W == FeuxBar.POD1_W
	bar = make_bar(pod=430.0)
	start = layout(bar, 1600, 66)[0]
	assert drag_to(bar, 1600, 66, start, start - 90) == 340.0   # still above it
	start = layout(bar, 1600, 66)[0]
	assert drag_to(bar, 1600, 66, start, start - 300) == float(FeuxBar.POD1_W)
	# And from the default, a leftward drag does nothing at all.
	start = layout(bar, 1600, 66)[0]
	assert drag_to(bar, 1600, 66, start, start - 120) == float(FeuxBar.POD1_W)


def test_a_narrow_panel_banks_no_width_it_cannot_show() -> None:
	# Dragged hard right against a narrow panel, the stored width stops at what
	# the panel can actually give -- so widening the window later doesn't make
	# the title lurch out to a width that was never visible.
	bar = make_bar()
	w, h = 900, 66
	drag_to(bar, w, h, layout(bar, w, h)[0], 5000)
	pod, _grown, room = layout(bar, w, h)
	assert pod == room
	assert bar.tauon.prefs.feux_panel_pod1_w < FeuxBar.POD1_MAX_W


def test_the_stored_width_holds_its_proportions_across_a_scale_change() -> None:
	# Drag at 1x, then read the layout back at 2x: the divider sits at the same
	# fraction of a window that scaled with it.
	bar = make_bar(1.0)
	drag_to(bar, 1600, 66, layout(bar, 1600, 66)[0], 420)
	at_1x = layout(bar, 1600, 66)[0] / 1600
	bar.gui.scale = 2.0
	at_2x = layout(bar, 3200, 132)[0] / 3200
	assert abs(at_1x - at_2x) < 0.005


def test_hover_and_drag_show_the_resize_cursor() -> None:
	bar = make_bar()
	divider, grown, room = layout(bar, 1600, 66)
	bar.inp.mouse_position[:] = [divider, 33]
	bar._drag_divider(0, 66, divider, grown, room)
	assert bar.gui.cursor_want == 1
	# Held while dragging, even once the pointer outruns the hot spot.
	press(bar, divider, 33)
	bar._drag_divider(0, 66, divider, grown, room)
	bar.gui.cursor_want = 0
	move(bar, divider + 400, 33)
	bar._drag_divider(0, 66, *layout(bar, 1600, 66))
	assert bar.gui.cursor_want == 1


def test_the_grab_consumes_the_click() -> None:
	# Otherwise the title's click-through underneath would also fire, jumping
	# the view to the playing track on every drag.
	bar = make_bar()
	divider, grown, room = layout(bar, 1600, 66)
	press(bar, divider, 33)
	bar._drag_divider(0, 66, divider, grown, room)
	assert not bar.inp.mouse_click
	assert bar.pod1_drag


def test_a_click_away_from_the_divider_is_left_alone() -> None:
	bar = make_bar()
	divider, grown, room = layout(bar, 1600, 66)
	press(bar, divider - 40, 33)
	bar._drag_divider(0, 66, divider, grown, room)
	assert bar.inp.mouse_click
	assert not bar.pod1_drag


def test_double_click_restores_the_default() -> None:
	bar = make_bar(pod=480.0)
	divider, grown, room = layout(bar, 1600, 66)
	press(bar, divider, 33, double=True)
	bar._drag_divider(0, 66, divider, grown, room)
	assert bar.tauon.prefs.feux_panel_pod1_w == FeuxBar.POD1_W
	assert not bar.pod1_drag


def test_the_layout_editor_keeps_the_divider_inert() -> None:
	bar = make_bar()
	bar.gui.custom_edit = True
	divider, grown, room = layout(bar, 1600, 66)
	press(bar, divider, 33)
	bar._drag_divider(0, 66, divider, grown, room)
	assert bar.inp.mouse_click, "the editor drives the real mouse itself"
	assert not bar.pod1_drag
	assert bar.gui.cursor_want == 0


def test_the_default_reproduces_the_previous_fixed_layout() -> None:
	# The pref's default is the width the divider used to be hard-coded at, so
	# an existing setup looks the same until it is dragged.
	for scale in (1.0, 1.25, 1.5, 2.0):
		bar = make_bar(scale)
		pod = layout(bar, round(1400 * scale), round(FeuxBar.PANEL_H * scale))[0]
		assert abs(pod - round(FeuxBar.POD1_W * scale)) <= 2, scale
