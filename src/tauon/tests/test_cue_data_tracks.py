# Copyright © 2026, Tauon contributors
"""Mixed-mode CD images: data tracks must not play as noise at the end of audio tracks (#2481)."""

import ast
import inspect
import textwrap
from types import SimpleNamespace

from tauon.t_modules import t_main


def load_add_from_cue(tauon):
	"""add_from_cue is nested in worker1's loop, so build it alone from the real source."""
	source = textwrap.dedent(inspect.getsource(t_main.worker1))
	worker = ast.parse(source).body[0]
	wanted = {"cue_index_time", "get_quoted_from_line", "add_from_cue"}
	defs = [node for node in worker.body if isinstance(node, ast.FunctionDef) and node.name in wanted]
	maker = ast.parse("def make(tauon, bag, pctl, loaded_cue_cache, loaded_paths_cache):\n\tpass")
	maker.body[0].body = [*defs, ast.parse("return add_from_cue").body[0]]
	ast.fix_missing_locations(maker)
	scope = dict(vars(t_main))
	exec(compile(maker, "cue", "exec"), scope)  # noqa: S102
	return scope["make"](tauon, tauon.bag, tauon.pctl, {}, {})



def run(tmp_path, monkeypatch, sheet, seconds):
	"""Import a CUE sheet for a raw CD image of this many seconds; returns (number, start, length) per track."""
	image = tmp_path / "disc.bin"
	image.write_bytes(b"\0" * (176400 * seconds))
	cue = tmp_path / "disc.cue"
	cue.write_text(sheet)
	next_id = iter(range(1000))
	monkeypatch.setattr(t_main, "allocate_track_id", lambda _pctl: next(next_id))
	pctl = SimpleNamespace(master_library={})

	def tag_scan(track):
		track.length = image.stat().st_size / 176400

	tauon = SimpleNamespace(windows=False, added=[], tag_scan=tag_scan, pctl=pctl,
		bag=SimpleNamespace(cue_list=[], formats=SimpleNamespace(DA=["bin"])))
	load_add_from_cue(tauon)(str(cue))
	return sorted((t.track_number, t.start_time, t.length) for t in pctl.master_library.values())


def test_data_track_after_the_audio_is_cut_off(tmp_path, monkeypatch):
	sheet = """FILE "disc.bin" BINARY
  TRACK 01 AUDIO
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    INDEX 01 01:00:00
  TRACK 03 AUDIO
    INDEX 01 02:00:00
  TRACK 04 MODE2/2352
    INDEX 00 03:00:00
    INDEX 01 03:02:00
"""
	assert run(tmp_path, monkeypatch, sheet, 300) == [(1, 0, 60), (2, 60, 60), (3, 120, 60)]


def test_data_tracks_first_and_between_audio(tmp_path, monkeypatch):
	sheet = """FILE "disc.bin" BINARY
  TRACK 01 MODE1/2352
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    INDEX 01 00:30:00
  TRACK 03 MODE1/2352
    INDEX 01 01:30:00
  TRACK 04 AUDIO
    INDEX 01 02:00:00
  TRACK 05 AUDIO
    INDEX 01 03:00:00
"""
	assert run(tmp_path, monkeypatch, sheet, 240) == [(2, 30, 60), (4, 120, 60), (5, 180, 60)]


def test_all_audio_sheet_unchanged(tmp_path, monkeypatch):
	sheet = """FILE "disc.bin" BINARY
  TRACK 01 AUDIO
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    INDEX 00 00:58:00
    INDEX 01 01:00:00
  TRACK 03 AUDIO
    INDEX 01 02:00:00
"""
	assert run(tmp_path, monkeypatch, sheet, 200) == [(1, 0, 60), (2, 60, 60), (3, 120, 80)]
