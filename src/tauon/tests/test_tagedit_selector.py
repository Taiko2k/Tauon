# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

from collections.abc import Callable
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_tagedit import TagDocument, TagEditSession
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio
editor = fixtures.editor


@pytest.fixture
def selector(editor: tuple, make_audio: Callable) -> tuple:
	box = editor[0]
	paths = [make_audio("flac", f"track_{index:02}") for index in range(20)]
	for index, path in enumerate(paths):
		doc = TagDocument(path)
		doc.set_main("title", f"Title {index:02}")
		doc.save()
	box.session = TagEditSession(list(map(str, paths)))
	box._load_fields()
	box.coll = lambda rect: (
		rect[0] <= box.inp.mouse_position[0] < rect[0] + rect[2]
		and rect[1] <= box.inp.mouse_position[1] < rect[1] + rect[3]
	)
	box.scope_open = True
	return box, paths


def render_selector(box: object) -> tuple:
	box.fields.add.reset_mock()
	box.ddt.text.reset_mock()
	box.ddt.rect.reset_mock()
	box.render()
	track = next(call.args[0] for call in box.fields.add.call_args_list if call.args[0][2] == round(9 * box.gui.scale))
	names = [call.args[1] for call in box.ddt.text.call_args_list if call.args[1].startswith("track_")]
	return track, names


@pytest.mark.parametrize(("size", "scale"), [((780, 600), 1), ((560, 330), 1), ((1120, 660), 2)])
def test_selector_scrolls_to_both_ends_and_fits_window(selector: tuple, size: tuple, scale: int) -> None:
	box, paths = selector
	before = [path.read_bytes() for path in paths]
	box.window_size[:] = size
	box.gui.scale = scale
	track, first = render_selector(box)
	assert "track_00.flac" in first
	assert "track_19.flac" not in first
	box.inp.mouse_position = [track[0], track[1]]
	box.inp.mouse_wheel = -100
	box.capture_wheel()
	assert box.inp.mouse_wheel == 0
	track, last = render_selector(box)
	assert "track_19.flac" in last
	assert "track_00.flac" not in last
	assert box.inp.mouse_wheel == 0
	assert box.wheel_pending == 0
	for call in box.fields.add.call_args_list:
		x, y, width, height = call.args[0]
		assert 0 <= x < x + width <= size[0]
		assert 0 <= y < y + height <= size[1]
	assert not any(call.args[0] in ("<", ">") for call in box.draw.button.call_args_list)
	box.inp.mouse_wheel = 100
	box.capture_wheel()
	assert render_selector(box)[1] == first
	assert [path.read_bytes() for path in paths] == before


def test_fractional_wheel_input_accumulates_and_does_not_repeat(selector: tuple) -> None:
	box = selector[0]
	track, first = render_selector(box)
	box.inp.mouse_position = [track[0], track[1]]
	for count in range(1, 5):
		box.inp.mouse_wheel = -0.1
		box.capture_wheel()
		render_selector(box)
		assert box.scope_scroll == pytest.approx(count * 0.3)
	assert render_selector(box)[1] != first
	assert box.scope_scroll == pytest.approx(1.2)


def test_wheel_events_queue_until_foreground_render_and_request_a_frame(selector: tuple) -> None:
	box = selector[0]
	track, first = render_selector(box)
	box.inp.mouse_position = [track[0], track[1]]
	box.gui.request_frame.reset_mock()
	for wheel in (-0.25, -0.75):
		box.inp.mouse_wheel = wheel
		box.capture_wheel()
		assert box.inp.mouse_wheel == 0
	assert box.gui.request_frame.call_count == 2
	assert box.wheel_pending == -1
	assert render_selector(box)[1] != first
	assert box.scope_scroll == 3
	assert box.wheel_pending == 0


def test_scrollbar_grab_does_not_jump_and_drag_reaches_ends(selector: tuple) -> None:
	box = selector[0]
	track, initial = render_selector(box)
	thumb = next(call.args[0] for call in box.ddt.rect.call_args_list if call.args[0][2] == 5)
	box.inp.mouse_position = [track[0] + 3, thumb[1] + 3]
	box.inp.mouse_click = box.inp.mouse_down = True
	assert render_selector(box)[1] == initial
	assert box.scope_scroll == 0
	assert box.scope_dragging
	box.inp.mouse_position[1] = track[1] + track[3] + 100
	assert "track_19.flac" in render_selector(box)[1]
	assert box.session.selected_document is None
	box.inp.mouse_position[1] = track[1] - 100
	assert render_selector(box)[1] == initial
	box.inp.mouse_down = False
	render_selector(box)
	assert not box.scope_dragging


def test_filter_resets_scroll_and_uses_pending_titles(selector: tuple) -> None:
	box = selector[0]
	box.scope_scroll = 100
	render_selector(box)
	box.session.selected_document = 19
	box.session.stage_main("title", "Unique pending title")
	box.session.selected_document = None
	box.scope_filter.set_text("Unique pending")
	box.render()
	assert box.scope_scroll == 0
	assert not box.scope_dragging
	assert not box.show_message.called
	assert any(call.args[1] == "track_19.flac" for call in box.ddt.text.call_args_list)
	box.scope_filter.set_text("no matching files")
	box.fields.add.reset_mock()
	box.render()
	assert box.scope_scroll == 0
	assert not any(call.args[0][2] == 9 for call in box.fields.add.call_args_list)


def test_scrolled_selection_keeps_drafts_and_reopens_on_selected_track(selector: tuple) -> None:
	box = selector[0]
	box.scope_scroll = 100
	_scroll_track, names = render_selector(box)
	assert "track_19.flac" in names
	box.boxes["album"].set_text("Pending album")
	text = next(call for call in box.ddt.text.call_args_list if call.args[1] == "track_19.flac")
	box.inp.mouse_position = [text.args[0][0], text.args[0][1]]
	box.inp.mouse_click = True
	box.render()
	assert box.session.selected_document == 19
	assert not box.scope_open
	assert box.session.common_values("album", main=True) == ["Pending album"]
	assert all(changes.changed for changes in box.session.pending.values())
	box.render()
	ax, ay, aw, ah = box.scope_anchor
	box.inp.mouse_position = [ax + aw / 2, ay + ah / 2]
	box.inp.mouse_click = True
	# The dropdown itself is mocked; it reports a click when pressed
	box.draw.dropdown.side_effect = lambda *_args, **kwargs: bool(kwargs.get("press"))
	assert "track_19.flac" in render_selector(box)[1]
	assert box.scope_open


@pytest.mark.parametrize("mode", ["outside", "message", "escape", "loading", "error"])
def test_foreground_editor_consumes_wheel_even_when_list_cannot_scroll(
	editor: tuple, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
	box = editor[0]
	box.inp.mouse_wheel = -2
	box.inp.mouse_wheel_precise = True
	box.capture_wheel()
	assert box.inp.mouse_wheel == 0
	assert not box.inp.mouse_wheel_precise
	if mode == "message":
		box.gui.message_box = True
	elif mode == "escape":
		box.inp.key_esc_press = True
	elif mode == "loading":
		box.loading = True
	elif mode == "error":
		monkeypatch.setattr(box, "_render", Mock(side_effect=RuntimeError("render failure")))
	if mode == "error":
		with pytest.raises(RuntimeError, match="render failure"):
			box.render()
	else:
		box.render()
	assert box.inp.mouse_wheel == 0
	assert box.wheel_pending == 0


def test_inactive_editor_leaves_background_wheel_input_available(editor: tuple) -> None:
	box = editor[0]
	box.active = False
	box.inp.mouse_wheel = 2
	box.capture_wheel()
	box.render()
	assert box.inp.mouse_wheel == 2
