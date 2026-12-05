"""Next-track prefetch in StreamFeeder: when it starts, how much it fetches,
and that a skip injects it into the new stream."""
import itertools
from collections.abc import Iterator
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tauon.t_modules.t_phazor import StreamFeeder, audio_data_offset

# A 150 KB ID3 tag (cover art) ahead of 300 KB of audio
ID3_TAG = b"ID3\x03\x00\x00" + bytes([0x00, 0x09, 0x13, 0x70]) + bytes(150_000)
FILES = {
	"/a": bytes(range(256)) * 800,   # 204.8 KB, 100 s
	"/b": bytes(range(255, -1, -1)) * 1200,  # 307.2 KB, 100 s
	"/c": ID3_TAG + bytes(range(256)) * 1171 + bytes(range(224)),  # 300 KB of audio, 100 s
}


class RangeHandler(BaseHTTPRequestHandler):
	requests: list[tuple[str, str]] = []

	def log_message(self, *args) -> None:
		pass

	def do_GET(self) -> None:
		path = self.path.split("?")[0]
		data = FILES[path]
		rng = self.headers.get("Range", "")
		RangeHandler.requests.append((path, rng))
		first, _sep, last = rng.split("=")[1].partition("-") if rng else ("0", "-", "")
		start = int(first)
		end = min(int(last), len(data) - 1) if last else len(data) - 1
		self.send_response(206)
		self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
		self.send_header("Content-Length", str(end - start + 1))
		self.end_headers()
		try:
			self.wfile.write(data[start:end + 1])
		except OSError:
			pass


class FakeAud:
	"""phazor's byte stream, holding at most `cap` bytes past the playhead"""

	def __init__(self) -> None:
		self.lock = threading.Lock()
		self.gen = -1
		self.url = b""
		self.buf = bytearray()
		self.size = -1
		self.cap = 10**9
		self.fed: list[tuple[int, int]] = []
		self.feeder: StreamFeeder | None = None

	def open(self, url: str, cap: int) -> None:
		if self.feeder is not None:
			# Wakes the idle feeder now instead of at its one second backstop
			self.feeder.expect_net(True)
		with self.lock:
			self.gen += 1
			self.url = url.encode()
			self.buf = bytearray()
			self.size = -1
			self.cap = cap
			self.fed = []

	def net_generation(self) -> int:
		return self.gen

	def net_get_url(self) -> bytes:
		return self.url

	def net_want(self, gen: int) -> int:
		with self.lock:
			if gen != self.gen:
				return -2
			if 0 <= self.size <= len(self.buf):
				return -1
			return len(self.buf)

	def net_feed(self, gen: int, offset: int, data: bytes, n: int) -> int:
		with self.lock:
			if gen != self.gen:
				return -1
			if offset != len(self.buf):
				return -2
			n = min(n, self.cap - len(self.buf))
			if n <= 0:
				return 0
			self.buf += data[:n]
			self.fed.append((offset, n))
			return n

	def net_set_size(self, gen: int, size: int) -> None:
		self.size = size

	def net_eof(self, gen: int) -> None:
		pass

	def net_fail(self, gen: int) -> None:
		raise AssertionError("stream failed")

	def net_set_seekable(self, gen: int, s: int) -> None:
		pass

	def set_load_net(self, n: int) -> None:
		pass


class Fn:
	"""Stand-in for a ctypes function: accepts restype/argtypes"""

	def __init__(self, f) -> None:
		self.f = f

	def __call__(self, *a):
		return self.f(*a)


def wrap(aud: FakeAud) -> SimpleNamespace:
	names = ("net_generation", "net_get_url", "net_want", "net_feed", "net_set_size",
		"net_eof", "net_fail", "net_set_seekable", "set_load_net")
	if hasattr(aud, "net_set_rate"):
		names += ("net_set_rate",)
	return SimpleNamespace(**{n: Fn(getattr(aud, n)) for n in names})


def wait_for(cond, timeout: float = 5.0) -> None:
	end = time.monotonic() + timeout
	while time.monotonic() < end:
		if cond():
			return
		time.sleep(0.01)
	raise AssertionError("timed out")


@pytest.fixture
def server():
	RangeHandler.requests = []
	srv = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
	threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
	yield f"http://127.0.0.1:{srv.server_address[1]}"
	srv.shutdown()


def test_audio_data_offset() -> None:
	assert audio_data_offset(b"") is None
	assert audio_data_offset(b"\xff\xfb\x90\x00") == 0
	id3 = b"ID3\x03\x00\x00\x00\x00\x01\x00"  # 128 byte tag body
	assert audio_data_offset(id3) is None
	assert audio_data_offset(id3 + bytes(128) + b"\xff\xfb\x90\x00") == 138
	flac = b"fLaC" + b"\x00\x00\x00\x22" + bytes(34) + b"\x86\x01\x00\x00" + bytes(65536)
	assert audio_data_offset(flac[:20]) is None
	assert audio_data_offset(flac) == 4 + 38 + 4 + 65536


def test_prefetch_starts_early_and_injects_on_skip(server) -> None:
	salt = itertools.count()
	track_a = SimpleNamespace(is_network=True, length=100.0, bitrate=0, title="A", path="/a")
	track_b = SimpleNamespace(is_network=True, length=100.0, bitrate=0, title="B", path="/b")
	track_c = SimpleNamespace(is_network=True, length=100.0, bitrate=0, title="C", path="/a")
	pctl = SimpleNamespace(
		playing_length=100.0, decode_time=0.0, buffering_percent=0,
		# A fresh salt on every resolve, like Subsonic
		get_url=lambda t: (f"{server}{t.path}?s={next(salt)}", None),
		transcode_bitrate=lambda t: 0)
	tauon = SimpleNamespace(pctl=pctl, cachement=None, prefs=SimpleNamespace(cache_limit=0))
	aud = FakeAud()
	feeder = StreamFeeder(tauon, wrap(aud))
	aud.feeder = feeder

	# Play A with room for 30 s past the playhead: it never fully buffers
	feeder.set_prefetch(track_b)
	aud.open(pctl.get_url(track_a)[0], cap=60_000)
	wait_for(lambda: feeder._prefetch_done)
	assert len(aud.buf) < len(FILES["/a"])
	assert len(aud.buf) >= 20_000  # started only after 10 s were ahead

	# About 10 s of B: 3072 B/s * 10 + slack, read in 64 KB chunks
	data = feeder._prefetch_data
	assert 30_720 + 65_536 <= len(data) <= 30_720 + 2 * 65_536
	assert data == FILES["/b"][:len(data)]

	# Skip to B: the player claims the prefetch, then moves the target on
	url = feeder.claim_prefetch(track_b)
	assert url is not None
	feeder.set_prefetch(track_c)
	aud.open(url, cap=10**9)
	wait_for(lambda: len(aud.buf) == len(FILES["/b"]))
	assert aud.fed[0] == (0, len(data))  # first bytes came from the prefetch
	assert bytes(aud.buf) == FILES["/b"]
	b_reqs = [r for p, r in RangeHandler.requests if p == "/b"]
	# A short probe, then the rest of the estimate, then the stream carries on after it
	assert b_reqs == ["bytes=0-65535", f"bytes=65536-{len(data) - 1}", f"bytes={len(data)}-"]


def run_prefetch(url: str, track: SimpleNamespace) -> StreamFeeder:
	"""Run one prefetch of track from url, synchronously"""
	pctl = SimpleNamespace(
		playing_length=100.0, decode_time=0.0, buffering_percent=0,
		get_url=lambda t: (url, None), transcode_bitrate=lambda t: 0)
	tauon = SimpleNamespace(pctl=pctl, cachement=None, prefs=SimpleNamespace(cache_limit=0))
	feeder = StreamFeeder(tauon, wrap(FakeAud()))
	feeder._prefetch_target = track
	feeder._prefetch_worker(track)
	return feeder


def test_prefetch_reaches_past_a_large_tag(server) -> None:
	track = SimpleNamespace(is_network=True, length=100.0, bitrate=0, title="C")
	feeder = run_prefetch(f"{server}/c", track)
	start = audio_data_offset(FILES["/c"])
	# 10 s at 3000 B/s past the tag, plus slack
	assert len(feeder._prefetch_data) == start + 30_000 + 65_536
	assert feeder._prefetch_data == FILES["/c"][:len(feeder._prefetch_data)]
	assert [r for p, r in RangeHandler.requests if p == "/c"] == [
		"bytes=0-65535", f"bytes=65536-{start + 30_000 + 65_536 - 1}"]


def test_prefetch_goes_by_the_track_size_and_keeps_its_connection(probe: str) -> None:
	size = ProbeHandler.size
	track = SimpleNamespace(is_network=True, length=100.0, bitrate=0, size=size, title="X")
	feeder = run_prefetch(probe, track)
	want = size // 10 + 65_536
	assert len(feeder._prefetch_data) == want
	assert ProbeHandler.ranges == [f"bytes=0-{want - 1}"]
	# The next request, such as the stream carrying on, can use the same connection
	assert feeder._prefetch_session.get(probe, headers={"Range": "bytes=0-9"}).content == ProbeHandler.body[:10]
	assert ProbeHandler.connections == 1


def test_claim_needs_matching_track() -> None:
	feeder = StreamFeeder.__new__(StreamFeeder)
	feeder._prefetch_lock = threading.Lock()
	feeder.prefetch_max_age = 60
	feeder._prefetch_target = SimpleNamespace(title="X")
	feeder._prefetch_url = "http://x"
	feeder._prefetch_data = b"abc"
	feeder._prefetch_size = 3
	feeder._prefetch_done = True
	feeder._prefetch_time = time.monotonic()
	feeder._inject = None
	assert feeder.claim_prefetch(SimpleNamespace(title="Y")) is None
	feeder._prefetch_time -= 120
	assert feeder.claim_prefetch(feeder._prefetch_target) is None  # too old
	feeder._prefetch_time = time.monotonic()
	assert feeder.claim_prefetch(feeder._prefetch_target) == "http://x"
	assert feeder._inject[1] == b"abc"
	assert feeder._prefetch_target is None


class FlakyHandler(BaseHTTPRequestHandler):
	"""Serves /a, misbehaving for the first requests as `plan` says: "cut" sends
	half of what was asked for and hangs up, "drop" hangs up without answering,
	a number answers with that status."""

	plan: list[str | int] = []
	seen: list[dict[str, str]] = []

	def log_message(self, *args) -> None:
		pass

	def do_GET(self) -> None:
		data = FILES["/a"]
		rng = self.headers.get("Range", "")
		FlakyHandler.seen.append(dict(self.headers))
		start = int(rng.split("=")[1].split("-")[0]) if rng else 0
		step = FlakyHandler.plan.pop(0) if FlakyHandler.plan else "ok"
		if step == "drop":
			self.connection.close()
			return
		if isinstance(step, int):
			self.send_response(step)
			self.send_header("Content-Length", "0")
			self.end_headers()
			return
		self.send_response(206)
		self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
		self.send_header("Content-Length", str(len(data) - start))
		self.end_headers()
		end = start + (len(data) - start) // 2 if step == "cut" else len(data)
		try:
			self.wfile.write(data[start:end])
		except OSError:
			pass
		if step == "cut":
			self.close_connection = True


class FailingAud(FakeAud):
	"""Records a failed stream rather than raising inside the feeder thread"""

	def __init__(self) -> None:
		super().__init__()
		self.failed = False

	def net_generation(self) -> int:
		return -1 if self.failed else self.gen

	def net_fail(self, gen: int) -> None:
		self.failed = True


@pytest.fixture
def flaky():
	FlakyHandler.plan = []
	FlakyHandler.seen = []
	srv = ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
	threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
	yield f"http://127.0.0.1:{srv.server_address[1]}/a"
	srv.shutdown()


def make_feeder(aud: FailingAud | None = None) -> tuple[StreamFeeder, FailingAud]:
	pctl = SimpleNamespace(
		playing_length=100.0, decode_time=0.0, buffering_percent=0,
		get_url=lambda t: ("", None), transcode_bitrate=lambda t: 0)
	tauon = SimpleNamespace(pctl=pctl, cachement=None, prefs=SimpleNamespace(cache_limit=0))
	aud = aud or FailingAud()
	feeder = StreamFeeder(tauon, wrap(aud))
	aud.feeder = feeder
	feeder.retry_pause = 0.01
	return feeder, aud


def test_a_stream_that_has_started_rides_out_an_outage(flaky) -> None:
	# The connection drops partway and the server can't be reached for a while
	FlakyHandler.plan = ["cut", "drop", "drop", "drop", "drop", "drop", "drop"]
	feeder, aud = make_feeder()
	aud.open(flaky, cap=10**9)
	wait_for(lambda: len(aud.buf) == len(FILES["/a"]) or aud.failed, timeout=15)
	assert not aud.failed
	assert bytes(aud.buf) == FILES["/a"]
	assert FlakyHandler.plan == []


def test_a_started_stream_gives_up_once_the_outage_outlasts_the_window(flaky) -> None:
	FlakyHandler.plan = ["cut"] + ["drop"] * 10_000
	feeder, aud = make_feeder()
	feeder.retry_window = 0.3
	aud.open(flaky, cap=10**9)
	wait_for(lambda: aud.failed, timeout=15)
	assert 0 < len(aud.buf) < len(FILES["/a"])
	assert feeder.last_failure_transient


def test_a_stream_that_cannot_start_fails_promptly_and_says_why(flaky) -> None:
	FlakyHandler.plan = ["drop"] * 10_000
	feeder, aud = make_feeder()
	aud.open(flaky, cap=10**9)
	wait_for(lambda: aud.failed, timeout=15)
	# One try and three more, not a long wait in front of a silent player
	assert 10_000 - len(FlakyHandler.plan) == 4
	# The connection failed, so the track isn't one that can't be streamed
	assert feeder.last_failure_transient


def test_a_refused_stream_is_not_put_down_to_the_connection(flaky) -> None:
	FlakyHandler.plan = [404]
	feeder, aud = make_feeder()
	aud.open(flaky, cap=10**9)
	wait_for(lambda: aud.failed)
	assert not feeder.last_failure_transient


def test_a_busy_server_is_tried_again(flaky) -> None:
	FlakyHandler.plan = [503, 503]
	feeder, aud = make_feeder()
	aud.open(flaky, cap=10**9)
	wait_for(lambda: len(aud.buf) == len(FILES["/a"]) or aud.failed)
	assert not aud.failed


def test_stream_requests_ask_for_the_bytes_as_they_are(flaky) -> None:
	feeder, aud = make_feeder()
	aud.open(flaky, cap=10**9)
	wait_for(lambda: len(aud.buf) == len(FILES["/a"]))
	# The feeder reads the raw body, so a compressed one would be fed as it is
	assert FlakyHandler.seen[0]["Accept-Encoding"] == "identity"


class SlowHandler(BaseHTTPRequestHandler):
	"""Slow bodies for /trickle, /stall and /seekstall.

	/trickle sends 2 KB every 0.2 s. /stall sends 10 KB then hangs until `release`
	is set. /seekstall does that only for a request from the start.
	"""

	release = threading.Event()
	size = 200_000
	body = (bytes(range(256)) * (size // 256 + 1))[:size]

	def log_message(self, *args: object) -> None:
		pass

	def do_GET(self) -> None:
		cls = SlowHandler
		path = self.path.split("?")[0]
		rng = self.headers.get("Range", "")
		start = int(rng.split("=")[1].split("-")[0]) if rng else 0
		self.send_response(206)
		self.send_header("Content-Range", f"bytes {start}-{cls.size - 1}/{cls.size}")
		self.send_header("Content-Length", str(cls.size - start))
		self.end_headers()
		try:
			if path == "/trickle":
				for i in range(start, cls.size, 2048):
					self.wfile.write(cls.body[i:i + 2048])
					self.wfile.flush()
					if cls.release.wait(0.2):
						return
			elif path == "/stall" or (path == "/seekstall" and start == 0):
				self.wfile.write(cls.body[start:start + 10_000])
				self.wfile.flush()
				cls.release.wait(60)
			else:
				self.wfile.write(cls.body[start:])
		except OSError:
			pass


@pytest.fixture
def slow() -> Iterator[str]:
	SlowHandler.release.clear()
	srv = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
	threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
	yield f"http://127.0.0.1:{srv.server_address[1]}"
	SlowHandler.release.set()
	srv.shutdown()
	srv.server_close()


class SeekAud(FailingAud):
	"""FakeAud whose window can move: seek() restarts the buffer at a new offset."""

	def __init__(self) -> None:
		super().__init__()
		self.base = 0
		self.seek_fed: list[tuple[int, int]] = []

	def open(self, url: str, cap: int) -> None:
		super().open(url, cap)
		self.base = 0

	def seek(self, offset: int) -> None:
		with self.lock:
			self.base = offset
			self.buf = bytearray()
			self.seek_fed = []

	def net_want(self, gen: int) -> int:
		with self.lock:
			if gen != self.gen:
				return -2
			return self.base + len(self.buf)

	def net_feed(self, gen: int, offset: int, data: bytes, n: int) -> int:
		with self.lock:
			if gen != self.gen:
				return -1
			if offset != self.base + len(self.buf):
				return -2
			self.buf += data[:n]
			self.fed.append((offset, n))
			if self.base:
				self.seek_fed.append((offset, n))
			return n


def test_a_slow_stream_is_fed_as_it_arrives(slow: str) -> None:
	feeder, aud = make_feeder()
	aud.open(f"{slow}/trickle", cap=10**9)
	wait_for(lambda: len(aud.buf) > 0, timeout=1.5)
	assert not feeder.last_failure_transient


def test_skipping_a_stalled_stream_serves_the_new_one_quickly(slow: str) -> None:
	_feeder, aud = make_feeder()
	aud.open(f"{slow}/stall", cap=10**9)
	wait_for(lambda: len(aud.buf) >= 10_000, timeout=1.0)
	aud.open(f"{slow}/b", cap=10**9)
	wait_for(lambda: len(aud.buf) == SlowHandler.size, timeout=3.0)
	assert bytes(aud.buf) == SlowHandler.body


def test_seeking_in_a_stalled_stream_serves_the_new_offset_quickly(slow: str) -> None:
	_feeder, aud = make_feeder(SeekAud())
	aud.open(f"{slow}/seekstall", cap=10**9)
	wait_for(lambda: len(aud.buf) >= 10_000, timeout=1.0)
	aud.seek(100_000)
	wait_for(lambda: bool(aud.seek_fed), timeout=3.0)
	assert aud.seek_fed[0][0] == 100_000


def test_abandoning_a_stalled_read_is_not_counted_as_a_failed_connection(slow: str) -> None:
	feeder, aud = make_feeder()
	aud.open(f"{slow}/stall", cap=10**9)
	wait_for(lambda: len(aud.buf) >= 10_000, timeout=1.0)
	aud.open(f"{slow}/b", cap=10**9)
	wait_for(lambda: len(aud.buf) == SlowHandler.size, timeout=3.0)
	assert not aud.failed
	assert not feeder.last_failure_transient


class ProbeHandler(BaseHTTPRequestHandler):
	"""Keep-alive range server that records each request's Range header and counts the TCP connections.

	`pace` > 0 sends the body that many bytes at a time, 20 ms apart.
	"""

	protocol_version = "HTTP/1.1"
	size = 400_000
	body = (bytes(range(256)) * (size // 256 + 1))[:size]
	ranges: list[str] = []
	connections = 0
	pace = 0
	lock = threading.Lock()

	def setup(self) -> None:
		super().setup()
		with ProbeHandler.lock:
			ProbeHandler.connections += 1

	def log_message(self, *args: object) -> None:
		pass

	def do_GET(self) -> None:
		cls = ProbeHandler
		rng = self.headers.get("Range", "")
		cls.ranges.append(rng)
		first, _sep, last = rng.split("=")[1].partition("-")
		start = int(first)
		end = int(last) if last else cls.size - 1
		end = min(end, cls.size - 1)
		self.send_response(206)
		self.send_header("Content-Range", f"bytes {start}-{end}/{cls.size}")
		self.send_header("Content-Length", str(end - start + 1))
		self.end_headers()
		try:
			step = cls.pace or 65536
			for i in range(start, end + 1, step):
				self.wfile.write(cls.body[i:min(i + step, end + 1)])
				self.wfile.flush()
				if cls.pace:
					time.sleep(0.02)
		except OSError:
			pass


class QuietServer(ThreadingHTTPServer):
	daemon_threads = True

	def handle_error(self, request, client_address) -> None:  # noqa: ANN001
		pass  # the feeder hangs up on requests it no longer wants


@pytest.fixture
def probe() -> Iterator[str]:
	cls = ProbeHandler
	cls.ranges = []
	cls.connections = 0
	cls.pace = 0
	srv = QuietServer(("127.0.0.1", 0), cls)
	threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
	yield f"http://127.0.0.1:{srv.server_address[1]}/x"
	srv.shutdown()
	srv.server_close()


class SizedSeekAud(SeekAud):
	"""SeekAud that knows the file's end, so a finished stream stops asking.

	Holds at most `cap` bytes past the last seek.
	"""

	def net_feed(self, gen: int, offset: int, data: bytes, n: int) -> int:
		n = min(n, self.cap - len(self.buf))
		return super().net_feed(gen, offset, data, n) if n > 0 else 0

	def net_want(self, gen: int) -> int:
		with self.lock:
			if gen != self.gen:
				return -2
			if 0 <= self.size <= self.base + len(self.buf):
				return -1
			return self.base + len(self.buf)


def test_a_seek_is_served_by_a_short_request_and_then_the_rest(probe: str) -> None:
	_feeder, aud = make_feeder(SizedSeekAud())
	aud.open(probe, cap=20_000)
	wait_for(lambda: len(aud.buf) >= 20_000, timeout=2.0)
	aud.seek(100_000)
	aud.cap = 10**9
	wait_for(lambda: aud.size > 0 and aud.base + len(aud.buf) == ProbeHandler.size, timeout=3.0)
	assert not aud.failed
	assert "bytes=100000-165535" in ProbeHandler.ranges
	assert ProbeHandler.ranges.index("bytes=165536-") > ProbeHandler.ranges.index("bytes=100000-165535")
	assert ProbeHandler.ranges[0] == "bytes=0-"
	assert bytes(aud.buf) == ProbeHandler.body[100_000:]


def test_a_decoder_hopping_around_reuses_the_connection(probe: str) -> None:
	ProbeHandler.pace = 8192  # a probe takes a while to arrive, so most is left when the player moves on
	feeder, aud = make_feeder(SizedSeekAud())
	aud.open(probe, cap=8192)  # the feeder waits with its request open
	wait_for(lambda: len(aud.buf) >= 8192, timeout=2.0)
	time.sleep(0.05)  # let the feeder park with a full buffer, rather than mid-read
	targets = (50_000, 190_000, 330_000)
	for target in targets:
		feeder.speed = 1e9  # as measured on a fast link
		aud.seek(target)
		wait_for(lambda: len(aud.buf) >= 8192, timeout=3.0)
		assert bytes(aud.buf[:4096]) == ProbeHandler.body[target:target + 4096]
		time.sleep(0.05)
	assert len(ProbeHandler.ranges) >= len(targets) + 1
	assert ProbeHandler.connections < len(ProbeHandler.ranges)


def test_a_decoder_seeking_mid_read_is_still_served_by_probes_on_one_connection(probe: str) -> None:
	ProbeHandler.pace = 8192
	feeder, aud = make_feeder(SizedSeekAud())
	aud.open(probe, cap=8192)
	wait_for(lambda: len(aud.buf) >= 4096, timeout=2.0)
	targets = (50_000, 120_000, 190_000, 260_000, 330_000)
	for target in targets:
		feeder.speed = 1e9
		aud.seek(target)  # the feeder finds out when its next feed is refused
		wait_for(lambda: len(aud.buf) >= 4096, timeout=3.0)
		assert bytes(aud.buf[:4096]) == ProbeHandler.body[target:target + 4096]
	assert ProbeHandler.ranges == ["bytes=0-"] + [f"bytes={t}-{t + 65535}" for t in targets]
	assert ProbeHandler.connections < len(ProbeHandler.ranges)


def test_a_replaced_stream_starts_with_an_open_ended_request(probe: str) -> None:
	_feeder, aud = make_feeder(SizedSeekAud())
	aud.open(probe, cap=8192)
	wait_for(lambda: len(aud.buf) >= 8192, timeout=2.0)
	aud.seek(100_000)
	wait_for(lambda: len(aud.buf) >= 4096, timeout=3.0)
	aud.open(probe, cap=10**9)  # a new stream, so the old one's feeds are refused
	wait_for(lambda: aud.size > 0 and len(aud.buf) == ProbeHandler.size, timeout=3.0)
	assert ProbeHandler.ranges[-1] == "bytes=0-"
	assert bytes(aud.buf) == ProbeHandler.body


def test_the_download_rate_is_reported_to_the_backend(probe: str) -> None:
	rates: list[int] = []
	aud = SizedSeekAud()
	aud.net_set_rate = lambda _gen, rate: rates.append(rate)
	ProbeHandler.pace = 4000  # 4 KB per 20 ms, about 200 KB/s at most
	_feeder, _ = make_feeder(aud)
	aud.open(probe, cap=10**9)
	wait_for(lambda: any(100_000 <= r <= 400_000 for r in rates), timeout=3.0)
	assert rates
	assert all(r > 0 for r in rates)
	assert any(100_000 <= r <= 400_000 for r in rates), rates
