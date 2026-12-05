# Copyright © 2026, Tauon contributors

from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_main import MessageBox

LINE_H = 16  # generous height for a 15pt title or 12pt subtitle at scale 1
BUTTON_H = 20


def render_confirm(
	subtext: str, subtext2: str = "", choices: list | None = None, press: str = ""
) -> tuple[tuple, list, list]:
	box = MessageBox.__new__(MessageBox)
	gui = SimpleNamespace(
		scale=1, message_text="Question?", message_subtext=subtext, message_subtext2=subtext2,
		message_mode="confirm", message_box=True, message_box_confirm_callback=None,
		message_box_no_callback=None, message_box_confirm_reference=(), keymaps=Mock(test=lambda _key: False),
		message_box_choices=choices)
	texts, buttons = [], []
	box.gui = gui
	box.inp = SimpleNamespace(
		mouse_click=False, key_return_press=False, right_click=False, key_esc_press=False,
		backspace_press=False, k_input=False)
	box.ddt = Mock(get_text_w=lambda text, _font: len(text) * 7)
	box.ddt.text = lambda pos, text, *_args: texts.append((pos[1], text))
	box.draw = Mock(button=lambda label, x, y, **kw: buttons.append((y, label, x, kw.get("w"))) or label == press)
	box.colours = Mock()
	box.window_size = (1000, 800)
	box.message_info_icon = Mock(h=20)
	box.tauon = Mock()
	box.render()
	if choices:
		gui.message_box_choices = choices
	return box.get_rect(), texts, buttons


@pytest.mark.parametrize(("subtext", "subtext2"), [("", ""), ("Detail line", ""), ("Detail", "More detail")])
def test_confirm_draws_subtitles_above_buttons_inside_box(subtext: str, subtext2: str) -> None:
	(_x, y, _w, h), texts, buttons = render_confirm(subtext, subtext2)
	assert [text for _y, text in texts] == ["Question?", *(line for line in (subtext, subtext2) if line)]
	text_bottom = max(text_y for text_y, _text in texts) + LINE_H
	button_y = {button[0] for button in buttons}
	assert len(button_y) == 1
	[button_y] = button_y
	assert button_y >= text_bottom
	assert button_y + BUTTON_H <= y + h


def test_open_message_box_is_not_level_zero() -> None:
	from tauon.t_modules.t_main import Tauon

	off = SimpleNamespace(active=False, enabled=False)
	gui = SimpleNamespace(
		press_off_level_zero=False, message_box=False, rename_folder_box=False, track_box=False,
		quick_search_mode=False, rename_playlist_box=False, box_over=False)
	fake = SimpleNamespace(
		gui=gui, radiobox=off, pref_box=off, search_over=off, milk_choose=off,
		milk_fullscreen=off, video=SimpleNamespace(fullscreen=off), trans_edit_box=off, generator_box=off, duplicate_import_box=off,
		tracklist_layout_panel=off, add_music_box=off, about_box=off, delete_files_box=off, shortcuts_sheet=off)
	assert Tauon.is_level_zero(fake, include_menus=False)
	gui.message_box = True
	assert not Tauon.is_level_zero(fake, include_menus=False)


def test_choice_box_draws_each_labelled_button_inside_box() -> None:
	choices = [("Analyse as one album", Mock()), ("Track gain only", Mock()), ("Cancel", None)]
	(x, _y, w, _h), _texts, buttons = render_confirm("Detail", choices=choices)
	assert [button[1] for button in buttons] == [label for label, _callback in choices]
	assert buttons[0][2] >= x
	assert buttons[-1][2] + buttons[-1][3] <= x + w
	assert all(left[2] + left[3] < right[2] for left, right in pairwise(buttons))


def test_choice_button_runs_only_its_callback() -> None:
	first, second = Mock(), Mock()
	_rect, _texts, buttons = render_confirm("", choices=[("One", first), ("Two", second), ("Three", None)], press="Two")
	first.assert_not_called()
	second.assert_called_once_with()
	assert [button[1] for button in buttons] == ["One", "Two"]
