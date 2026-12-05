import os

os.environ["SDL_DISABLE_METADATA"] = "1" # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]    = "0" # Disable doc generation

from types import SimpleNamespace

from tauon.t_modules.t_enums import MiniModeMode, PlayingState
from tauon.t_modules.t_extra import Timer
from tauon.t_modules.t_main import MiniLyrics, Tauon, TrackClass

SYNCED = [(10.0, "First line"), (15.0, ""), (20.0, "Second line"), (30.0, "Last line")]


def make_lyrics(now: float = 0.0, state: PlayingState = PlayingState.PLAYING, synced: list | None = SYNCED) -> MiniLyrics:
	timed = SimpleNamespace(data=list(synced or []), index=-1, ruby=[], small_original=[], loading=False)
	timed.generate = lambda track: bool(timed.data)
	tauon = SimpleNamespace(
		test_auto_lyrics=lambda track: None,
		lyrics_ren_mini=SimpleNamespace(to_reload=False, index=5),
		lyrics_ren=SimpleNamespace(index=5),
		timed_lyrics_ren=timed,
		lyric_variants=SimpleNamespace(
			plain_text=lambda track: track.lyrics if track else "",
			reading_mode=lambda: "original",
			readings_ready=lambda text: True,
		),
		get_real_time=lambda: now,
	)
	lyrics = MiniLyrics.__new__(MiniLyrics)
	lyrics.tauon = tauon
	lyrics.pctl = SimpleNamespace(playing_state=state, wake_past_time=0)
	lyrics.prefs = SimpleNamespace(
		prefer_synced_lyrics=True, mini_mode_lyrics=True, mini_mode_mode=MiniModeMode.MINI, lyrics_reading="original")
	lyrics.source_key = None
	lyrics.synced = False
	lyrics.entries = []
	lyrics.layout_key = None
	lyrics.follow_key = None
	lyrics.view = 0.0
	lyrics.manual_timer = Timer(100)
	return lyrics


def make_track(lyrics: str = "") -> TrackClass:
	track = TrackClass()
	track.index = 7
	track.title = "Song"
	track.lyrics = lyrics
	return track


def test_active_line_and_wake_time() -> None:
	lyrics = make_lyrics(now=21.0)
	lyrics.prepare(make_track())

	assert lyrics.synced
	assert lyrics.active_index() == 2
	# Wakes the UI when the next line is due
	assert lyrics.pctl.wake_past_time == 30.0


def test_no_active_line_when_stopped() -> None:
	lyrics = make_lyrics(now=21.0, state=PlayingState.STOPPED)
	lyrics.prepare(make_track())
	assert lyrics.active_index() == -1


def test_static_lyrics_when_not_preferring_synced() -> None:
	lyrics = make_lyrics()
	lyrics.prefs.prefer_synced_lyrics = False
	lyrics.prepare(make_track("\nOne\n\nTwo\n"))

	assert not lyrics.synced
	assert [text for _time, text in lyrics.entries] == ["One", "", "Two"]


def test_reload_flag_refreshes_source() -> None:
	lyrics = make_lyrics()
	track = make_track()
	lyrics.prepare(track)
	lyrics.tauon.timed_lyrics_ren.data = [(1.0, "Edited")]
	lyrics.tauon.lyrics_ren_mini.to_reload = True

	lyrics.prepare(track)

	assert lyrics.entries == [(1.0, "Edited")]
	assert not lyrics.tauon.lyrics_ren_mini.to_reload
	# The full-window renderers reload too when mini mode is left
	assert lyrics.tauon.lyrics_ren.index == -1
	assert lyrics.tauon.lyrics_ren_mini.index == -1


def test_line_progress() -> None:
	lyrics = make_lyrics(now=25.0)
	lyrics.prepare(make_track())
	assert lyrics.line_progress(2) == 0.5
	assert lyrics.line_progress(3) == 1.0


def test_base_height_excludes_drawer() -> None:
	prefs = SimpleNamespace(mini_mode_lyrics=True, mini_mode_mode=MiniModeMode.SQUARE)
	fake = SimpleNamespace(
		mini_lyrics=SimpleNamespace(drawer_open=lambda: prefs.mini_mode_lyrics, drawer_trim=lambda base_w: 0),
		mini_mode_base_logical=(350, 429),
		window_size=[700, 1258],  # 2x pixels, drawer included
	)
	assert Tauon.mini_mode_base_height(fake) == 858

	# Window not grown yet: the layout keeps the whole window
	fake.window_size = [700, 858]
	assert Tauon.mini_mode_base_height(fake) == 858

	prefs.mini_mode_lyrics = False
	fake.window_size = [700, 1258]
	assert Tauon.mini_mode_base_height(fake) == 1258


def test_slate_layout_trimmed_while_open() -> None:
	lyrics = make_lyrics()
	lyrics.prefs.mini_mode_mode = MiniModeMode.SLATE
	assert lyrics.drawer_trim(350) == 80
	lyrics.prefs.mini_mode_mode = MiniModeMode.SQUARE
	assert lyrics.drawer_trim(350) == 0


def test_slate_window_and_base_height() -> None:
	prefs = SimpleNamespace(mini_lyrics=True)
	lyrics = make_lyrics()
	lyrics.prefs.mini_mode_mode = MiniModeMode.SLATE
	lyrics.drawer_open = lambda: prefs.mini_lyrics
	fake = SimpleNamespace(mini_lyrics=lyrics, mini_mode_base_logical=(350, 545), window_size=[350, 664])

	# 545 tall layout, 80 trimmed, 199 drawer
	assert Tauon.mini_mode_window_size(fake, (350, 545)) == (350, 664)
	assert Tauon.mini_mode_base_height(fake) == 465

	prefs.mini_lyrics = False
	assert Tauon.mini_mode_window_size(fake, (350, 545)) == (350, 545)
