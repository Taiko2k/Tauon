# Copyright © 2026, Tauon contributors

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_extra import ColourRGBA
from tauon.t_modules.t_main import Menu, MenuItem


@pytest.mark.parametrize("scale", [1, 2])
@pytest.mark.parametrize(("selected", "present"), [(True, True), (True, False), (False, True), (False, False)])
def test_secondary_menu_state_keeps_selection_accent_and_empty_outline(
	scale: int, selected: bool, present: bool
) -> None:
	menu = Menu.__new__(Menu)
	menu.gui = SimpleNamespace(scale=scale)
	menu.ddt = Mock()
	menu.popup_window = None
	menu.colours = SimpleNamespace(
		toggle_box_on=ColourRGBA(40, 200, 120, 255),
		menu_text=ColourRGBA(240, 240, 240, 255),
		menu_text_disabled=ColourRGBA(100, 100, 100, 255),
	)
	menu.h = 22 * scale
	item = MenuItem("Cover", lambda: None, check_test=lambda: selected, check_secondary_test=lambda: present)
	assert menu.draw_check_box(item, 12 * scale, 20 * scale) == 16 * scale
	if selected or present:
		menu.render_ddt.rect.assert_called_once()
		rect, colour = menu.render_ddt.rect.call_args.args
		assert rect[2:] == (9 * scale, 9 * scale)
		assert colour == (menu.colours.toggle_box_on if selected else ColourRGBA(96, 96, 96, 255))
	else:
		assert menu.render_ddt.rect.call_count == 4
		assert all(call.args[1].a < 255 for call in menu.render_ddt.rect.call_args_list)
