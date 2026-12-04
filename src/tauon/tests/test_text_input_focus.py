"""Text input follows text field focus so an on-screen keyboard can show (#2214)"""
from tauon.t_modules.t_text_input import TAP_LIFETIME, TextInputFocus, key_text

FIELD_RECT = (100, 100, 200, 20)
INSIDE = (150, 110)
OUTSIDE = (10, 10)


class Clock:
	def __init__(self) -> None:
		self.now = 100.0

	def __call__(self) -> float:
		return self.now


def make() -> tuple[TextInputFocus, list[str], Clock]:
	calls: list[str] = []
	clock = Clock()
	focus = TextInputFocus(start=lambda: calls.append("start"), stop=lambda: calls.append("stop"), clock=clock)
	focus.launch()
	calls.clear()
	return focus, calls, clock


def frame(focus: TextInputFocus, field: object | None = None) -> None:
	if field is not None:
		focus.field_drawn(field, FIELD_RECT)
	focus.end_frame()


def test_keyboard_idle_stays_on() -> None:
	focus, calls, _ = make()
	for _frame in range(3):
		frame(focus)
	assert focus.on
	assert calls == []


def test_keyboard_field_focus_changes_nothing() -> None:
	focus, calls, _ = make()
	frame(focus, object())
	frame(focus, object())
	frame(focus)
	assert focus.on
	assert calls == []


def test_touch_then_field_takes_focus_starts() -> None:
	# e.g. search opened from a menu by touch: its field types straight away
	focus, calls, _ = make()
	focus.touched(*OUTSIDE)
	frame(focus)
	assert calls == ["stop"]
	field = object()
	frame(focus, field)
	frame(focus, field)
	assert calls == ["stop", "start"]


def test_page_without_focused_field_stays_off() -> None:
	# e.g. settings opened by touch: fields show but none has focus
	focus, calls, _ = make()
	focus.touched(*OUTSIDE)
	for _frame in range(3):
		frame(focus)
	assert not focus.on
	assert calls == ["stop"]


def test_tap_into_field_after_release_starts() -> None:
	focus, calls, clock = make()
	focus.touched(*INSIDE)
	frame(focus)  # finger down: not focused yet
	clock.now += 0.2
	field = object()
	frame(focus, field)  # released: the field takes focus
	assert calls == ["stop", "start"]
	assert focus.on


def test_tapping_focused_field_restarts() -> None:
	# Brings back a keyboard the user dismissed
	focus, calls, _ = make()
	field = object()
	focus.touched(*INSIDE)
	frame(focus, field)
	calls.clear()
	focus.touched(*INSIDE)
	frame(focus, field)
	assert calls == ["stop", "start"]
	focus.touched(*OUTSIDE)
	frame(focus, field)
	assert calls == ["stop", "start"]


def test_stale_tap_is_ignored() -> None:
	focus, calls, clock = make()
	field = object()
	focus.touched(*INSIDE)
	frame(focus, field)
	calls.clear()
	focus.touched(*INSIDE)
	clock.now += TAP_LIFETIME + 0.1
	frame(focus, field)
	assert calls == []


class QuietField:
	tap_to_type = True


def test_tap_to_type_field_waits_for_a_tap() -> None:
	# e.g. the settings search box, focused because settings opened
	focus, calls, clock = make()
	field = QuietField()
	focus.touched(*OUTSIDE)
	frame(focus, field)
	frame(focus, field)
	assert not focus.on
	assert calls == ["stop"]
	focus.touched(*INSIDE)
	frame(focus, field)
	frame(focus, field)
	assert focus.on
	assert calls == ["stop", "start"]


def test_tap_to_type_field_takes_a_physical_key() -> None:
	focus, calls, _ = make()
	field = QuietField()
	focus.touched(*OUTSIDE)
	frame(focus, field)
	assert focus.key_pressed() is True
	frame(focus, field)
	assert focus.on
	assert calls == ["stop", "start"]


def test_moving_between_fields_after_touch_restarts() -> None:
	focus, calls, _ = make()
	a, b = object(), object()
	focus.touched(*OUTSIDE)
	frame(focus, a)
	frame(focus, b)
	assert calls == ["stop", "start", "stop", "start"]


def test_blur_after_touch_stops() -> None:
	focus, calls, _ = make()
	focus.touched(*INSIDE)
	frame(focus, object())
	frame(focus)  # tapped away
	assert calls == ["stop", "start", "stop"]
	assert not focus.on


def test_key_turns_text_input_back_on() -> None:
	focus, calls, _ = make()
	focus.touched(*OUTSIDE)
	frame(focus)
	assert focus.key_pressed() is True  # this key's text was missed
	assert focus.on
	assert focus.key_pressed() is False
	frame(focus)
	assert focus.on
	assert calls == ["stop", "start"]


def test_keys_in_a_field_keep_touch_mode() -> None:
	# On-screen keyboard keys arrive as key presses while the field has focus
	focus, _, _ = make()
	focus.touched(*INSIDE)
	frame(focus, object())
	assert focus.key_pressed() is False
	frame(focus)
	assert not focus.on


def test_key_text() -> None:
	assert key_text(ord("a")) == "a"
	assert key_text(ord("Ж")) == "Ж"
	assert key_text(13) == ""  # return
	assert key_text(127) == ""  # delete
	assert key_text((1 << 30) | 58) == ""  # F1
