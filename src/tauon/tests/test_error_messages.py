# Copyright © 2026, Tauon contributors

"""Short, readable error text for message boxes."""
from __future__ import annotations

import builtins
import errno
import http.server
import json
import socket
import ssl
import threading
import urllib.error
import urllib.request
from contextlib import closing, contextmanager, suppress
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import requests

builtins.__dict__.setdefault("_", lambda text: text)

from tauon.t_modules.t_extra import describe_error, describe_http_status, describe_response, short_text  # noqa: E402
from tauon.t_modules.t_main import MessageBox, Tauon  # noqa: E402

if TYPE_CHECKING:
	from collections.abc import Callable, Iterator

DEBRIS = ("0x", "HTTPConnectionPool", "Errno", "Traceback", "urllib3", "<")

SECURE = "Couldn't make a secure connection to the server."
NOT_FOUND = "Couldn't find the server. Check the address and your connection."
TIMEOUT = "The server took too long to respond."
REFUSED = "The server refused the connection. Is it running?"
NO_NETWORK = "No network connection."
LOST = "The connection to the server was lost."
UNREADABLE = "The server sent a reply that couldn't be read."
UNREACHABLE = "Couldn't reach the server."
NO_FILE = "File not found."
DENIED = "Permission denied."


def free_port() -> int:
	with closing(socket.socket()) as sock:
		sock.bind(("127.0.0.1", 0))
		return sock.getsockname()[1]


@contextmanager
def silent_server() -> Iterator[int]:
	"""Accepts connections and never answers."""
	listener = socket.socket()
	listener.bind(("127.0.0.1", 0))
	listener.listen(5)
	held = []
	stop = threading.Event()

	def run() -> None:
		listener.settimeout(0.1)
		while not stop.is_set():
			with suppress(OSError):
				held.append(listener.accept()[0])

	thread = threading.Thread(target=run, daemon=True)
	thread.start()
	try:
		yield listener.getsockname()[1]
	finally:
		stop.set()
		thread.join()
		for conn in held:
			conn.close()
		listener.close()


@contextmanager
def plain_http_server() -> Iterator[int]:
	class Handler(http.server.BaseHTTPRequestHandler):
		def do_GET(self) -> None:
			self.send_response(200)
			self.end_headers()

		def log_message(self, *args: object) -> None:
			pass

	server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
	thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
	thread.start()
	try:
		yield server.server_address[1]
	finally:
		server.shutdown()
		server.server_close()
		thread.join()


def catch(call: Callable[[], object]) -> BaseException:
	try:
		call()
	except BaseException as e:  # noqa: BLE001
		return e
	msg = "expected an exception"
	raise AssertionError(msg)


def chained(outer: BaseException, cause: BaseException) -> BaseException:
	try:
		raise outer from cause  # noqa: TRY301
	except BaseException as e:  # noqa: BLE001
		return e


def real_requests_refused() -> BaseException:
	port = free_port()
	return catch(lambda: requests.get(f"http://127.0.0.1:{port}/x", timeout=2))


def real_urllib_refused() -> BaseException:
	port = free_port()
	return catch(lambda: urllib.request.urlopen(f"http://127.0.0.1:{port}/x", timeout=2))


def real_requests_timeout() -> BaseException:
	with silent_server() as port:
		return catch(lambda: requests.get(f"http://127.0.0.1:{port}/x", timeout=0.3))


def real_urllib_timeout() -> BaseException:
	with silent_server() as port:
		return catch(lambda: urllib.request.urlopen(f"http://127.0.0.1:{port}/x", timeout=0.3))


def real_requests_ssl() -> BaseException:
	with plain_http_server() as port:
		return catch(lambda: requests.get(f"https://127.0.0.1:{port}/x", timeout=2))


def real_json_error() -> BaseException:
	response = requests.Response()
	response._content = b"<html>"  # noqa: SLF001
	response.status_code = 200
	return catch(response.json)


def gaierror() -> socket.gaierror:
	return socket.gaierror(8, "nodename nor servname provided, or not known")


def requests_dns() -> BaseException:
	return chained(requests.exceptions.ConnectionError("Max retries exceeded with url: /x"), gaierror())


def http_error_404() -> BaseException:
	response = SimpleNamespace(status_code=404)
	error = requests.HTTPError("404 Client Error: Not Found for url: http://x/y")
	error.response = response
	return error


CASES = [
	("requests refused", real_requests_refused, REFUSED),
	("urllib refused", real_urllib_refused, REFUSED),
	("requests timeout", real_requests_timeout, TIMEOUT),
	("urllib timeout", real_urllib_timeout, TIMEOUT),
	("plain TimeoutError", TimeoutError, TIMEOUT),
	("socket.timeout", TimeoutError, TIMEOUT),
	("requests ReadTimeout", lambda: requests.exceptions.ReadTimeout("Read timed out."), TIMEOUT),
	("urllib dns", lambda: urllib.error.URLError(gaierror()), NOT_FOUND),
	("requests dns", requests_dns, NOT_FOUND),
	("dns text only", lambda: requests.exceptions.ConnectionError("[Errno -2] Name or service not known"), NOT_FOUND),
	("real requests ssl", real_requests_ssl, SECURE),
	("bare ssl error", lambda: ssl.SSLError("x"), SECURE),
	("connection reset", lambda: ConnectionResetError(54, "Connection reset by peer"), LOST),
	("chunked encoding", lambda: requests.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead(0 bytes read)"), LOST),
	("network unreachable", lambda: OSError(errno.ENETUNREACH, "Network is unreachable"), NO_NETWORK),
	("no route to host", lambda: OSError(errno.EHOSTUNREACH, "No route to host"), NO_NETWORK),
	("urllib 503", lambda: urllib.error.HTTPError("http://x", 503, "Service Unavailable", {}, None), describe_http_status(503)),
	("requests 404", http_error_404, describe_http_status(404)),
	("json decode error", lambda: json.JSONDecodeError("Expecting value", "", 0), UNREADABLE),
	("real response.json failure", real_json_error, UNREADABLE),
	("generic connection error", lambda: requests.exceptions.ConnectionError("boom"), UNREACHABLE),
	("file not found", lambda: FileNotFoundError(2, "No such file or directory", "/x"), NO_FILE),
	("permission denied", lambda: PermissionError(13, "Permission denied"), DENIED),
]


@pytest.mark.parametrize(("make", "expected"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_describe_error_names_the_kind_of_failure(make: Callable[[], BaseException], expected: str) -> None:
	error = make()
	assert isinstance(error, BaseException)
	assert describe_error(error) == expected


@pytest.mark.parametrize("make", [c[1] for c in CASES], ids=[c[0] for c in CASES])
def test_describe_error_is_one_short_clean_line(make: Callable[[], BaseException]) -> None:
	result = describe_error(make())
	assert result
	assert "\n" not in result
	assert len(result) <= 90
	for debris in DEBRIS:
		assert debris not in result


def test_real_refused_connection_is_not_reported_as_a_timeout_or_no_network() -> None:
	result = describe_error(real_requests_refused())
	assert result not in (TIMEOUT, NO_NETWORK, UNREACHABLE)


def test_real_timeout_is_not_reported_as_refused() -> None:
	assert describe_error(real_requests_timeout()) != REFUSED


def test_real_requests_ssl_failure_is_really_an_ssl_error() -> None:
	assert isinstance(real_requests_ssl(), requests.exceptions.SSLError)


def test_unrecognised_errors_fall_back_to_their_own_text() -> None:
	message = "not enough values to unpack (expected 2, got 0)"
	assert describe_error(ValueError(message)) == message


def test_very_long_multiline_unknown_errors_come_back_short_on_one_line() -> None:
	error = ValueError("first line\n" + "word " * 200 + "\nlast line")
	result = describe_error(error)
	assert "\n" not in result
	assert len(result) <= 90
	assert result.endswith("…")


def test_an_error_with_no_text_is_named_by_its_type() -> None:
	assert describe_error(KeyError()) == "KeyError"


# short_text

def test_short_text_leaves_a_short_line_alone() -> None:
	assert short_text("hello world") == "hello world"


def test_short_text_collapses_newlines_and_runs_of_spaces() -> None:
	assert short_text("a\n\n  b\t\tc   d") == "a b c d"


def test_short_text_cuts_long_text_to_the_limit_ending_in_an_ellipsis() -> None:
	result = short_text("x" * 500)
	assert len(result) == 90
	assert result.endswith("…")


def test_short_text_respects_a_custom_limit() -> None:
	result = short_text("abcdefghij" * 5, limit=20)
	assert len(result) <= 20
	assert result.endswith("…")


def test_short_text_keeps_text_exactly_at_the_limit() -> None:
	assert short_text("y" * 90) == "y" * 90


# describe_http_status

@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503, 418])
def test_http_status_sentence_is_short_and_clean(status: int) -> None:
	result = describe_http_status(status)
	assert result
	assert "\n" not in result
	assert len(result) <= 90


def test_http_status_sentences_differ_by_kind() -> None:
	sentences = {s: describe_http_status(s) for s in (401, 403, 404, 429, 500, 418)}
	assert len(set(sentences.values())) == len(sentences)


def test_http_status_server_errors_and_other_errors_mention_the_code() -> None:
	assert "503" in describe_http_status(503)
	assert "418" in describe_http_status(418)
	assert "404" in describe_http_status(404)


def test_http_status_unauthorised_points_at_the_login() -> None:
	assert "login" in describe_http_status(401).lower()


# describe_response

def response_with(status: int, body: bytes) -> requests.Response:
	response = requests.Response()
	response.status_code = status
	response._content = body  # noqa: SLF001
	return response


def test_describe_response_adds_the_servers_nested_message() -> None:
	body = json.dumps({"error": {"message": "upstream down"}}).encode()
	result = describe_response(response_with(502, body))
	assert result == f"{describe_http_status(502)} upstream down"


def test_describe_response_adds_a_flat_message() -> None:
	result = describe_response(response_with(400, b'{"message": "bad token"}'))
	assert result == f"{describe_http_status(400)} bad token"


def test_describe_response_ignores_a_big_html_body() -> None:
	body = b"<html><body>" + b"<p>Something went wrong</p>" * 300 + b"</body></html>"
	assert len(body) > 5000
	result = describe_response(response_with(500, body))
	assert result == describe_http_status(500)
	assert "<" not in result
	assert "\n" not in result
	assert len(result) <= 90


def test_describe_response_keeps_a_long_server_message_within_the_limit() -> None:
	body = json.dumps({"detail": "very long reason " * 50}).encode()
	result = describe_response(response_with(500, body))
	assert len(result) <= 90
	assert "\n" not in result


def test_describe_response_without_an_error_status_is_generic() -> None:
	result = describe_response(response_with(200, b"{}"))
	assert result
	assert len(result) <= 90


# Message box

def test_show_message_collapses_each_line_to_one_line() -> None:
	tauon = Tauon.__new__(Tauon)
	tauon.gui = SimpleNamespace(request_frame=lambda: None)
	tauon.message_box_min_timer = SimpleNamespace(set=lambda: None)
	tauon.show_message("Title", "line one\n  line two\twith   gaps", mode="warning")
	assert tauon.gui.message_subtext == "line one line two with gaps"
	assert tauon.gui.message_text == "Title"
	assert tauon.gui.message_mode == "warning"
	assert tauon.gui.message_box is True


def test_show_message_collapses_the_title_and_third_line_too() -> None:
	tauon = Tauon.__new__(Tauon)
	tauon.gui = SimpleNamespace(request_frame=lambda: None)
	tauon.message_box_min_timer = SimpleNamespace(set=lambda: None)
	tauon.show_message("A\nB", "", "c\r\nd")
	assert tauon.gui.message_text == "A B"
	assert tauon.gui.message_subtext2 == "c d"


def make_box(subtext: str, subtext2: str = "", window: int = 800) -> MessageBox:
	box = MessageBox.__new__(MessageBox)
	box.gui = SimpleNamespace(scale=1, message_text="T", message_subtext=subtext, message_subtext2=subtext2,
		message_mode="info")
	box.window_size = [window, 600]
	box.ddt = SimpleNamespace(get_text_w=lambda text, _font: len(text) * 7)
	return box


def test_message_box_with_huge_text_stays_inside_the_window() -> None:
	x, _y, w, _h = make_box("x" * 400).get_rect()
	assert w <= 800
	assert x >= 0
	assert x + w <= 800


def test_message_box_stays_inside_a_narrow_window() -> None:
	x, _y, w, _h = make_box("x" * 400, window=300).get_rect()
	assert w <= 300
	assert x >= 0
	assert x + w <= 300


def test_short_message_keeps_its_natural_width() -> None:
	_x, _y, w, _h = make_box("short").get_rect()
	assert w == 210
	_x, _y, wide, _h = make_box("x" * 40).get_rect()
	assert 210 < wide < 800
	assert wide == 40 * 7 + 74


def test_message_box_render_gives_every_text_a_max_width() -> None:
	calls = []
	icons = {
		name: SimpleNamespace(render=lambda *_a: None, h=10)
		for name in (
			"message_info_icon", "message_warning_icon", "message_tick_icon", "message_arrow_icon",
			"message_error_icon", "message_bubble_icon", "message_download_icon")
	}
	box = make_box("x" * 400, "y" * 400)
	for name, icon in icons.items():
		setattr(box, name, icon)
	box.ddt = SimpleNamespace(
		get_text_w=lambda text, _font: len(text) * 7,
		rect_a=lambda *_a, **_k: None,
		text=lambda *a, **_k: calls.append(a),
		text_background_colour=None,
	)
	box.gui.message_mode = "error"
	box.gui.keymaps = SimpleNamespace(test=lambda _name: False)
	box.inp = SimpleNamespace(
		mouse_click=False, key_return_press=False, right_click=False, key_esc_press=False,
		backspace_press=False, k_input=False, key_focused=False)
	box.tauon = SimpleNamespace(message_box_min_timer=SimpleNamespace(get=lambda: 0), glass_box=lambda _rect: False)
	box.colours = SimpleNamespace(box_text_border=(0, 0, 0), message_box_bg=(1, 1, 1), message_box_text=(2, 2, 2))
	box.render()
	assert len(calls) == 3
	for args in calls:
		assert len(args) >= 5
		assert args[4] < 800
