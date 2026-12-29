# Copyright © 2026, Tauon contributors
"""Quoting of text fields in the CSV exports."""

from __future__ import annotations

import csv

import pytest

from tauon.t_modules.t_main import csv_string


@pytest.mark.parametrize("text", [
	"Plain",
	"",
	"One, Two",
	'"Heroes"',
	'12" Mix, Pt. 1',
	"Line one\nLine two",
])
def test_csv_string_reads_back_unchanged(text: str) -> None:
	line = csv_string(text) + "," + csv_string("next")
	assert list(csv.reader(line.splitlines(keepends=True))) == [[text, "next"]]
