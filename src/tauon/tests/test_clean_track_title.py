import os

os.environ["SDL_DISABLE_METADATA"] = "1" # Disable metadata method
os.environ["SDL_DOC_GENERATOR"]    = "0" # Disable doc generation

import pytest

from tauon.t_modules.t_discord import clean_track_title


@pytest.mark.parametrize("title", [
	# Words that merely contain "ft"/"feat" are not credits.
	"Swift Wind",
	"Drift Away",
	"Lift Me Up",
	"Left Hand Free",
	"Soft Machine",
	"The Loft Sessions",
	"Defeat",
	# Bare "with" reads as English far more often than as a credit.
	"Dance with Me",
	"Gone with the Wind",
	# Brackets that are part of the name stay put.
	"(Don't Fear) The Reaper",
	"Bohemian Rhapsody (Reprise)",
	# Version markers are part of what the track is, so they stay.
	"Everlong (Acoustic Version)",
	"Marquee Moon - 2003 Remaster",
	"Karma Police (Live at the Astoria)",
	"Song - Radio Edit",
	"Hello - Goodbye",
])
def test_leaves_titles_alone(title: str) -> None:
	assert clean_track_title(title) == title


@pytest.mark.parametrize(("raw", "expected"), [
	("Song (feat. Someone)",         "Song"),
	("Song [Feat. Someone]",         "Song"),
	("Song {feat Someone}",          "Song"),
	("Song feat. Someone",           "Song"),
	("Song ft Someone",              "Song"),
	("Song ft. Someone & Another",   "Song"),
	("Song featuring Someone",       "Song"),
	("Song w/ Someone",              "Song"),
	("Song - feat. Someone",         "Song"),
	("Song  \t (feat. Someone)",     "Song"),
	("Song -",                       "Song"),
	("Song:",                        "Song"),
	# A credit is dropped without disturbing the version marker around it.
	("Song (feat. Someone) [Remix]", "Song [Remix]"),
	("Song (Live) (feat. Someone)",  "Song (Live)"),
	("Song (feat. Someone) - Remix", "Song - Remix"),
])
def test_strips_credits(raw: str, expected: str) -> None:
	assert clean_track_title(raw) == expected


def test_falls_back_when_nothing_would_be_left() -> None:
	assert clean_track_title("feat. Someone") == "feat. Someone"
	assert clean_track_title("(feat. Someone)") == "(feat. Someone)"


def test_collapses_whitespace() -> None:
	assert clean_track_title("  Song   Name  ") == "Song Name"


def test_empty_input() -> None:
	assert clean_track_title(None)  == ""
	assert clean_track_title("")    == ""
	assert clean_track_title("   ") == ""
