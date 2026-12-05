import os

os.environ["SDL_DISABLE_METADATA"] = "1" # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]    = "0" # Disable doc generation

from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_main
from tauon.t_modules.t_main import TrackClass, find_lyric_sidecars, find_synced_lyric_data, read_lyric_text

TXT = "Neon on the water\nEvery screen is glowing\n\nHigh score heroes\n"
LRC = "[00:08.20]Neon on the water\n[00:14.60]Every screen is glowing\n"

TAUON_METHODS = (
	"check_lyric_txt", "cached_lyric_sidecars", "test_auto_lyrics",
	"clear_lyrics", "clear_synced_lyrics", "clear_lyrics_deletes_file", "clear_synced_lyrics_deletes_file",
	"track_has_synced_lyrics", "clear_lyrics_deco", "clear_synced_lyrics_deco",
)


def make_track(folder: Path, index: int = 1) -> TrackClass:
	track = TrackClass()
	track.index = index
	track.filename = "song.mp3"
	track.parent_folder_path = str(folder)
	track.fullpath = str(folder / "song.mp3")
	return track


def make_tauon(save_lyrics: bool = False, save_lrc: bool = False) -> SimpleNamespace:
	fake = SimpleNamespace(
		prefs=SimpleNamespace(
			save_lyrics_changes_to_files=save_lyrics,
			save_synced_to_lrc=save_lrc,
			auto_lyrics=False,
			auto_lyrics_checked=[],
		),
		colours=SimpleNamespace(menu_text="text", menu_text_disabled="disabled", menu_background="bg"),
		lyric_txt_checked=set(),
		lyric_sidecar_cache=None,
		lyrics_ren_mini=SimpleNamespace(to_reload=False),
		write_lyrics=Mock(),
		show_message=Mock(),
	)
	for name in TAUON_METHODS:
		setattr(fake, name, MethodType(getattr(t_main.Tauon, name), fake))
	return fake


@pytest.fixture
def count_lookups(monkeypatch: pytest.MonkeyPatch) -> list[TrackClass]:
	calls: list[TrackClass] = []
	real = t_main.find_lyric_sidecars

	def counting(track: TrackClass) -> tuple[Path | None, Path | None]:
		calls.append(track)
		return real(track)

	monkeypatch.setattr(t_main, "find_lyric_sidecars", counting)
	return calls


def test_tag_scan_loads_txt_as_static_lyrics(tmp_path: Path) -> None:
	(tmp_path / "song.txt").write_text(TXT, encoding="utf-8")
	track = make_track(tmp_path)

	assert find_synced_lyric_data(track, reload=True) is None

	assert track.lyrics == TXT.rstrip("\n")
	assert track.synced == ""


def test_tag_scan_loads_lrc_and_txt_from_one_listing(tmp_path: Path, count_lookups: list[TrackClass]) -> None:
	(tmp_path / "song.lrc").write_text(LRC, encoding="utf-8")
	(tmp_path / "song.txt").write_text(TXT, encoding="utf-8")
	track = make_track(tmp_path)

	find_synced_lyric_data(track, reload=True)

	assert track.synced == LRC.rstrip("\n")
	assert track.lyrics == TXT.rstrip("\n")
	assert len(count_lookups) == 1


def test_lyrics_from_tags_take_precedence(tmp_path: Path) -> None:
	(tmp_path / "song.txt").write_text(TXT, encoding="utf-8")
	track = make_track(tmp_path)
	track.lyrics = "From the tags"

	find_synced_lyric_data(track, reload=True)

	assert track.lyrics == "From the tags"


def test_suffix_matches_case_insensitively_but_stem_must_match(tmp_path: Path) -> None:
	(tmp_path / "song.TXT").write_text(TXT, encoding="utf-8")
	(tmp_path / "song (live).txt").write_text("other", encoding="utf-8")
	(tmp_path / "notes.txt").write_text("other", encoding="utf-8")
	(tmp_path / "Song.lrc").write_text(LRC, encoding="utf-8")
	(tmp_path / "song.txt.bak").write_text("other", encoding="utf-8")

	lrc_path, txt_path = find_lyric_sidecars(make_track(tmp_path))

	assert lrc_path is None
	assert txt_path == tmp_path / "song.TXT"


def test_directory_named_like_a_sidecar_is_ignored(tmp_path: Path) -> None:
	(tmp_path / "song.txt").mkdir()

	assert find_lyric_sidecars(make_track(tmp_path)) == (None, None)


def test_missing_folder_and_network_tracks_find_nothing(tmp_path: Path) -> None:
	assert find_lyric_sidecars(make_track(tmp_path / "gone")) == (None, None)

	(tmp_path / "song.txt").write_text(TXT, encoding="utf-8")
	track = make_track(tmp_path)
	track.is_network = True
	assert find_lyric_sidecars(track) == (None, None)


def test_txt_in_lrc_format_becomes_synced(tmp_path: Path) -> None:
	(tmp_path / "song.txt").write_text(LRC, encoding="utf-8")
	track = make_track(tmp_path)

	find_synced_lyric_data(track, reload=True)
	lines = find_synced_lyric_data(track)

	assert lines == LRC.splitlines()
	assert track.synced == LRC.rstrip("\n")


def test_read_handles_bom_and_legacy_encodings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	utf8_bom = tmp_path / "a.txt"
	utf8_bom.write_bytes(b"\xef\xbb\xbfcaf\xc3\xa9")
	assert read_lyric_text(utf8_bom) == "café"

	utf16 = tmp_path / "b.txt"
	utf16.write_bytes("café\r\nnaïve".encode("utf-16"))
	assert read_lyric_text(utf16) == "café\r\nnaïve"

	monkeypatch.setattr(t_main.py_locale, "getpreferredencoding", lambda _do_setlocale=True: "cp1252")
	cp1252 = tmp_path / "c.txt"
	cp1252.write_bytes(b"caf\xe9")
	assert read_lyric_text(cp1252) == "café"


def test_read_rejects_binary_and_oversized_files(tmp_path: Path) -> None:
	binary = tmp_path / "a.txt"
	binary.write_bytes(b"\x00\x01\x02 not text")
	assert read_lyric_text(binary) is None

	large = tmp_path / "b.txt"
	large.write_bytes(b"x" * (t_main.LYRIC_FILE_MAX_BYTES + 1))
	assert read_lyric_text(large) is None


def test_lazy_check_loads_txt_once_per_track(tmp_path: Path, count_lookups: list[TrackClass]) -> None:
	tauon = make_tauon()
	track = make_track(tmp_path)

	# No .txt yet: the folder is listed once, then remembered
	for _frame in range(5):
		tauon.test_auto_lyrics(track)
	assert len(count_lookups) == 1
	assert track.lyrics == ""

	(tmp_path / "song.txt").write_text(TXT, encoding="utf-8")
	other = make_track(tmp_path, index=2)
	for _frame in range(5):
		tauon.test_auto_lyrics(other)
	assert other.lyrics == TXT.rstrip("\n")
	assert tauon.lyrics_ren_mini.to_reload
	assert len(count_lookups) == 2


def test_lazy_check_skips_tracks_with_lyrics(tmp_path: Path, count_lookups: list[TrackClass]) -> None:
	tauon = make_tauon()
	track = make_track(tmp_path)
	track.lyrics = "From the tags"

	tauon.test_auto_lyrics(track)

	assert count_lookups == []


def test_menu_labels_are_cached_across_frames(tmp_path: Path, count_lookups: list[TrackClass]) -> None:
	(tmp_path / "song.txt").write_text(TXT, encoding="utf-8")
	tauon = make_tauon(save_lyrics=True)
	track = make_track(tmp_path)
	track.lyrics = TXT

	for _frame in range(30):
		assert tauon.clear_lyrics_deco(track).text == "Delete Lyrics File"
		tauon.clear_synced_lyrics_deco(track)
		tauon.track_has_synced_lyrics(track)

	assert len(count_lookups) == 1


def test_clear_label_stays_clear_without_a_file_to_delete(tmp_path: Path) -> None:
	track = make_track(tmp_path)
	track.lyrics = TXT

	assert make_tauon(save_lyrics=True).clear_lyrics_deco(track).text is None

	(tmp_path / "song.txt").write_text(TXT, encoding="utf-8")
	assert make_tauon(save_lyrics=False).clear_lyrics_deco(track).text is None


def test_clear_deletes_txt_when_saving_to_files(tmp_path: Path) -> None:
	txt = tmp_path / "song.txt"
	txt.write_text(TXT, encoding="utf-8")
	tauon = make_tauon(save_lyrics=True)
	track = make_track(tmp_path)
	track.lyrics = TXT

	tauon.clear_lyrics(track)

	assert not txt.exists()
	assert track.lyrics == ""
	tauon.write_lyrics.assert_called_once_with(track)
	assert tauon.show_message.call_args.args[0] == "Deleted lyrics file"


def test_clear_keeps_txt_and_does_not_reload_it(tmp_path: Path) -> None:
	txt = tmp_path / "song.txt"
	txt.write_text(TXT, encoding="utf-8")
	tauon = make_tauon(save_lyrics=False)
	track = make_track(tmp_path)
	find_synced_lyric_data(track, reload=True)
	assert track.lyrics

	tauon.clear_lyrics(track)
	tauon.test_auto_lyrics(track)

	assert txt.exists()
	assert track.lyrics == ""
	tauon.write_lyrics.assert_not_called()
	assert tauon.show_message.call_args.args[0] == "Cleared lyrics in Tauon only"


def test_clear_synced_label_and_lrc_deletion(tmp_path: Path) -> None:
	lrc = tmp_path / "song.lrc"
	lrc.write_text(LRC, encoding="utf-8")
	track = make_track(tmp_path)

	assert make_tauon(save_lrc=False).clear_synced_lyrics_deco(track).text is None
	tauon = make_tauon(save_lrc=True)
	assert tauon.clear_synced_lyrics_deco(track).text == "Delete Synced Lyrics File"
	assert tauon.track_has_synced_lyrics(track)

	tauon.clear_synced_lyrics(track)

	assert not lrc.exists()
	assert track.synced == ""
	assert tauon.show_message.call_args.args[0] == "Deleted synced lyrics file"
	tauon.write_lyrics.assert_not_called()


def test_clear_synced_leaves_static_tags_alone_when_only_an_lrc_exists(tmp_path: Path) -> None:
	(tmp_path / "song.lrc").write_text(LRC, encoding="utf-8")
	tauon = make_tauon(save_lyrics=True, save_lrc=True)
	track = make_track(tmp_path)
	track.lyrics = "Static from the tags"

	tauon.clear_synced_lyrics(track)

	assert track.lyrics == "Static from the tags"
	tauon.write_lyrics.assert_not_called()
