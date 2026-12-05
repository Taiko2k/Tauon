# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

from types import SimpleNamespace

from tauon.t_modules.t_main import Menu, MenuItem


class TextMeasure:
	def get_text_w(self, text: str, _font: int) -> int:
		return len(text) * 10


def make_menu(width: int = 100, show_icons: bool = False) -> Menu:
	menu = Menu.__new__(Menu)
	menu.gui = SimpleNamespace(scale=1, panelY=0)
	menu.ddt = TextMeasure()
	menu.inp = SimpleNamespace(mouse_position=[0, 0], view_window=None, to_screen=lambda x, y: (x, y))
	menu.window_size = [300, 300]
	menu.base_v_size = 22
	menu.request_width = width
	menu.show_icons = show_icons
	menu.font = 412
	menu.items = []
	menu.subs = []
	menu.sub_builders = {}
	menu.tauon = SimpleNamespace(aero=SimpleNamespace(active=False))
	menu.sub_number = 0
	menu.reference = None
	menu._submenu_widths = []
	menu._widths_dirty = True
	menu._has_dynamic_labels = False
	menu._dynamic_labels = {}
	menu.popup_window = None
	menu._hover_main = None
	menu._hover_sub = None
	menu._hover_seen = None
	menu.active = False
	menu.id = 1
	menu.spring_loading_timer = SimpleNamespace(set=lambda: None)
	menu.rescale()
	return menu


def test_activation_sizes_displayed_label_before_popup_placement() -> None:
	menu = make_menu()
	menu.add(MenuItem(
		"Short", lambda: None,
		render_func=lambda ref: SimpleNamespace(text=ref), pass_ref_deco=True,
		check_test=lambda: True, hint="Ctrl+A",
	))
	menu.activate("Translated label", position=[100, 40])

	assert menu.w == 12 + 16 + len("Translated label") * 10 + 9 + len("Ctrl+A") * 10 + 4
	assert menu.use_popup


def test_submenu_sizes_translated_labels_and_stepper_controls() -> None:
	menu = make_menu()
	menu.add_sub("More", 80)
	menu.add_to_sub(0, MenuItem("Translated submenu label", lambda: None, icon=object(), check_test=lambda: True))
	menu.add_sub("Controls", 80)
	menu.add_incrementor_to_sub(1, "Translated stepper label", lambda _ref: 1, lambda _ref: None, lambda _ref: None)
	menu.activate(position=[10, 40])
	menu.sub_active = 0

	assert menu.submenu_size()[0] == 10 + 24 + 16 + len("Translated submenu label") * 10 + 10
	menu.sub_active = 1
	assert menu.submenu_size()[0] == 10 + len("Translated stepper label") * 10 + 2 * menu.h + 32


def test_open_menu_grows_when_displayed_label_changes() -> None:
	menu = make_menu()
	label = {"text": "Short"}
	menu.add(MenuItem("Short", lambda: None, render_func=lambda: SimpleNamespace(text=label["text"])))
	menu.activate(position=[10, 40])
	initial_width = menu.w
	assert not menu.dynamic_labels_changed()
	label["text"] = "A much longer label"
	assert menu.dynamic_labels_changed()
	menu.update_widths()

	assert menu.w > initial_width
	assert menu.w >= 12 + len(label["text"]) * 10 + 9
	assert not menu.dynamic_labels_changed()


def test_rebuilt_menu_is_measured_again_while_open() -> None:
	menu = make_menu()
	menu.add(MenuItem("Short", lambda: None))
	menu.activate(position=[10, 40])
	initial_width = menu.w
	menu.items = []
	menu.add(MenuItem("A much longer translated label", lambda: None))

	assert menu.needs_width_update()
	menu.update_widths()
	assert menu.w > initial_width
