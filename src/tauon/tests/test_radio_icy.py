# Copyright © 2026, Tauon contributors
"""ICY metadata handling in the radio stream downloader."""

import builtins
from types import SimpleNamespace

import pytest

builtins.__dict__.setdefault("_", lambda text: text)

from tauon.t_modules.t_stream import StreamEnc, icy_stream_title  # noqa: E402

AUDIO_A = bytes(range(256)) * 2
AUDIO_B = bytes(range(255, -1, -1)) * 2
AUDIO_C = bytes((i * 7) % 256 for i in range(300))


def meta_block(text: bytes) -> bytes:
	padded = text + b"\x00" * (-len(text) % 16)
	return bytes([len(padded) // 16]) + padded


class FakeResponse:
	def __init__(self, body: bytes, headers: dict) -> None:
		self.body = body
		self.pos = 0
		self.headers = headers
		self.closed = False

	def info(self) -> dict:
		return self.headers

	def read(self, n: int) -> bytes:
		piece = self.body[self.pos : self.pos + n]
		self.pos += len(piece)
		return piece

	def close(self) -> None:
		self.closed = True


def make_enc() -> tuple[StreamEnc, SimpleNamespace, list]:
	messages = []
	tauon = SimpleNamespace(
		prefs=SimpleNamespace(auto_rec=False),
		pctl=SimpleNamespace(tag_meta=""),
		show_message=lambda *args, **kwargs: messages.append((args, kwargs)),
	)
	enc = StreamEnc.__new__(StreamEnc)
	enc.tauon = tauon
	enc.download_running = True
	enc.encode_running = False
	enc.pump_running = False
	enc.feed_running = False
	enc.decoded_ready = False
	enc.download_process = False
	enc.abort = False
	enc.s_name = ""
	enc.s_bitrate = ""
	enc.s_genre = ""
	enc.s_description = ""
	enc.s_mime = ""
	enc.s_format = ""
	enc.chunks = {}
	enc.c = 0
	enc.url = ""
	enc.request_id = 1
	enc.download_response = None
	enc.decoder_process = None
	enc.record_decoder_process = None
	enc.record_encoder_process = None
	return enc, tauon, messages


def run(body: bytes) -> tuple[StreamEnc, SimpleNamespace, list]:
	enc, tauon, messages = make_enc()
	fake = FakeResponse(body, {"icy-metaint": "512", "Content-Type": "audio/mpeg"})
	enc.run_download(fake)
	return enc, tauon, messages


def joined(enc: StreamEnc) -> bytes:
	return b"".join(enc.chunks[i] for i in range(enc.c))


def test_a_utf8_title_is_returned() -> None:
	assert icy_stream_title("StreamTitle='Björk - Jóga';".encode()) == "Björk - Jóga"


def test_a_latin1_title_is_decoded_instead_of_raising() -> None:
	assert icy_stream_title(b"StreamTitle='Caf\xe9 del Mar';") == "Café del Mar"


def test_a_title_with_a_semicolon_and_an_apostrophe_is_not_cut_short() -> None:
	block = b"StreamTitle='A; B - It's On';StreamUrl='';"
	assert icy_stream_title(block) == "A; B - It's On"


def test_nul_padding_is_ignored() -> None:
	assert icy_stream_title(b"StreamTitle='Song';" + b"\x00" * 13) == "Song"


def test_an_empty_block_has_no_title() -> None:
	assert icy_stream_title(b"") is None
	assert icy_stream_title(b"\x00" * 16) is None


def test_a_block_with_only_a_stream_url_has_no_title() -> None:
	assert icy_stream_title(b"StreamUrl='http://x.example';") is None


def test_garbage_bytes_are_reported_as_a_lost_stream() -> None:
	with pytest.raises(ValueError, match="ICY"):
		icy_stream_title(bytes([0x93, 0x11, 0xFE, 0x42, 0x07]) * 6)


def test_a_latin1_station_title_is_shown_not_taken_as_a_broken_stream() -> None:
	body = AUDIO_A + meta_block(b"StreamTitle='Caf\xe9 del Mar';") + AUDIO_B + b"\x00" + AUDIO_C
	enc, tauon, messages = run(body)
	assert tauon.pctl.tag_meta == "Café del Mar"
	assert messages == []
	assert joined(enc) == AUDIO_A + AUDIO_B + AUDIO_C


def test_a_utf8_title_with_a_semicolon_comes_through_whole_in_a_running_stream() -> None:
	text = "StreamTitle='Björk; Live - It's On';StreamUrl='';".encode()
	enc, tauon, messages = run(AUDIO_A + meta_block(text) + AUDIO_B + b"\x00" + AUDIO_C)
	assert tauon.pctl.tag_meta == "Björk; Live - It's On"
	assert messages == []
	assert joined(enc) == AUDIO_A + AUDIO_B + AUDIO_C


def test_a_stream_that_has_lost_its_place_is_reported_and_aborted() -> None:
	garbage = bytes([0x93, 0x11, 0xFE, 0x42, 0x07, 0xA9, 0x55, 0xC3]) * 4
	enc, tauon, messages = run(AUDIO_A + b"\x02" + garbage + AUDIO_B + b"\x00" + AUDIO_C)
	assert len(messages) == 1
	assert enc.abort is True
	assert tauon.pctl.tag_meta == ""
