# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

import ctypes
import gettext
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tauon.t_modules import t_locale


@pytest.fixture(autouse=True)
def language_environment(monkeypatch: pytest.MonkeyPatch) -> None:
	for name in t_locale.LANGUAGE_ENV_VARS:
		monkeypatch.delenv(name, raising=False)
	monkeypatch.setattr(t_locale, "sys", SimpleNamespace(platform="win32"))


def mock_windows_languages(
	monkeypatch: pytest.MonkeyPatch,
	languages: list[str],
	fail_at: int | None = None,
) -> Mock:
	payload = "\0".join(languages) + "\0\0"
	calls = 0

	def query(
		flags: int,
		count: ctypes.c_void_p,
		buffer: ctypes.Array[ctypes.c_wchar] | None,
		size: ctypes.c_void_p,
	) -> int:
		nonlocal calls
		calls += 1
		assert flags == t_locale.MUI_LANGUAGE_NAME
		if calls == fail_at:
			return 0
		ctypes.cast(count, ctypes.POINTER(ctypes.c_ulong)).contents.value = len(languages)
		ctypes.cast(size, ctypes.POINTER(ctypes.c_ulong)).contents.value = len(payload)
		if buffer is not None:
			buffer[:] = payload
		return 1

	get_languages = Mock(side_effect=query)
	load_library = Mock(return_value=SimpleNamespace(GetUserPreferredUILanguages=get_languages))
	monkeypatch.setattr(t_locale.ctypes, "WinDLL", load_library, raising=False)
	return load_library


def write_catalog(directory: Path, language: str) -> Path:
	path = directory / language / "LC_MESSAGES" / "tauon.mo"
	path.parent.mkdir(parents=True)
	# A minimal GNU catalog translating Settings to Impostazioni.
	path.write_bytes(
		struct.pack("<11I", 0x950412DE, 0, 1, 28, 36, 0, 0, 8, 44, 12, 53) + b"Settings\0Impostazioni\0",
	)
	return path


def test_windows_auto_loads_italian_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
	mock_windows_languages(monkeypatch, ["it-IT", "en-US"])
	write_catalog(tmp_path, "it")
	languages = t_locale.get_translation_languages("auto")
	translation = gettext.translation("tauon", localedir=tmp_path, languages=languages)
	assert translation.gettext("Settings") == "Impostazioni"


@pytest.mark.parametrize("language", ["it", "de", "fr_FR", "zh_CN", "en", ""])
def test_explicit_preference_skips_windows(monkeypatch: pytest.MonkeyPatch, language: str) -> None:
	load_library = mock_windows_languages(monkeypatch, ["it-IT"])
	assert t_locale.get_translation_languages(language) == [language]
	load_library.assert_not_called()


@pytest.mark.parametrize("variable", t_locale.LANGUAGE_ENV_VARS)
def test_environment_override_skips_windows(
	monkeypatch: pytest.MonkeyPatch,
	tmp_path: Path,
	variable: str,
) -> None:
	load_library = mock_windows_languages(monkeypatch, ["de-DE"])
	monkeypatch.setenv(variable, "it_IT")
	catalog = write_catalog(tmp_path, "it")
	languages = t_locale.get_translation_languages("auto")
	assert languages is None
	assert gettext.find("tauon", localedir=tmp_path, languages=languages) == str(catalog)
	load_library.assert_not_called()


def test_preference_takes_priority_over_environment(monkeypatch: pytest.MonkeyPatch) -> None:
	load_library = mock_windows_languages(monkeypatch, ["it-IT"])
	monkeypatch.setenv("LANGUAGE", "de_DE")
	assert t_locale.get_translation_languages("fr_FR") == ["fr_FR"]
	load_library.assert_not_called()


def test_gettext_environment_priority_is_preserved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
	load_library = mock_windows_languages(monkeypatch, ["de-DE"])
	monkeypatch.setenv("LANGUAGE", "it_IT:de_DE")
	monkeypatch.setenv("LC_ALL", "de_DE")
	catalog = write_catalog(tmp_path, "it")
	languages = t_locale.get_translation_languages("auto")
	assert gettext.find("tauon", localedir=tmp_path, languages=languages) == str(catalog)
	load_library.assert_not_called()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_other_platforms_keep_gettext_detection(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
	load_library = mock_windows_languages(monkeypatch, ["it-IT"])
	monkeypatch.setattr(t_locale, "sys", SimpleNamespace(platform=platform))
	assert t_locale.get_translation_languages("auto") is None
	load_library.assert_not_called()


def test_empty_environment_values_allow_windows_detection(monkeypatch: pytest.MonkeyPatch) -> None:
	mock_windows_languages(monkeypatch, ["fr-FR", "de-DE"])
	for name in t_locale.LANGUAGE_ENV_VARS:
		monkeypatch.setenv(name, "")
	assert t_locale.get_translation_languages("auto") == ["fr_FR", "de_DE"]


@pytest.mark.parametrize("languages", [["en-US", "it-IT"], ["en", "it-IT"], ["xx-XX", "en-GB", "it-IT"]])
def test_english_preference_stops_catalog_search(
	monkeypatch: pytest.MonkeyPatch,
	tmp_path: Path,
	languages: list[str],
) -> None:
	mock_windows_languages(monkeypatch, languages)
	write_catalog(tmp_path, "it")
	translation = gettext.translation(
		"tauon",
		localedir=tmp_path,
		languages=t_locale.get_translation_languages("auto"),
		fallback=True,
	)
	assert translation.gettext("Settings") == "Settings"


def test_unsupported_language_uses_next_preference(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
	mock_windows_languages(monkeypatch, ["xx-XX", "it-IT"])
	catalog = write_catalog(tmp_path, "it")
	assert gettext.find("tauon", localedir=tmp_path, languages=t_locale.get_translation_languages("auto")) == str(
		catalog
	)


@pytest.mark.parametrize("languages", [["xx-XX"], []])
def test_missing_catalog_falls_back_to_english(
	monkeypatch: pytest.MonkeyPatch,
	tmp_path: Path,
	languages: list[str],
) -> None:
	mock_windows_languages(monkeypatch, languages)
	translation = gettext.translation(
		"tauon",
		localedir=tmp_path,
		languages=t_locale.get_translation_languages("auto"),
		fallback=True,
	)
	assert translation.gettext("Settings") == "Settings"


@pytest.mark.parametrize("fail_at", [1, 2])
def test_windows_query_failure_keeps_english_fallback(monkeypatch: pytest.MonkeyPatch, fail_at: int) -> None:
	mock_windows_languages(monkeypatch, ["it-IT"], fail_at=fail_at)
	assert t_locale.get_translation_languages("auto") is None


def test_unavailable_windows_library_keeps_english_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(t_locale.ctypes, "WinDLL", Mock(side_effect=OSError("unavailable")), raising=False)
	assert t_locale.get_translation_languages("auto") is None
