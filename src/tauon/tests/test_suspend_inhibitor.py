# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com
"""Blocking suspend during playback.

"Block suspend" used to take a logind "idle" lock. KDE's PowerDevil reads that
as a request to keep the screen on too, so the monitor never dimmed or slept
while music played (issue #2338). The XDG inhibit portal's Suspend flag blocks
automatic suspend only, so it is tried first, with the logind lock kept as the
fallback for desktops without an inhibit portal.
"""

from __future__ import annotations

import os

import pytest
from gi.repository import Gio, GLib

from tauon.t_modules.t_dbus import PORTAL_INHIBIT_SUSPEND, SuspendInhibitor


class FakeSessionBus:
	def __init__(self) -> None:
		self.matches: dict[int, str] = {}
		self.next_match = 1
		self.closed: list[str] = []

	def get_unique_name(self) -> str:
		return ":1.42"

	def signal_subscribe(self, sender, iface, member, path, arg0, flags, callback) -> int:
		match = self.next_match
		self.next_match += 1
		self.matches[match] = path
		return match

	def signal_unsubscribe(self, match: int) -> None:
		del self.matches[match]

	def call_sync(self, name, path, iface, method, params, reply_type, flags, timeout, cancellable) -> GLib.Variant:
		assert (iface, method) == ("org.freedesktop.portal.Request", "Close")
		self.closed.append(path)
		return GLib.Variant("()", ())


class FakePortal:
	def __init__(self, fail: bool = False) -> None:
		self.fail = fail
		self.calls: list[tuple[int, dict]] = []

	def call_sync(self, method, params, flags, timeout, cancellable) -> GLib.Variant:
		assert method == "Inhibit"
		if self.fail:
			raise Gio.DBusError.new_for_dbus_error("org.freedesktop.DBus.Error.Failed", "No inhibit backend")
		_window, inhibit_flags, options = params.unpack()
		self.calls.append((inhibit_flags, options))
		return GLib.Variant("(o)", (f"/org/freedesktop/portal/desktop/request/1_42/{options['handle_token']}",))


class FakeFdList:
	def get(self, index: int) -> int:
		return os.open(os.devnull, os.O_RDONLY)


class FakeLogin:
	def __init__(self) -> None:
		self.calls: list[tuple[str, str]] = []

	def call_with_unix_fd_list_sync(self, method, params, flags, timeout, fd_list, cancellable):
		what, _who, _why, mode = params.unpack()
		self.calls.append((what, mode))
		return GLib.Variant("(h)", (0,)), FakeFdList()


def make_inhibitor(portal: FakePortal | None, login: FakeLogin | None) -> tuple[SuspendInhibitor, FakeSessionBus]:
	inhibitor = SuspendInhibitor()
	bus = FakeSessionBus()
	if portal is not None:
		inhibitor.session_bus = bus
		inhibitor.portal = portal
	inhibitor.login = login
	return inhibitor, bus


def test_portal_is_preferred_and_only_asks_to_block_suspend() -> None:
	portal, login = FakePortal(), FakeLogin()
	inhibitor, bus = make_inhibitor(portal, login)

	inhibitor.acquire()
	inhibitor.acquire()

	assert [flags for flags, _ in portal.calls] == [PORTAL_INHIBIT_SUSPEND]
	assert login.calls == []
	assert list(bus.matches.values()) == [inhibitor.portal_handle]


def test_release_closes_the_portal_request() -> None:
	inhibitor, bus = make_inhibitor(FakePortal(), FakeLogin())
	inhibitor.acquire()
	handle = inhibitor.portal_handle

	inhibitor.release()

	assert bus.closed == [handle]
	assert bus.matches == {}
	assert inhibitor.portal_handle is None


def test_failed_portal_call_falls_back_to_logind_idle() -> None:
	login = FakeLogin()
	inhibitor, bus = make_inhibitor(FakePortal(fail=True), login)

	inhibitor.acquire()

	assert login.calls == [("idle", "block")]
	assert inhibitor.portal is None
	assert bus.matches == {}


def test_portal_denial_falls_back_to_logind_idle() -> None:
	login = FakeLogin()
	inhibitor, bus = make_inhibitor(FakePortal(), login)
	inhibitor.acquire()

	inhibitor.on_portal_response(inhibitor.portal_handle, 2)

	assert login.calls == [("idle", "block")]
	assert inhibitor.portal is None
	assert inhibitor.portal_handle is None
	assert bus.matches == {}


def test_portal_success_response_keeps_the_lock() -> None:
	login = FakeLogin()
	inhibitor, _ = make_inhibitor(FakePortal(), login)
	inhibitor.acquire()
	handle = inhibitor.portal_handle

	inhibitor.on_portal_response(handle, 0)

	assert inhibitor.portal_handle == handle
	assert login.calls == []


def test_without_portal_logind_lock_is_taken_and_dropped() -> None:
	login = FakeLogin()
	inhibitor, _ = make_inhibitor(None, login)

	inhibitor.acquire()
	assert login.calls == [("idle", "block")]
	assert inhibitor.login_lock is not None

	fd = inhibitor.login_lock.fd
	inhibitor.release()
	assert inhibitor.login_lock is None
	# Closing the fd is what lets logind drop the lock
	with pytest.raises(OSError):
		os.fstat(fd)


def test_nothing_available() -> None:
	inhibitor, _ = make_inhibitor(None, None)
	assert not inhibitor.available
	inhibitor.acquire()
	inhibitor.release()
