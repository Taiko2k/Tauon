"""Show a file selected in the desktop's file manager on Linux, inside Flatpak or not"""

# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import logging
import os
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
	from gi.repository import Gio

PORTAL_NAME = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
OPEN_URI = "org.freedesktop.portal.OpenURI"
FILE_MANAGER_NAME = "org.freedesktop.FileManager1"
FILE_MANAGER_PATH = "/org/freedesktop/FileManager1"

# Long enough for a cold start of the portal or file manager, in ms. Blocks a worker thread only.
CHECK_TIMEOUT = 5000
OPEN_TIMEOUT = 10000

# The request may still be delivered, so falling back would open a second window
TIMEOUT_ERRORS = ("org.freedesktop.DBus.Error.NoReply", "org.freedesktop.DBus.Error.Timeout")

# One reveal at a time, so repeat clicks don't queue up behind a slow one
busy = threading.Lock()


def via_portal(bus: Gio.DBusConnection, path: str, token: str | None = None) -> bool:
	"""OpenURI.OpenDirectory, which the portal turns into ShowItems on the host"""
	from gi.repository import Gio, GLib  # noqa: PLC0415

	from tauon.t_modules.t_dbus import name_available  # noqa: PLC0415

	if not name_available(bus, PORTAL_NAME, CHECK_TIMEOUT):
		return False
	version = bus.call_sync(
		PORTAL_NAME, PORTAL_PATH, "org.freedesktop.DBus.Properties", "Get",
		GLib.Variant("(ss)", (OPEN_URI, "version")), None, Gio.DBusCallFlags.NONE, CHECK_TIMEOUT, None).unpack()[0]
	# OpenDirectory arrived in version 3
	if int(version) < 3:
		return False
	# Older portals ignore option keys they don't know
	options = {"activation_token": GLib.Variant("s", token)} if token else {}
	fds = Gio.UnixFDList()
	fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
	try:
		# append() dups the fd
		index = fds.append(fd)
	finally:
		os.close(fd)
	bus.call_with_unix_fd_list_sync(
		PORTAL_NAME, PORTAL_PATH, OPEN_URI, "OpenDirectory", GLib.Variant("(sha{sv})", ("", index, options)),
		None, Gio.DBusCallFlags.NONE, OPEN_TIMEOUT, fds, None)
	return True


def via_file_manager(bus: Gio.DBusConnection, path: str, token: str | None = None) -> bool:
	"""FileManager1.ShowItems, implemented by Nautilus, Dolphin, Nemo, Thunar and others"""
	from gi.repository import Gio, GLib  # noqa: PLC0415

	from tauon.t_modules.t_dbus import name_available  # noqa: PLC0415

	if not name_available(bus, FILE_MANAGER_NAME, CHECK_TIMEOUT):
		return False
	# The startup id carries the activation token on Wayland
	bus.call_sync(
		FILE_MANAGER_NAME, FILE_MANAGER_PATH, FILE_MANAGER_NAME, "ShowItems",
		GLib.Variant("(ass)", ([Path(path).absolute().as_uri()], token or "")),
		None, Gio.DBusCallFlags.NONE, OPEN_TIMEOUT, None)
	return True


def open_parent(path: str, token: str | None = None) -> None:
	# A copied environment, as setenv isn't thread-safe
	env = {**os.environ, "XDG_ACTIVATION_TOKEN": token} if token else None
	subprocess.Popen(["xdg-open", os.path.dirname(path) + "/"], env=env)


def reveal_file(path: str, token: str | None = None, sandboxed: bool = False) -> str:
	"""Try FileManager1, the portal, then plain xdg-open. Blocking; call from a thread. Returns the method used.

	token is an xdg-activation token (t_wayland_activation) so the file manager may take focus on Wayland.
	Outside a sandbox FileManager1 goes first: the portal deadlocks for 25 s while it activates the
	file manager (xdg-desktop-portal#2093, fixed after 1.22.1). In Flatpak only the portal is reachable.
	"""
	if not busy.acquire(blocking=False):
		logging.info("Already revealing a file, ignoring")
		return "busy"
	try:
		return reveal(path, token, sandboxed)
	finally:
		busy.release()


def reveal(path: str, token: str | None, sandboxed: bool) -> str:
	if not os.path.isfile(path):
		open_parent(path, token)
		return "xdg-open"
	try:
		from gi.repository import GLib  # noqa: PLC0415

		from tauon.t_modules.t_dbus import remote_error_name, session_bus  # noqa: PLC0415

		bus = session_bus()
	except Exception:
		logging.exception("No session bus to reveal a file")
		open_parent(path, token)
		return "xdg-open"
	attempts = [
		("FileManager1", lambda: via_file_manager(bus, path, token)),
		("portal", lambda: via_portal(bus, path, token)),
	]
	if sandboxed:
		attempts.reverse()
	for name, attempt in attempts:
		try:
			if attempt():
				return name
		except GLib.Error as e:
			if remote_error_name(e) in TIMEOUT_ERRORS:
				logging.warning("Revealing a file through %s timed out, not trying further", name)
				return "timeout"
			logging.exception("Revealing a file through %s failed", name)
		except (OSError, ValueError, TypeError):
			logging.exception("Revealing a file through %s failed", name)
	open_parent(path, token)
	return "xdg-open"
