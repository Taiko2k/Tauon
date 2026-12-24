# Copyright © 2026, Tauon contributors

"""Tests for the GuitarParty chord search."""

import builtins
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules.t_guitar_chords import GuitarChords


def test_search_without_title_does_not_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(builtins, "_", lambda text: text, raising=False)
	chords = object.__new__(GuitarChords)
	chords.show_message = Mock()
	chords.fetch = Mock()
	chords.search_guitarparty(SimpleNamespace(title="", artist="Artist"))
	chords.show_message.assert_called_once()
	chords.fetch.assert_not_called()
