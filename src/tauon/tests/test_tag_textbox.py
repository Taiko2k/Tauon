# Copyright © 2026, Tauon contributors

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
import sdl3

from tauon.t_modules import t_main, t_native
from tauon.t_modules.t_draw import TDraw
from tauon.t_modules.t_extra import ColourRGBA
from tauon.t_modules.t_tag_textbox import TagTextBox, ValueTextDraw

if TYPE_CHECKING:
	from collections.abc import Iterator


@pytest.fixture(params=[1, 2])
def rendered_input(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple]:
	scale = request.param
	assert sdl3.SDL_Init(0)
	surface = sdl3.SDL_CreateSurface(400 * scale, 120 * scale, sdl3.SDL_PIXELFORMAT_RGBA32)
	assert surface
	renderer = sdl3.SDL_CreateSoftwareRenderer(surface)
	assert renderer
	gui = SimpleNamespace(scale=scale, window_size=[400 * scale, 120 * scale], editline="", request_frame=Mock())
	inp = t_main.Input(gui)
	ddt = TDraw(renderer)
	ddt.scale = scale
	ddt.prime_font("Sans", 10, 13)
	ddt.max_text_texture_cache_items = 20
	canvas = sdl3.SDL_CreateTexture(
		renderer, sdl3.SDL_PIXELFORMAT_RGBA32, sdl3.SDL_TEXTUREACCESS_TARGET, 1000 * scale, 50 * scale
	)
	assert canvas
	sdl3.SDL_SetTextureBlendMode(canvas, sdl3.SDL_BLENDMODE_BLEND)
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
		colours=SimpleNamespace(level_green=ColourRGBA(80, 220, 120, 255), box_background=ColourRGBA(20, 20, 20, 255)),
		text_box_canvas=canvas,
		text_box_canvas_rect=sdl3.SDL_FRect(0, 0, 1000 * scale, 50 * scale),
		text_box_canvas_hide_rect=sdl3.SDL_FRect(0, 0, 1000 * scale, 50 * scale),
	)
	owner.coll = lambda rect: (
		rect[0] <= inp.mouse_position[0] < rect[0] + rect[2] and rect[1] <= inp.mouse_position[1] < rect[1] + rect[3]
	)
	box = TagTextBox(owner)
	monkeypatch.setattr(sdl3, "SDL_SetTextInputArea", Mock())

	# The native bridge is mocked, so nothing reaches the surface. A frame is
	# compared by the text it draws and where.
	drawn: list = []
	real_text = ddt.text

	def record_text(location, text, *args, **kwargs):
		drawn.append((tuple(location), text))
		return real_text(location, text, *args, **kwargs)

	ddt.text = record_text

	def render(width: int = 280) -> list:
		drawn.clear()
		box.draw(20 * scale, 20 * scale, ColourRGBA(240, 240, 240, 255), width=width * scale)
		return list(drawn)

	try:
		yield box, render
	finally:
		ddt.clear_text_cache()
		sdl3.SDL_DestroyTexture(canvas)
		sdl3.SDL_DestroyRenderer(renderer)
		sdl3.SDL_DestroySurface(surface)
		sdl3.SDL_Quit()


@pytest.mark.parametrize("delete_forward", [False, True])
def test_separator_is_one_editable_character(rendered_input: tuple, delete_forward: bool) -> None:
	box, render = rendered_input
	box.set_values(["One", "Two"])
	box.cursor_position = box.selection = 4 if delete_forward else 3
	if delete_forward:
		box.inp.key_del = True
	else:
		box.inp.backspace_press = 1
	render()
	assert box.values() == ["OneTwo"]
	assert box.cursor_position == 3
	box.inp.key_del = False
	assert box.separator not in box.text


def test_insert_replaces_selection_and_retains_literal_slashes(rendered_input: tuple) -> None:
	box, render = rendered_input
	box.set_values(["One remove Two/Three"])
	box.cursor_position = 9
	box.selection = 17
	box.insert_separator()
	assert box.values() == ["One", "Two/Three"]
	frame = render()
	assert frame
	assert render() == frame


def test_separator_has_measured_spacing_green_stroke_and_stable_caret(
	rendered_input: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
	box, render = rendered_input
	box.set_values(["One", "Two"])
	box.cursor_position = box.selection = 3
	proxy = ValueTextDraw(box.ddt, box.separator, box.gui.scale, box.tauon.colours.level_green)
	assert proxy.get_text_w(box.text, 13) == (
		box.ddt.get_text_w("One", 13) + proxy.separator_width(13) + box.ddt.get_text_w("Two", 13)
	)
	assert proxy.separator_width(13) > box.ddt.get_text_w(" / ", 13)
	# The native bridge is mocked, so check the draw calls instead of pixels
	drawn = []
	real_text = box.ddt.text
	monkeypatch.setattr(box.ddt, "text", lambda loc, text, colour, *args, **kw: drawn.append((text, colour)) or real_text(loc, text, colour, *args, **kw))
	render()
	assert ("/", box.tauon.colours.level_green) in drawn
	assert {text for text, _colour in drawn} >= {"One", "Two"}
	box.inp.key_left_press = True
	render()
	assert box.cursor_position == 4
	box.inp.key_left_press = False
	box.inp.key_right_press = True
	render()
	assert box.cursor_position == 3


def test_mouse_click_uses_full_separator_width(rendered_input: tuple) -> None:
	box, render = rendered_input
	box.set_values(["One", "Two"])
	proxy = ValueTextDraw(box.ddt, box.separator, box.gui.scale, box.tauon.colours.level_green)
	start = 20 * box.gui.scale + proxy.get_text_w("One", 13)
	box.inp.mouse_click = True
	box.inp.mouse_down = True
	box.inp.mouse_position = [start + proxy.separator_width(13) * 0.75, 24 * box.gui.scale]
	render()
	assert box.cursor_position == 3
	assert box.selection == 3


def test_typing_and_horizontal_scroll_are_stable(rendered_input: tuple) -> None:
	box, render = rendered_input
	box.set_values(["First " * 10, "Last / value"])
	box.cursor_position = box.selection = 0
	box.inp.input_text = "!"
	frame = render(width=160)
	assert frame
	assert box.offset > 0
	assert box.values()[-1] == "Last / value!"
	box.inp.input_text = ""
	assert render(width=160) == frame


def test_loaded_private_use_characters_and_newlines_are_preserved(rendered_input: tuple) -> None:
	box, render = rendered_input
	box.set_values(["Literal \ue000", "Two\nlines"])
	assert box.separator != "\ue000"
	assert box.values() == ["Literal \ue000", "Two\nlines"]
	render()
	assert box.values() == ["Literal \ue000", "Two\nlines"]


@pytest.mark.parametrize("cut", [False, True])
def test_clipboard_exports_visible_separator(rendered_input: tuple, monkeypatch: pytest.MonkeyPatch, cut: bool) -> None:
	box, render = rendered_input
	box.set_values(["One", "Two/Three"])
	box.highlight_all()
	clipboard = Mock()
	monkeypatch.setattr(t_native, "set_clipboard_text", clipboard)
	box.inp.key_ctrl_down = True
	box.inp.key_x_press = cut
	box.inp.key_c_press = not cut
	render()
	clipboard.assert_called_once_with("One / Two/Three")
	assert box.values() == ([] if cut else ["One", "Two/Three"])


@pytest.mark.parametrize("text", ["One / Two", "One /Two", "One/ Two", "One  /  Two / AC/DC"])
@pytest.mark.parametrize("method", ["type", "ctrl-v", "menu"])
def test_spaced_slash_input_creates_values(
	rendered_input: tuple, monkeypatch: pytest.MonkeyPatch, text: str, method: str
) -> None:
	box, render = rendered_input
	box.set_values([])
	if method == "type":
		box.inp.input_text = text
	else:
		monkeypatch.setattr(t_main, "copy_from_clipboard", lambda: text)
		monkeypatch.setattr(t_main, "has_clipboard_text", lambda: True)
		if method == "ctrl-v":
			box.inp.key_ctrl_down = box.inp.key_v_press = True
		else:
			box.paste()
	render()
	assert box.values() == (["One", "Two", "AC/DC"] if "AC/DC" in text else ["One", "Two"])
	assert box.cursor_position == box.selection == 0


def test_character_by_character_slash_typing(rendered_input: tuple) -> None:
	box, render = rendered_input
	box.set_values([])
	for character in "One / Two/ Three /Four":
		box.inp.input_text = character
		render()
		assert box.cursor_position == box.selection == 0
	assert box.values() == ["One", "Two", "Three", "Four"]


@pytest.mark.parametrize("method", ["ctrl-v", "menu"])
def test_pasted_trailing_space_on_slash_is_a_boundary(
	rendered_input: tuple, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
	box, render = rendered_input
	box.set_values(["OneTwo"])
	box.cursor_position = box.selection = 3
	monkeypatch.setattr(t_main, "copy_from_clipboard", lambda: "/ ")
	monkeypatch.setattr(t_main, "has_clipboard_text", lambda: True)
	if method == "menu":
		box.paste()
	else:
		box.inp.key_ctrl_down = box.inp.key_v_press = True
	render()
	assert box.values() == ["One", "Two"]
	assert box.cursor_position == box.selection == 3


def test_clipboard_roundtrip_keeps_value_boundaries(rendered_input: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
	box, render = rendered_input
	box.set_values(["One", "AC/DC", "One"])
	clipboard = Mock()
	monkeypatch.setattr(t_native, "set_clipboard_text", clipboard)
	box.copy()
	monkeypatch.setattr(t_main, "copy_from_clipboard", lambda: clipboard.call_args.args[0])
	monkeypatch.setattr(t_main, "has_clipboard_text", lambda: True)
	box.set_values([])
	box.inp.key_ctrl_down = box.inp.key_v_press = True
	render()
	assert box.values() == ["One", "AC/DC", "One"]


def test_disabled_conversion_keeps_spaced_slashes_literal(rendered_input: tuple) -> None:
	box, render = rendered_input
	box.auto_slash_conversion = False
	box.set_values(["Existing / literal"])
	box.inp.input_text = " / Added"
	render()
	assert box.values() == ["Existing / literal / Added"]
	box.auto_slash_conversion = True
	box.inp.input_text = " / Separate"
	render()
	assert box.values() == ["Existing / literal / Added", "Separate"]
