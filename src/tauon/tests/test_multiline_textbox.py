# Copyright © 2026, Tauon contributors

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
import sdl3

from tauon.t_modules import t_main
from tauon.t_modules.t_draw import TDraw
from tauon.t_modules.t_extra import ColourRGBA

if TYPE_CHECKING:
	from collections.abc import Iterator


@pytest.fixture(params=[1, 2])
def rendered_editor(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple]:
	scale = request.param
	assert sdl3.SDL_Init(0)
	surface = sdl3.SDL_CreateSurface(400 * scale, 280 * scale, sdl3.SDL_PIXELFORMAT_RGBA32)
	assert surface
	renderer = sdl3.SDL_CreateSoftwareRenderer(surface)
	assert renderer
	gui = SimpleNamespace(scale=scale, window_size=[400 * scale, 280 * scale], editline="", request_frame=Mock())
	inp = t_main.Input(gui)
	ddt = TDraw(renderer)
	ddt.scale = scale
	ddt.prime_font("Sans", 10, 13)
	ddt.max_text_texture_cache_items = 20
	owner = SimpleNamespace(
		gui=gui,
		inp=inp,
		ddt=ddt,
		renderer=renderer,
		t_window=None,
		fields=SimpleNamespace(add=Mock()),
		field_menu=SimpleNamespace(active=False, activate=Mock()),
		animate_monitor_timer=Mock(),
		pixel_to_logical=lambda value: round(value / scale),
		set_text_input_area=lambda *args, **kwargs: None,
	)
	owner.coll = lambda rect: (
		rect[0] <= inp.mouse_position[0] < rect[0] + rect[2] and rect[1] <= inp.mouse_position[1] < rect[1] + rect[3]
	)
	box = t_main.MultiLineTextBox(owner)
	monkeypatch.setattr(sdl3, "SDL_SetTextInputArea", Mock())

	# The native bridge is mocked, so nothing reaches the surface. Each frame is
	# compared by the text it draws and where, which is what a jump would change.
	drawn: list = []
	real_text = ddt.text

	def record_text(location, text, *args, **kwargs):
		drawn.append((tuple(location), text))
		return real_text(location, text, *args, **kwargs)

	ddt.text = record_text

	def render(
		scroll: int = 0, *, width: int = 140, height: int = 64, x: int = 20, y: int = 20, active: bool = True
	) -> tuple:
		drawn.clear()
		delta = box.draw(
			x * scale,
			y * scale,
			ColourRGBA(240, 240, 240, 255),
			width=width * scale,
			height=height * scale,
			scroll=scroll,
			active=active,
			bounded=True,
		)
		return delta, list(drawn)

	try:
		yield box, render
	finally:
		ddt.clear_text_cache()
		sdl3.SDL_DestroyRenderer(renderer)
		sdl3.SDL_DestroySurface(surface)
		sdl3.SDL_Quit()


@pytest.mark.parametrize(
	"text", ["", "\n", "\nFirst\n\nLast\n", "First\r\n\r\nLast", "日本語 😀\nSecond line", "x" * 200]
)
def test_layout_preserves_text_and_caret_tracks_rendered_last_line(rendered_editor: tuple, text: str) -> None:
	box, render = rendered_editor
	box.set_text(text)
	render(height=220)
	assert "".join(box.visible_lines) == text
	assert box.which_line_by_char(0) == len(box.visible_lines) - 1
	x, y = box.pixel_position_from_cursor_position()
	assert y == box.line_ys[-1]
	assert x == box.ddt.get_text_w(box.visible_lines[-1].lstrip("\r\n"), 13)
	assert all(height > 0 for height in box.line_heights)


def test_typing_rewraps_before_paint_and_has_no_following_frame_jump(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("Beginning " + "long text " * 20)
	render(height=220)
	box.inp.input_text = " new ending " * 3
	delta, pixels = render(height=220)
	assert box.layout_key[0] == box.text
	assert len(box.visible_lines) > 1
	assert box.offset == 0
	box.inp.input_text = ""
	settled_delta, settled_pixels = render(scroll=delta, height=220)
	assert settled_delta == 0
	assert settled_pixels == pixels


def test_vertical_scroll_survives_idle_frames_and_further_typing(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("\n".join(f"Line {index}" for index in range(25)))
	box.inp.input_text = "!"
	scroll, pixels = render()
	assert scroll > 0
	box.inp.input_text = ""
	for _repetition in range(3):
		delta, next_pixels = render(scroll)
		assert delta == 0
		assert next_pixels == pixels
	box.inp.input_text = "?"
	delta, typed_pixels = render(scroll)
	assert delta == 0
	box.inp.input_text = ""
	assert render(scroll)[1] == typed_pixels


def test_resize_and_move_update_wrapping_canvas_and_click_origin(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("word " * 30)
	render(height=220)
	old_lines = len(box.visible_lines)
	render(width=70, height=140, x=70, y=60)
	assert len(box.visible_lines) > old_lines
	assert box.canvas_size == (70 * box.gui.scale, 140 * box.gui.scale)
	assert box.x == 70 * box.gui.scale
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.inp.mouse_position = [box.x + 1, round(box.y + box.line_heights[0] / 2)]
	render(width=70, height=140, x=70, y=60)
	assert box.cursor_position == len(box.text)
	assert box.which_line_by_char(box.cursor_position) == 0


def test_font_fallback_and_blank_lines_use_real_line_heights(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("Plain\n😀\n\nLast")
	render(height=180)
	assert len(box.line_heights) == 4
	for line, (top, height) in enumerate(zip(box.line_ys, box.line_heights, strict=True)):
		box.set_cursor_from_click(0, False, (box.x, box.y + top + height / 2))
		assert box.which_line_by_char(box.cursor_position) == line
		assert box.pixel_position_from_cursor_position()[1] == top
	box.switch_lines(0, True)
	assert box.which_line_by_char(box.cursor_position) == 2
	box.switch_lines(0, False)
	assert box.which_line_by_char(box.cursor_position) == 3


def test_newline_and_paste_stabilize_layout_in_same_frame(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("First")
	box.inp.key_return_press = True
	delta, pixels = render(height=120)
	assert box.text == "First\n"
	assert box.partial_line_from_char(0) == ""
	assert len(box.visible_lines) == 2
	box.inp.key_return_press = False
	assert render(delta, height=120)[1] == pixels
	box.paste_text = "Second\r\n Third\n"
	render(height=120)
	assert box.text == "First\nSecond\n Third\n"
	assert "".join(box.visible_lines) == box.text


def test_wheel_scroll_stays_put_and_deleting_text_clamps_viewport(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("Line\n" * 50)
	render()
	box.inp.mouse_position = [30 * box.gui.scale, 30 * box.gui.scale]
	box.inp.mouse_wheel = -2
	scroll, pixels = render()
	assert scroll > 0
	assert box.inp.mouse_wheel == 0
	assert render(scroll) == (0, pixels)
	box.highlight_all()
	box.inp.input_text = "Short"
	delta, pixels = render(scroll)
	assert scroll + delta == 0
	box.inp.input_text = ""
	assert render() == (0, pixels)


def test_multiline_selection_does_not_shift_text_when_cleared(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("First line\nSecond 😀\nThird")
	box.highlight_all()
	highlight = ColourRGBA(40, 120, 180, 255)
	box.ddt.rect = Mock(wraps=box.ddt.rect)

	def highlights() -> list:
		return [call for call in box.ddt.rect.call_args_list if call.args[1] == highlight]

	selected_delta, selected_pixels = render(height=140)
	assert selected_delta == 0
	assert highlights()
	box.ddt.rect.reset_mock()
	box.selection = box.cursor_position
	plain_delta, plain_pixels = render(height=140)
	assert plain_delta == 0
	assert not highlights()
	assert box.offset == 0
	assert render(height=140)[1] == plain_pixels


def test_font_metrics_refresh_and_taller_text_is_not_clipped_at_top(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("First line\nword " * 3)
	render(height=220)
	old_height = box.content_height
	box.ddt.prime_font("Sans", 16, 13)
	render(height=220)
	assert box.content_height > old_height
	assert box.text_origin >= 0
	assert box.y >= 20 * box.gui.scale


def test_blank_line_selection_has_visible_highlight(rendered_editor: tuple) -> None:
	box, render = rendered_editor
	box.set_text("\n\n")
	box.highlight_all()
	box.ddt.rect = Mock(wraps=box.ddt.rect)
	render()
	highlights = [call.args[0] for call in box.ddt.rect.call_args_list if call.args[1] == ColourRGBA(40, 120, 180, 255)]
	assert highlights
	assert all(rect[2] > 0 and rect[3] > 0 for rect in highlights)
