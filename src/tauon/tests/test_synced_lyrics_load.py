import os

os.environ["SDL_DISABLE_METADATA"] = "1" # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]    = "0" # Disable doc generation

from pathlib import Path

from tauon.t_modules.t_main import TrackClass, collapse_doubled_lines, find_synced_lyric_data

LRC = "[ar:Lumen Drift]\n[00:08.20]Neon on the water\n[00:14.60]Every screen is glowing\n"


def make_track(folder: Path) -> TrackClass:
	track = TrackClass()
	track.filename = "song.mp3"
	track.parent_folder_path = str(folder)
	track.fullpath = str(folder / "song.mp3")
	return track


def test_lrc_file_loads_without_blank_lines(tmp_path: Path) -> None:
	(tmp_path / "song.lrc").write_text(LRC, encoding="utf-8")
	track = make_track(tmp_path)

	lines = find_synced_lyric_data(track)

	assert lines == ["[ar:Lumen Drift]", "[00:08.20]Neon on the water", "[00:14.60]Every screen is glowing"]
	assert track.synced == "\n".join(lines)
	# The cached copy reads back the same on later calls
	assert find_synced_lyric_data(track) == lines


def test_doubled_cache_is_repaired(tmp_path: Path) -> None:
	track = make_track(tmp_path)
	track.synced = "[00:08.20]Neon on the water\n\n[00:14.60]Every screen is glowing\n\n[00:21.10]High score heroes\n"

	lines = find_synced_lyric_data(track)

	assert lines == ["[00:08.20]Neon on the water", "[00:14.60]Every screen is glowing", "[00:21.10]High score heroes"]
	assert "\n\n" not in track.synced


def test_doubled_lrc_file_is_repaired(tmp_path: Path) -> None:
	(tmp_path / "song.lrc").write_text(LRC.replace("\n", "\n\n"), encoding="utf-8")
	track = make_track(tmp_path)

	assert find_synced_lyric_data(track) == LRC.splitlines()


def test_collapse_keeps_real_stanza_breaks() -> None:
	lines = ["[00:01.00]a", "[00:02.00]b", "", "[00:03.00]c", "[00:04.00]d"]
	assert collapse_doubled_lines(lines) == lines
