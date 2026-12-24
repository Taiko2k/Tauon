# Copyright © 2026, Tauon contributors

"""Tests for drawing the guitar chord widget."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_guitar_chords import GuitarChords


@pytest.mark.parametrize(
	("window_size", "y", "visible"),
	[
		([300, 1000], 500, True),  # tall window, row below the width but on screen
		([1000, 300], 500, False),  # wide window, row below the bottom edge
	],
)
def test_rows_are_culled_by_window_height(window_size: list[int], y: int, visible: bool) -> None:
	chords = object.__new__(GuitarChords)
	chords.get_cache_title = lambda _track: "song"
	chords.current = "song"
	chords.data = [["lyric", []]]
	chords.ready = {}
	chords.auto_scroll = False
	chords.scroll_position = 0
	chords.mouse_wheel = 0
	chords.window_size = window_size
	chords.gui = SimpleNamespace(scale=1)
	chords.colours = SimpleNamespace(lyrics=None, lm=False)
	chords.ddt = Mock()

	chords.render(None, 0, y)

	assert chords.ddt.text.called is visible
