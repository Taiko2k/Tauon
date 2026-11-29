# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
import requests

from tauon.t_modules import t_lyrics, t_main


def test_genius_return_url_normalizes_input() -> None:
	url = t_lyrics.genius("Beyoncé feat. Jay-Z", "Déjà Vu (feat. X)", return_url=True)
	assert url == "https://genius.com/Beyonce-Deja-Vu-lyrics"


class LyricFetchTimer:
	def get(self) -> int:
		return 0

	def set(self) -> None:
		pass

	def force_set(self, _value: int) -> None:
		pass


def make_tauon(enabled_sources: list[str]) -> SimpleNamespace:
	return SimpleNamespace(
		lyrics_ren=SimpleNamespace(lyrics_position=-1),
		prefs=SimpleNamespace(
			lyrics_enables=enabled_sources,
			lyrics_subs={},
			save_lyrics_changes_to_files=False,
			save_synced_to_lrc=False,
			show_lyrics_side=False,
			auto_lyrics_checked=[1],
		),
		auto_lyrics_retry={},
		lyrics_fetch_timer=LyricFetchTimer(),
		show_message=Mock(),
		t_agent="Tauon/Test",
		search_string_cache={},
		search_dia_string_cache={},
		search_field_cache={},
		search_dia_field_cache={},
		gui=SimpleNamespace(
			lyrics_editor_update_now=[False, False],
			timed_lyrics_edit_view=False,
			message_box=True,
			showcase_mode=False,
			request_frame=Mock(),
		),
		write_lyrics=Mock(),
		timed_lyrics_ren=SimpleNamespace(index=4),
		pctl=SimpleNamespace(notify_database_changed=Mock()),
		now_searching="searching",
	)


def test_lyric_search_prioritizes_synced_sources_and_apis(monkeypatch: pytest.MonkeyPatch) -> None:
	source_calls = Mock()
	static_scraper = Mock(return_value=("scraped static lyrics", ""))
	synced_scraper = Mock(return_value=("later static lyrics", "[00:01.00]Synced lyrics"))
	static_api = Mock(return_value=("API static lyrics", ""))
	synced_api = Mock(return_value=("preferred static lyrics", ""))
	source_calls.attach_mock(static_scraper, "static_scraper")
	source_calls.attach_mock(synced_scraper, "synced_scraper")
	source_calls.attach_mock(static_api, "static_api")
	source_calls.attach_mock(synced_api, "synced_api")
	monkeypatch.setattr(t_main, "lyric_sources", {
		"Static scraper": static_scraper,
		"Synced scraper": synced_scraper,
		"Static API": static_api,
		"Synced API": synced_api,
	})
	monkeypatch.setattr(t_main, "provides_synced", {"Synced scraper", "Synced API"})
	monkeypatch.setattr(t_main, "uses_scraping", {"Static scraper", "Synced scraper"})

	track = SimpleNamespace(index=1, artist="Artist", title="Title", lyrics="", synced="")
	tauon = make_tauon(["Static API", "Static scraper", "Synced scraper", "Synced API"])
	t_main.Tauon.get_lyric_fire(tauon, track)

	assert track.lyrics == "preferred static lyrics"
	assert track.synced == "[00:01.00]Synced lyrics"
	assert source_calls.mock_calls == [
		call.synced_api("Artist", "Title", user_agent="Tauon/Test"),
		call.synced_scraper("Artist", "Title", user_agent="Tauon/Test"),
	]
	assert tauon.now_searching == "success"


def test_lyric_search_uses_api_before_unneeded_scraper(monkeypatch: pytest.MonkeyPatch) -> None:
	static_scraper = Mock(return_value=("scraped static lyrics", ""))
	static_api = Mock(return_value=("API static lyrics", ""))
	monkeypatch.setattr(t_main, "lyric_sources", {
		"Static scraper": static_scraper,
		"Static API": static_api,
	})
	monkeypatch.setattr(t_main, "provides_synced", set())
	monkeypatch.setattr(t_main, "uses_scraping", {"Static scraper"})

	track = SimpleNamespace(index=1, artist="Artist", title="Title", lyrics="", synced="")
	tauon = make_tauon(["Static scraper", "Static API"])
	t_main.Tauon.get_lyric_fire(tauon, track)

	assert track.lyrics == "API static lyrics"
	static_api.assert_called_once_with("Artist", "Title", user_agent="Tauon/Test")
	static_scraper.assert_not_called()


def test_silent_lyric_search_network_error_allows_retry(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_main, "lyric_sources", {"API": Mock(side_effect=requests.ConnectionError)})
	monkeypatch.setattr(t_main, "provides_synced", set())
	monkeypatch.setattr(t_main, "uses_scraping", set())

	track = SimpleNamespace(index=1, artist="Artist", title="Title", lyrics="", synced="")
	tauon = make_tauon(["API"])
	t_main.Tauon.get_lyric_fire(tauon, track, True)

	assert tauon.prefs.auto_lyrics_checked == []
	assert tauon.now_searching == "errored"


def test_silent_lyric_search_failures_back_off_then_give_up(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_main, "lyric_sources", {"API": Mock(side_effect=requests.ConnectionError)})
	monkeypatch.setattr(t_main, "provides_synced", set())
	monkeypatch.setattr(t_main, "uses_scraping", set())
	monkeypatch.setattr(t_main.time, "monotonic", lambda: 1000.0)

	track = SimpleNamespace(index=1, artist="Artist", title="Title", lyrics="", synced="")
	tauon = make_tauon(["API"])
	next_tries = []
	for _attempt in range(5):
		tauon.prefs.auto_lyrics_checked = [1]
		t_main.Tauon.get_lyric_fire(tauon, track, True)
		next_tries.append(tauon.auto_lyrics_retry[1][1])

	assert next_tries == [1030.0, 1060.0, 1120.0, 1240.0, float("inf")]
	assert tauon.auto_lyrics_retry[1][0] == 5
	# Left out of the saved list so a later session tries again
	assert tauon.prefs.auto_lyrics_checked == []


def test_lyric_search_success_clears_retry_state(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_main, "lyric_sources", {"API": Mock(return_value=("lyrics", ""))})
	monkeypatch.setattr(t_main, "provides_synced", set())
	monkeypatch.setattr(t_main, "uses_scraping", set())

	track = SimpleNamespace(index=1, artist="Artist", title="Title", lyrics="", synced="")
	tauon = make_tauon(["API"])
	tauon.auto_lyrics_retry[1] = (2, 5000.0)
	t_main.Tauon.get_lyric_fire(tauon, track, True)

	assert 1 not in tauon.auto_lyrics_retry
	assert tauon.prefs.auto_lyrics_checked == [1]


def make_auto_tauon(retry: dict[int, tuple[int, float]]) -> SimpleNamespace:
	return SimpleNamespace(
		prefs=SimpleNamespace(auto_lyrics=True, auto_lyrics_checked=[]),
		auto_lyrics_retry=retry,
		check_lyric_txt=Mock(),
		lyrics_check_timer=SimpleNamespace(get=lambda: 10, set=Mock()),
		pctl=SimpleNamespace(playing_time=2),
		get_lyric_wiki_silent=Mock(),
	)


def test_auto_lyrics_waits_for_retry_time(monkeypatch: pytest.MonkeyPatch) -> None:
	track = SimpleNamespace(index=1, lyrics="")
	tauon = make_auto_tauon({1: (1, 1030.0)})

	monkeypatch.setattr(t_main.time, "monotonic", lambda: 1029.0)
	t_main.Tauon.test_auto_lyrics(tauon, track)
	tauon.get_lyric_wiki_silent.assert_not_called()
	assert tauon.prefs.auto_lyrics_checked == []

	monkeypatch.setattr(t_main.time, "monotonic", lambda: 1031.0)
	t_main.Tauon.test_auto_lyrics(tauon, track)
	tauon.get_lyric_wiki_silent.assert_called_once_with(track)
	assert tauon.prefs.auto_lyrics_checked == [1]


def test_silent_lyric_search_not_found_stays_checked(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_main, "lyric_sources", {"API": Mock(return_value=("", ""))})
	monkeypatch.setattr(t_main, "provides_synced", set())
	monkeypatch.setattr(t_main, "uses_scraping", set())

	track = SimpleNamespace(index=1, artist="Artist", title="Title", lyrics="", synced="")
	tauon = make_tauon(["API"])
	t_main.Tauon.get_lyric_fire(tauon, track, True)

	assert tauon.prefs.auto_lyrics_checked == [1]


def test_silent_lyric_search_rate_limited_allows_retry(monkeypatch: pytest.MonkeyPatch) -> None:
	source = Mock(return_value=("lyrics", ""))
	monkeypatch.setattr(t_main, "lyric_sources", {"API": source})

	track = SimpleNamespace(index=1, artist="Artist", title="Title", lyrics="", synced="")
	tauon = make_tauon(["API"])
	monkeypatch.setattr(tauon.lyrics_fetch_timer, "get", lambda: -50)
	force_set = Mock()
	monkeypatch.setattr(tauon.lyrics_fetch_timer, "force_set", force_set)

	assert t_main.Tauon.get_lyric_fire(tauon, track, True) == "later"
	force_set.assert_not_called()
	assert tauon.prefs.auto_lyrics_checked == []
	source.assert_not_called()


def test_will_overwrite_synced_ignores_network_track(monkeypatch: pytest.MonkeyPatch) -> None:
	track = SimpleNamespace(file_ext="SUB", fullpath="Artist/Album/track.flac", is_network=True)
	editor = t_main.TimedLyricsEdit.__new__(t_main.TimedLyricsEdit)
	editor.file_has_synced_already = None
	editor.struct_track = 1
	editor.pctl = SimpleNamespace(master_library={1: track})
	mutagen_file = Mock()
	monkeypatch.setattr(t_main.mutagen, "File", mutagen_file)

	assert editor.will_overwrite_synced() is False
	mutagen_file.assert_not_called()


def test_lyricsfile_to_lrc_word_stamps() -> None:
	lyricsfile = """version: '1.0'
metadata:
  title: Song
lines:
- text: We're no
  start_ms: 19220
  words:
  - text: 'We''re '
    start_ms: 19220
  - text: "no"
    start_ms: 19485
  end_ms: 21504
- text: Plain line
  start_ms: 65000
"""
	assert t_lyrics.lyricsfile_to_lrc(lyricsfile) == (
		"[00:19.22]<00:19.22>We're <00:19.48>no<00:21.50>\n[01:05.00]Plain line"
	)


def test_lyricsfile_to_lrc_without_words_is_empty() -> None:
	assert t_lyrics.lyricsfile_to_lrc("lines:\n- text: Hi\n  start_ms: 1000\n") == ""
