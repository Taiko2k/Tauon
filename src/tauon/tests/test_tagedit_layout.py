# Copyright © 2026, Tauon contributors
# ruff: noqa: SLF001

from unittest.mock import Mock

import pytest

from tauon.t_modules.t_tagedit import TagEntry
from tauon.tests import test_tagedit as fixtures

audio_files = fixtures.audio_files
make_audio = fixtures.make_audio
editor = fixtures.editor


@pytest.mark.parametrize(("size", "scale"), [((780, 600), 1), ((560, 330), 1), ((1120, 660), 2)])
@pytest.mark.parametrize("lyrics", [False, True])
@pytest.mark.parametrize("count", [1, 20])
def test_table_pagination_and_add_key_leave_room_for_editing(
	editor: tuple, size: tuple, scale: int, lyrics: bool, count: int
) -> None:
	box = editor[0]
	box.window_size[:] = size
	box.gui.scale = scale
	box.tab = 1
	rows = [TagEntry(f"key {index}", "Text", lyrics=lyrics) for index in range(count)]
	box.session.entries = Mock(return_value=rows)
	box._select_row(rows[0])
	box.render()
	pager = [call for call in box.draw.button.call_args_list if call.args[0] in ("<", ">")]
	assert bool(pager) == (count > 1)
	if pager:
		assert pager[0].args[2] == pager[1].args[2]
		assert pager[0].args[2] >= max(call.args[0][1] + call.args[0][3] for call in box.fields.add.call_args_list)
		pager_y = pager[0].args[2]
		box.draw.button.side_effect = lambda label, *_args, **_kwargs: label == ">"
		box.render()
		assert box.row_page == 1
		assert [call.args[2] for call in box.draw.button.call_args_list if call.args[0] in ("<", ">")][-2:] == [
			pager_y,
			pager_y,
		]
	label = next(call for call in box.ddt.text.call_args_list if call.args[1] == "Add key")
	input_x, input_y = box.new_key.draw.call_args.args[:2]
	add = next(call for call in box.draw.button.call_args_list if call.args[0] == "Add")
	assert label.args[0][0] < input_x < add.args[1]
	assert label.args[0][1] < input_y
	preset = next(call for call in box.draw.dropdown.call_args_list if call.args[0] == "Presets")
	assert add.args[1] + add.kwargs["w"] <= preset.args[1]
	assert preset.args[1] + preset.kwargs["w"] == size[0] - round(28 * scale)
	assert box.new_key.draw.call_args.kwargs["width"] < size[0] / 2
	if pager:
		assert label.args[0][1] > pager_y + pager[0].kwargs["h"]
	else:
		assert label.args[0][1] > max(call.args[0][1] + call.args[0][3] for call in box.fields.add.call_args_list)
	text_rect = box.ddt.bordered_rect.call_args_list[-1].args[0]
	assert text_rect[1] > add.args[2] + add.kwargs["h"] or text_rect[0] + text_rect[2] < label.args[0][0]
	for call in box.draw.button.call_args_list:
		if call.args[0] in ("<", ">", "Add", "+1"):
			assert call.args[2] + call.kwargs["h"] <= box.editor_bottom - round(54 * scale)


def test_add_key_selects_new_field_without_writing_files(editor: tuple) -> None:
	box, track = editor
	box.tab = 1
	box.new_key.set_text("  custom note  ")
	box.draw.button.side_effect = lambda label, *_args, **_kwargs: label == "Add"
	box.render()
	assert box.row_key == "custom note"
	box.row_box.set_text("New value")
	assert box._flush_fields()
	assert box.session.common_values("custom note") == ["New value"]
	assert box.session.documents[0].text_values("custom note") is None
	assert track.title == "Stale database title"
