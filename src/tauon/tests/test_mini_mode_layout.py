import os

os.environ["SDL_DISABLE_METADATA"] = "1" # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]    = "0" # Disable doc generation

from types import SimpleNamespace

from tauon.t_modules import t_native as sdl3

from tauon.t_modules import t_main
from tauon.t_modules.t_enums import GuiMode, MiniModeMode
from tauon.t_modules.t_main import Tauon


def make_tauon(mode: MiniModeMode, size: tuple[int, int], scale: float = 1.0) -> Tauon:
	tauon = Tauon.__new__(Tauon)
	tauon.window_size = list(size)
	tauon.logical_size = list(size)
	tauon.gui = SimpleNamespace(scale=scale, mode=GuiMode.MINI, window_control_hit_area_w=0, window_control_hit_area_h=0)
	tauon.prefs = SimpleNamespace(mini_mode_mode=mode)
	tauon.mini_lyrics = SimpleNamespace(drawer_open=lambda: False, hit_rects=[])
	tauon.inp = SimpleNamespace(key_shift_down=False, key_shiftr_down=False)
	tauon.search_over = SimpleNamespace(active=False)
	tauon.macos = False
	tauon.windows = False
	return tauon


def hit(tauon: Tauon, x: int, y: int) -> int:
	return tauon.hit_callback(x, y)


def test_strip_position_unchanged_for_normal_layouts() -> None:
	assert make_tauon(MiniModeMode.SQUARE, (350, 429)).mini_mode_strip_y() == 350
	assert make_tauon(MiniModeMode.LARGE, (420, 499)).mini_mode_strip_y() == 420
	assert make_tauon(MiniModeMode.SLATE, (350, 545)).mini_mode_strip_y() == 350
	# Square layouts overlay the strip on the art
	assert make_tauon(MiniModeMode.MINI, (330, 330)).mini_mode_strip_y() == 330 - 79
	assert make_tauon(MiniModeMode.MINI, (660, 660), scale=2).mini_mode_strip_y() == 660 - 158


def test_strip_stays_below_art_with_fractional_scale_rounding() -> None:
	# 350x429 at 1.25 scale can come back a pixel off either way
	assert make_tauon(MiniModeMode.SQUARE, (438, 536), scale=1.25).mini_mode_strip_y() == 438


def test_strip_inside_window_the_wm_kept_tiled() -> None:
	tauon = make_tauon(MiniModeMode.SQUARE, (1920, 1080))
	assert tauon.mini_mode_strip_y() == 1080 - 79

	slate = make_tauon(MiniModeMode.SLATE, (1920, 1080))
	assert 0 < slate.mini_mode_strip_y() < 1080


def test_slate_drawer_trim_keeps_strip_below_art() -> None:
	# Slate trims 80 of its 195 strip while the lyrics drawer is open
	tauon = make_tauon(MiniModeMode.SLATE, (350, 465 + 200))
	tauon.mini_lyrics.drawer_open = lambda: True
	tauon.mini_lyrics.drawer_trim = lambda base_w: 80
	tauon.mini_mode_base_logical = (350, 545)
	assert tauon.mini_mode_strip_y() == 350


def test_wide_window_text_strip_receives_clicks() -> None:
	tauon = make_tauon(MiniModeMode.SQUARE, (1920, 1080))
	assert hit(tauon, 960, 500) == sdl3.SDL_HITTEST_DRAGGABLE
	# Where the double-click-to-restore text is drawn
	assert hit(tauon, 960, 1080 - 79 + 20) == sdl3.SDL_HITTEST_NORMAL


def test_tab_mode_hit_test_unchanged() -> None:
	tauon = make_tauon(MiniModeMode.TAB, (330, 80))
	assert hit(tauon, 200, 40) == sdl3.SDL_HITTEST_DRAGGABLE


class _SDLStub:
	"""Swallows SDL window calls; tracks the window position."""

	def __init__(self, position: tuple[int, int]) -> None:
		self.position = position
		self.moved_to = None
		self.window_size = (1000, 700)
		self.pixel_size = (1000, 700)
		self.set_size = None

	def get_window_size(self, _window) -> tuple[int, int]:
		return self.window_size

	def get_window_size_in_pixels(self, _window) -> tuple[int, int]:
		return self.pixel_size

	def set_window_size(self, _window, w, h) -> None:
		self.set_size = (w, h)

	def SDL_GetWindowPosition(self, _window, x, y) -> None:
		x.contents.value, y.contents.value = self.position

	def SDL_SetWindowPosition(self, _window, x, y) -> None:
		self.moved_to = (x, y)

	def __getattr__(self, name):
		return lambda *args: None


def make_switchable(monkeypatch, mini_position: tuple[int, int]) -> tuple[Tauon, _SDLStub]:
	stub = _SDLStub(mini_position)
	monkeypatch.setattr(t_main, "sdl3", stub)
	tauon = make_tauon(MiniModeMode.SQUARE, (350, 429))
	tauon.gui.update_layout = False
	tauon.gui.request_frame = lambda: None
	tauon.gui.fullscreen = False
	tauon.gui.save_position = (100, 200)
	tauon.gui.mini_mode_return_maximized = True
	tauon.inp = SimpleNamespace(mouse_down=False, mouse_up=False, mouse_click=False)
	tauon.prefs.mini_mode_on_top = False
	tauon.prefs.scale_want = 1.0
	tauon.wayland = True
	tauon.t_window = None
	tauon.draw_border = False
	tauon.mini_mode = SimpleNamespace(was_borderless=True, save_position=[5, 5])
	tauon.mini_lyrics.drawer_open = lambda: False
	tauon.mini_mode_wm_forced_floating = True
	tauon.mini_mode_wm_was_floating = False
	tauon._is_wayland_standalone_wm = lambda: True
	tauon._window_is_maximized = lambda: False
	tauon.wm_calls = []
	tauon._set_wayland_mini_mode_window_state = lambda entering, w=0, h=0, reset_tracking=True: tauon.wm_calls.append(reset_tracking)
	return tauon, stub


def test_switching_layout_keeps_full_window_state(monkeypatch) -> None:
	tauon, stub = make_switchable(monkeypatch, mini_position=(900, 50))
	tauon.prefs.mini_mode_mode = MiniModeMode.LARGE

	tauon.set_mini_mode()

	assert tauon.gui.save_position == (100, 200)
	assert tauon.gui.mini_mode_return_maximized
	assert tauon.mini_mode.was_borderless
	assert tauon.wm_calls == [False]
	# The mini window stays where it is
	assert stub.moved_to is None
	assert tauon.logical_size == [420, 499]


def enter_mini(monkeypatch, scale: float, window: tuple[int, int], pixels: tuple[int, int]) -> _SDLStub:
	tauon, stub = make_switchable(monkeypatch, mini_position=(900, 50))
	tauon.prefs.mini_mode_mode = MiniModeMode.SQUARE_LARGE
	tauon.prefs.scale_want = scale
	tauon.gui.scale = scale
	stub.window_size = window
	stub.pixel_size = pixels
	tauon.set_mini_mode()
	return stub


def test_mini_window_follows_ui_scale_without_density(monkeypatch) -> None:
	# X11 and Windows: window units are pixels, so the UI scale sizes the window (#2483)
	assert enter_mini(monkeypatch, 2.0, (1000, 700), (1000, 700)).set_size == (860, 860)


def test_mini_window_not_scaled_twice_on_hidpi(monkeypatch) -> None:
	# Wayland/macOS at 2x density: the compositor already doubles the window
	assert enter_mini(monkeypatch, 2.0, (1000, 700), (2000, 1400)).set_size == (430, 430)


def test_mini_window_scale_above_density(monkeypatch) -> None:
	# 2.1x UI scale on a 1.5x display
	assert enter_mini(monkeypatch, 2.1, (1000, 700), (1500, 1050)).set_size == (602, 602)
