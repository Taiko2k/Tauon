"""Tauon Music Box - Module for DBus interaction"""

# Copyright © 2015-2019, Taiko2k captain(dot)gxj(at)gmail.com

#     This file is part of Tauon Music Box.
#
#     Tauon Music Box is free software: you can redistribute it and/or modify
#     it under the terms of the GNU General Public License as published by
#     the Free Software Foundation, either version 3 of the License, or
#     (at your option) any later version.
#
#     Tauon Music Box is distributed in the hope that it will be useful,
#     but WITHOUT ANY WARRANTY; without even the implied warranty of
#     MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#     GNU Lesser General Public License for more details.
#
#     You should have received a copy of the GNU General Public License
#     along with Tauon Music Box.  If not, see <http://www.gnu.org/licenses/>.

from __future__ import annotations

import logging
import os
import threading
import urllib.parse
from typing import TYPE_CHECKING, Any

from gi.repository import Gio, GLib

from tauon.t_modules.t_enums import PlayingState  # noqa: E402
from tauon.t_modules.t_extra import filename_to_metadata, star_count2  # noqa: E402

if TYPE_CHECKING:
	from collections.abc import Callable

	from tauon.t_modules.t_main import GuiVar, PlayerCtl, Tauon

PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"
ROOT_IFACE = "org.mpris.MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"

MPRIS_XML = """
<node>
	<interface name="org.mpris.MediaPlayer2">
		<method name="Raise"/>
		<method name="Quit"/>
		<property name="CanQuit" type="b" access="read"/>
		<property name="CanRaise" type="b" access="read"/>
		<property name="HasTrackList" type="b" access="read"/>
		<property name="Identity" type="s" access="read"/>
		<property name="DesktopEntry" type="s" access="read"/>
		<property name="SupportedUriSchemes" type="as" access="read"/>
		<property name="SupportedMimeTypes" type="as" access="read"/>
	</interface>
	<interface name="org.mpris.MediaPlayer2.Player">
		<method name="Next"/>
		<method name="Previous"/>
		<method name="Pause"/>
		<method name="PlayPause"/>
		<method name="Stop"/>
		<method name="Play"/>
		<method name="Seek"><arg name="Offset" type="x" direction="in"/></method>
		<method name="SetPosition">
			<arg name="TrackId" type="o" direction="in"/>
			<arg name="Position" type="x" direction="in"/>
		</method>
		<method name="OpenUri"><arg name="Uri" type="s" direction="in"/></method>
		<method name="LovePlaying"/>
		<method name="UnLovePlaying"/>
		<signal name="Seeked"><arg name="Position" type="x"/></signal>
		<property name="PlaybackStatus" type="s" access="read"/>
		<property name="LoopStatus" type="s" access="readwrite"/>
		<property name="Rate" type="d" access="readwrite"/>
		<property name="Shuffle" type="b" access="readwrite"/>
		<property name="Volume" type="d" access="readwrite"/>
		<property name="Position" type="x" access="read">
			<annotation name="org.freedesktop.DBus.Property.EmitsChangedSignal" value="false"/>
		</property>
		<property name="MinimumRate" type="d" access="read"/>
		<property name="MaximumRate" type="d" access="read"/>
		<property name="CanGoNext" type="b" access="read"/>
		<property name="CanGoPrevious" type="b" access="read"/>
		<property name="CanPlay" type="b" access="read"/>
		<property name="CanPause" type="b" access="read"/>
		<property name="CanSeek" type="b" access="read"/>
		<property name="CanControl" type="b" access="read"/>
		<property name="Metadata" type="a{sv}" access="read"/>
	</interface>
</node>
"""

# Metadata is kept as a dict of GLib.Variant, so its values are already typed
PROPERTY_TYPES = {
	info.name: info.signature
	for iface in Gio.DBusNodeInfo.new_for_xml(MPRIS_XML).interfaces
	for info in iface.properties
}


def session_bus() -> Gio.DBusConnection:
	"""GIO's shared session bus connection, kept open if the bus goes away"""
	bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
	# GIO exits the process when a shared connection closes
	bus.set_exit_on_close(False)
	return bus


def system_bus() -> Gio.DBusConnection:
	bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
	bus.set_exit_on_close(False)
	return bus


def name_available(bus: Gio.DBusConnection, name: str, timeout: int = -1) -> bool:
	"""True if something owns the bus name or D-Bus can start it"""
	def ask(method: str, params: GLib.Variant | None) -> Any:
		return bus.call_sync(
			"org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", method,
			params, None, Gio.DBusCallFlags.NONE, timeout, None).unpack()[0]

	return bool(ask("NameHasOwner", GLib.Variant("(s)", (name,)))) or name in ask("ListActivatableNames", None)


def remote_error_name(e: GLib.Error) -> str | None:
	"""The D-Bus error name of a failed call, such as org.freedesktop.DBus.Error.NoReply"""
	if e.matches(Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT):
		return "org.freedesktop.DBus.Error.Timeout"
	return Gio.DBusError.encode_gerror(e)


class InhibitLock:
	"""A logind inhibitor, held for as long as its file descriptor is open"""

	def __init__(self, fd: int) -> None:
		self.fd: int | None = fd

	def close(self) -> None:
		fd, self.fd = self.fd, None
		if fd is not None:
			os.close(fd)

	def __del__(self) -> None:
		self.close()


def login_inhibit(login: Gio.DBusProxy, what: str, why: str, mode: str) -> InhibitLock:
	result, fd_list = login.call_with_unix_fd_list_sync(
		"Inhibit", GLib.Variant("(ssss)", (what, "Tauon Music Box", why, mode)),
		Gio.DBusCallFlags.NONE, -1, None, None)
	# get() dups, the list closes its own copy when freed
	return InhibitLock(fd_list.get(result.unpack()[0]))


class MPRIS:
	def __init__(self, object_path: str, tauon: Tauon) -> None:
		self.tauon: Tauon = tauon
		self.gui: GuiVar = tauon.gui
		self.pctl: PlayerCtl = tauon.pctl
		self.object_path = object_path

		self.playing_index = -1
		self.last_playing_time: float = 0.0
		self.last_track_index: int = -1

		self.root_properties: dict[str, Any] = {
			"CanQuit": True,
			#'Fullscreen'
			#'CanSetFullscreen'
			"CanRaise": True,
			"HasTrackList": False,
			"Identity": tauon.t_title,
			"DesktopEntry": tauon.t_id,
			"SupportedUriSchemes": ["file"],
			"SupportedMimeTypes": ["audio/mpeg", "audio/flac", "audio/ogg", "audio/m4a"],
		}

		self.player_properties: dict[str, Any] = {
			"PlaybackStatus": "Stopped",
			"LoopStatus": self.get_loop_status(),
			"Rate": 1.0,
			"Shuffle": self.pctl.random_mode,
			"Volume": self.pctl.output_volume / 100,
			"Position": 0,
			"MinimumRate": 1.0,
			"MaximumRate": 1.0,
			"CanGoNext": True,
			"CanGoPrevious": True,
			"CanPlay": True,
			"CanPause": True,
			"CanSeek": True,
			"CanControl": True,
			"Metadata": {},
		}

		self.methods: dict[str, Callable[..., None]] = {
			"Raise": self.Raise,
			"Quit": self.Quit,
			"Next": self.Next,
			"Previous": self.Previous,
			"Pause": self.Pause,
			"PlayPause": self.PlayPause,
			"Stop": self.Stop,
			"Play": self.Play,
			"Seek": self.Seek,
			"SetPosition": self.SetPosition,
			"OpenUri": self.OpenUri,
			"LovePlaying": self.LovePlaying,
			"UnLovePlaying": self.UnLovePlaying,
		}

		# Export last: the main thread dispatches incoming calls as soon as the
		# name is claimed, so every property must already exist. Calls are
		# dispatched on the context that is thread-default here, GLib's default one.
		self.bus = session_bus()
		self.registrations = [
			# No property handlers: GIO then routes org.freedesktop.DBus.Properties to on_call
			self.bus.register_object(object_path, info, self.on_call, None, None)
			for info in Gio.DBusNodeInfo.new_for_xml(MPRIS_XML).interfaces
		]
		self.owner_id = Gio.bus_own_name_on_connection(
			self.bus, "org.mpris.MediaPlayer2.tauon", Gio.BusNameOwnerFlags.NONE, None, None)

	@staticmethod
	def variant(name: str, value: Any) -> GLib.Variant:
		signature = PROPERTY_TYPES[name]
		return GLib.Variant(signature, bool(value) if signature == "b" else value)

	def properties(self, interface_name: str) -> dict[str, Any]:
		if interface_name == ROOT_IFACE:
			return self.root_properties
		if interface_name == PLAYER_IFACE:
			return self.player_properties
		return {}

	def on_call(
		self, _connection: Gio.DBusConnection, _sender: str, _path: str, interface_name: str,
		method_name: str, parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation,
	) -> None:
		try:
			args = parameters.unpack()
			if interface_name == PROPERTIES_IFACE:
				if method_name == "Get":
					iface, name = args
					value = self.variant(name, self.properties(iface)[name])
					invocation.return_value(GLib.Variant("(v)", (value,)))
					return
				if method_name == "GetAll":
					values = {k: self.variant(k, v) for k, v in self.properties(args[0]).items()}
					invocation.return_value(GLib.Variant("(a{sv})", (values,)))
					return
				if method_name == "Set":
					self.Set(*args)
					invocation.return_value(None)
					return
			elif method_name in self.methods:
				self.methods[method_name](*args)
				invocation.return_value(None)
				return
		except Exception:
			logging.exception(f"MPRIS {interface_name}.{method_name} failed")
			invocation.return_dbus_error("org.freedesktop.DBus.Error.Failed", f"{method_name} failed")
			return
		invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", f"No method {method_name}")

	def PropertiesChanged(self, interface_name: str, changed: dict[str, Any], invalidated: list[str]) -> None:
		values = {k: self.variant(k, v) for k, v in changed.items()}
		self.bus.emit_signal(
			None, self.object_path, PROPERTIES_IFACE, "PropertiesChanged",
			GLib.Variant("(sa{sv}as)", (interface_name, values, invalidated)))

	def update(self, force: bool = False) -> None:
		changed = {}

		if self.pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM):
			if self.player_properties["PlaybackStatus"] != "Playing":
				self.player_properties["PlaybackStatus"] = "Playing"
				changed["PlaybackStatus"] = self.player_properties["PlaybackStatus"]
		elif self.pctl.playing_state == PlayingState.STOPPED:
			if self.player_properties["PlaybackStatus"] != "Stopped":
				self.player_properties["PlaybackStatus"] = "Stopped"
				changed["PlaybackStatus"] = self.player_properties["PlaybackStatus"]
			self.player_properties["Position"] = 0
		elif self.pctl.playing_state == PlayingState.PAUSED:
			if self.player_properties["PlaybackStatus"] != "Paused":
				self.player_properties["PlaybackStatus"] = "Paused"
				changed["PlaybackStatus"] = self.player_properties["PlaybackStatus"]

		if self.pctl.output_volume / 100 != self.player_properties["Volume"]:
			self.player_properties["Volume"] = self.pctl.output_volume / 100
			changed["Volume"] = self.player_properties["Volume"]

		track = self.pctl.playing_object()
		if track is not None and (track.index != self.playing_index or force):
			self.playing_index = track.index
			id = f"/com/tauon/{track.index}/{abs(self.pctl.playlist_playing_position)}"
			if self.pctl.playing_state == PlayingState.URL_STREAM:
				id = "/com/tauon/radio"

			def s(value: str | None) -> GLib.Variant:
				return GLib.Variant("s", value or "")

			def as_(value: str | None) -> GLib.Variant:
				return GLib.Variant("as", [value or ""])

			d = {
				"mpris:trackid": GLib.Variant("o", id),
				"mpris:length": GLib.Variant("x", int(self.pctl.playing_length * 1000000)),
				"xesam:album": s(track.album),
				"xesam:albumArtist": as_(track.album_artist),
				"xesam:artist": as_(track.artist),
				"xesam:title": s(track.title),
				"xesam:asText": s(track.synced if track.synced else track.lyrics),
				"xesam:autoRating": GLib.Variant("d", star_count2(self.tauon.star_store.get(track.index))),
				"xesam:composer": as_(track.composer),
				"tauon:loved": GLib.Variant("b", bool(self.tauon.love(False, track.index))),
				# added by msmafra
				"xesam:comment": as_(track.comment),
				"xesam:genre": as_(track.genre),
			}
			if not track.title:
				a, t = filename_to_metadata(track.filename)
				if not track.artist:
					d["xesam:artist"] = as_(a)
				d["xesam:title"] = s(t)

			try:
				d["xesam:url"] = s("file://" + urllib.parse.quote(track.fullpath))
			except Exception:
				logging.exception("Uri encode error")

			try:
				i_path = self.tauon.thumb_tracks.path(track)
				if i_path is not None:
					d["mpris:artUrl"] = s("file://" + urllib.parse.quote(i_path))
			except Exception:
				logging.exception("Thumbnail error")
				logging.debug(track.fullpath.encode("utf-8", "replace").decode("utf-8"))

			self.update_progress()

			self.player_properties["Metadata"] = d
			changed["Metadata"] = self.player_properties["Metadata"]

		# Pause stops the radio, so only seeking goes away; widgets grey out play/pause without CanPause
		can_seek = self.pctl.playing_state != PlayingState.URL_STREAM
		if self.player_properties["CanSeek"] != can_seek:
			self.player_properties["CanSeek"] = can_seek
			changed["CanSeek"] = can_seek

		if len(changed) > 0:
			try:
				self.PropertiesChanged(PLAYER_IFACE, changed, [])
			except Exception:
				logging.exception("Error updating MPRIS")
				logging.debug(changed)
				if track is not None:
					logging.debug(track.fullpath)

	def update_progress(self) -> None:
		if (
			self.pctl.repeat_mode
			and not self.pctl.album_repeat_mode
			and self.pctl.playing_object() is not None
			and self.last_track_index == self.pctl.playing_object().index
			and self.pctl.playing_time < self.last_playing_time
		):
			self.seek_do(self.pctl.playing_time)

		self.last_playing_time = self.pctl.playing_time
		self.last_track_index = self.pctl.playing_object().index

		self.player_properties["Position"] = int(self.pctl.playing_time * 1000000)

	def update_shuffle(self) -> None:
		self.player_properties["Shuffle"] = self.pctl.random_mode
		self.PropertiesChanged(PLAYER_IFACE, {"Shuffle": self.pctl.random_mode}, [])

	def update_loop(self) -> None:
		self.player_properties["LoopStatus"] = self.get_loop_status()
		self.PropertiesChanged(PLAYER_IFACE, {"LoopStatus": self.get_loop_status()}, [])

	def get_loop_status(self) -> str:
		if self.pctl.repeat_mode:
			if self.pctl.album_repeat_mode:
				return "Playlist"
			return "Track"
		return "None"

	def Raise(self) -> None:
		self.tauon.request_raise()

	def Quit(self) -> None:
		self.tauon.wake()
		self.tauon.exit("Exit request received from MPRIS2")

	def Set(self, interface_name: str, property_name: str, value: Any) -> None:
		if interface_name == PLAYER_IFACE:
			self.tauon.wake()
			if property_name == "Volume" and not self.tauon.prefs.volume_locked:
				self.pctl.player_volume = min(max(int(value * 100), 0), 100)
				self.pctl.set_volume()
				self.gui.request_frame()
			if property_name == "Shuffle":
				self.pctl.random_mode = bool(value)
				self.update_shuffle()
				self.gui.request_frame()
			if property_name == "LoopStatus":
				if value == "None":
					self.tauon.menu_repeat_off()
				elif value == "Track":
					self.tauon.menu_set_repeat()
				elif value == "Playlist":
					self.tauon.menu_album_repeat()
				self.gui.request_frame()

	def Next(self) -> None:
		self.tauon.wake()
		self.pctl.advance()

	def Previous(self) -> None:
		self.tauon.wake()
		self.pctl.back()

	def Pause(self) -> None:
		self.pctl.pause_only()

	def PlayPause(self) -> None:
		self.tauon.wake()
		self.pctl.play_pause()

	def Stop(self) -> None:
		self.pctl.stop()

	def Play(self) -> None:
		self.tauon.wake()
		self.pctl.play()

	def Seek(self, offset: int) -> None:
		self.pctl.seek_time(self.pctl.playing_time + (offset / 1000000))

	def SetPosition(self, id: str, position: int) -> None:
		self.pctl.seek_time(position / 1000000)

		self.player_properties["Position"] = int(position)

	def OpenUri(self, uri: str) -> None:
		self.tauon.wake()
		self.tauon.open_uri(uri)

	def LovePlaying(self) -> None:
		if not self.tauon.love(set=False):
			self.tauon.love(set=True, no_delay=True)
			self.update(True)
			self.gui.request_tracklist_redraw()

	def UnLovePlaying(self) -> None:
		if self.tauon.love(set=False):
			self.tauon.love(set=True, no_delay=True)
			self.update(True)
			self.gui.request_tracklist_redraw()

	def Seeked(self, position: int) -> None:
		self.bus.emit_signal(None, self.object_path, PLAYER_IFACE, "Seeked", GLib.Variant("(x)", (position,)))

	def seek_do(self, seconds: float) -> None:
		self.Seeked(int(seconds * 1000000))


PORTAL_NAME = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_INHIBIT_SUSPEND = 4


class SuspendInhibitor:
	"""Blocks automatic suspend while audio is playing.

	Prefers the XDG inhibit portal's Suspend flag, which leaves screen dimming
	and blanking alone. Falls back to a logind "idle" lock, which KDE also
	treats as a request to keep the screen on.
	"""

	def __init__(self) -> None:
		self.session_bus: Gio.DBusConnection | None = None
		self.portal: Gio.DBusProxy | None = None
		self.login: Gio.DBusProxy | None = None
		self.portal_handle: str | None = None
		self.portal_match: int | None = None
		self.login_lock: InhibitLock | None = None
		self.token_count: int = 0
		self.lock = threading.Lock()

	@property
	def available(self) -> bool:
		return self.portal is not None or self.login is not None

	def connect_portal(self) -> None:
		try:
			bus = session_bus()
			# Only exported when a portal backend implements it
			bus.call_sync(
				PORTAL_NAME, PORTAL_PATH, PROPERTIES_IFACE, "Get",
				GLib.Variant("(ss)", ("org.freedesktop.portal.Inhibit", "version")),
				None, Gio.DBusCallFlags.NONE, -1, None)
			portal = Gio.DBusProxy.new_sync(
				bus, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
				None, PORTAL_NAME, PORTAL_PATH, "org.freedesktop.portal.Inhibit", None)
		except GLib.Error:
			logging.info("Inhibit portal unavailable, suspend blocking will use logind")
			return
		self.session_bus = bus
		self.portal = portal

	def acquire(self) -> None:
		with self.lock:
			if self.portal_handle is not None or self.login_lock is not None:
				return
			if self.portal is not None:
				try:
					self.portal_inhibit()
					return
				except GLib.Error:
					logging.exception("Inhibit portal request failed, falling back to logind")
					self.drop_portal()
			self.login_inhibit()

	def release(self) -> None:
		with self.lock:
			if self.portal_handle is not None:
				try:
					self.session_bus.call_sync(
						PORTAL_NAME, self.portal_handle, "org.freedesktop.portal.Request", "Close",
						None, None, Gio.DBusCallFlags.NONE, -1, None)
				except GLib.Error:
					logging.exception("Failed to release the inhibit portal request")
				self.clear_portal_request()
			# logind drops the lock once its file descriptor is closed
			if self.login_lock is not None:
				self.login_lock.close()
				self.login_lock = None

	def login_inhibit(self) -> None:
		if self.login is not None:
			self.login_lock = login_inhibit(self.login, "idle", "Audio is playing", "block")

	def portal_inhibit(self) -> None:
		self.token_count += 1
		token = f"tauon_play_{self.token_count}"
		sender = self.session_bus.get_unique_name()[1:].replace(".", "_")
		path = f"{PORTAL_PATH}/request/{sender}/{token}"

		def on_response(
			_connection: Gio.DBusConnection, _sender: str, _path: str, _iface: str, _signal: str,
			parameters: GLib.Variant,
		) -> None:
			self.on_portal_response(path, parameters.unpack()[0])

		# Subscribe before calling, so an immediate denial isn't missed
		self.portal_match = self.session_bus.signal_subscribe(
			PORTAL_NAME, "org.freedesktop.portal.Request", "Response", path, None,
			Gio.DBusSignalFlags.NONE, on_response)
		try:
			options = {"handle_token": GLib.Variant("s", token), "reason": GLib.Variant("s", "Audio is playing")}
			result = self.portal.call_sync(
				"Inhibit", GLib.Variant("(sua{sv})", ("", PORTAL_INHIBIT_SUSPEND, options)),
				Gio.DBusCallFlags.NONE, -1, None)
			self.portal_handle = result.unpack()[0]
		except GLib.Error:
			self.clear_portal_request()
			raise

	def on_portal_response(self, path: str, response: int) -> None:
		# Success needs no action, the request stays open until closed
		if response == 0:
			return
		with self.lock:
			if self.portal_handle != path:
				return
			logging.warning(f"Inhibit portal denied the request ({response}), falling back to logind")
			self.drop_portal()
			self.login_inhibit()

	def clear_portal_request(self) -> None:
		if self.portal_match is not None:
			self.session_bus.signal_unsubscribe(self.portal_match)
			self.portal_match = None
		self.portal_handle = None

	def drop_portal(self) -> None:
		self.clear_portal_request()
		self.portal = None


class Gnome:
	def __init__(self, tauon: Tauon) -> None:
		self.tauon: Tauon = tauon
		self.resume_playback: bool = False
		self.thread: threading.Thread | None = None
		self.filters: list[tuple[Gio.DBusConnection, int]] = []

	def stop(self, timeout: float = 2.0) -> None:
		"""Wait for the setup thread and stop waking the main thread for bus traffic."""
		if self.thread is not None and self.thread is not threading.current_thread():
			self.thread.join(timeout)
		for bus, filter_id in self.filters:
			bus.remove_filter(filter_id)
		self.filters.clear()

	def dispatch(self) -> None:
		"""Dispatch GLib's default main context. Main thread only.

		GIO delivers D-Bus calls and signals to this context, and the tray's
		GTK objects run on it too; GTK is only safe on the thread that
		dispatches it. SDL's tray pumps GTK from the main thread and assumes
		the context is driven there, so the main loop calls this every
		iteration instead of a second thread running GLib.MainLoop (which
		dispatched GTK off the main thread and crashed in cairo).
		"""
		context = GLib.MainContext.default()
		for _step in range(8):
			# pending() skips PyGObject's costly iteration() wrapper on idle passes
			if not context.pending():
				break
			context.iteration(False)

	def watch(self, bus: Gio.DBusConnection) -> None:
		"""Wake the main thread when a message arrives, for prompt media keys and MPRIS calls.

		The main loop idles for up to a second when nothing is playing. Filters
		run on GIO's worker thread before the message is queued for dispatch.
		"""
		def on_message(
			_connection: Gio.DBusConnection, message: Gio.DBusMessage, incoming: bool, *_args: object,
		) -> Gio.DBusMessage:
			if incoming:
				self.tauon.wake()
			return message

		self.filters.append((bus, bus.add_filter(on_message)))

	def main(self) -> None:
		"""Connect to the buses. Runs once on a thread, so slow buses don't hold up startup.

		No GLib.MainContext is pushed here, so the subscriptions and objects made
		below deliver to the default context, which the main thread dispatches.
		"""
		prefs = self.tauon.prefs
		pctl = self.tauon.pctl
		tauon = self.tauon

		play_lock = SuspendInhibitor()
		play_lock.connect_portal()

		try:
			bus = system_bus()
			self.watch(bus)
			iface = Gio.DBusProxy.new_sync(
				bus, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
				None, "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", None)

			tauon.sleep_lock = login_inhibit(iface, "sleep", "Pause music on sleep", "delay")
			tauon.shutdown_lock = login_inhibit(iface, "shutdown", "Save data to disk", "delay")
			play_lock.login = iface

			def PrepareForSleep(active: bool) -> None:
				if active and tauon.sleep_lock is not None:
					logging.info("System is suspending!")
					if pctl.playing_state == PlayingState.URL_STREAM:
						pctl.stop(block=True)
						if prefs.resume_play_wake:
							pctl.playing_state = PlayingState.URL_STREAM
							self.resume_playback = True
					elif pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM):
						tauon.pctl.pause()
						if prefs.resume_play_wake:
							self.resume_playback = True
					tauon.sleep_lock.close()
					tauon.sleep_lock = None

				elif not active and tauon.sleep_lock is None:
					tauon.sleep_lock = login_inhibit(iface, "sleep", "Pause music on sleep", "delay")
					if self.resume_playback:
						self.resume_playback = False
						if pctl.playing_state == PlayingState.URL_STREAM:
							pctl.playing_state = PlayingState.STOPPED

							def resume_radio() -> bool:
								pctl.play()
								logging.info("Resume Radio")
								return False

							# Give the network time to come back. This runs on the main
							# thread, so wait on a GLib timer rather than blocking it.
							GLib.timeout_add_seconds(4, resume_radio)
						else:
							pctl.play()

			def PrepareForShutdown(active: bool) -> None:
				if not active:
					return
				logging.info("The system is shutting down!")
				tauon.quick_close = True
				tauon.exit("System shutdown signal received")

			handlers = {"PrepareForSleep": PrepareForSleep, "PrepareForShutdown": PrepareForShutdown}

			def on_login_signal(
				_connection: Gio.DBusConnection, _sender: str, _path: str, _iface: str, signal_name: str,
				parameters: GLib.Variant,
			) -> None:
				handlers[signal_name](*parameters.unpack())

			for signal_name in handlers:
				bus.signal_subscribe(
					"org.freedesktop.login1", "org.freedesktop.login1.Manager", signal_name,
					"/org/freedesktop/login1", None, Gio.DBusSignalFlags.NONE, on_login_signal)

		except Exception:
			logging.exception("Failure to connect to login1")

		if play_lock.available:
			def update_play_lock() -> None:
				if prefs.block_suspend and pctl.playing_state in (PlayingState.PLAYING, PlayingState.URL_STREAM):
					play_lock.acquire()
				else:
					play_lock.release()

			tauon.play_lock = play_lock
			tauon.update_play_lock = update_play_lock

		try:
			self.watch(session_bus())
		except Exception:
			logging.exception("Could not watch the session bus")

		if prefs.enable_mpris:
			try:
				pctl.mpris = MPRIS("/org/mpris/MediaPlayer2", tauon)
			except Exception:
				logging.exception("MPRIS2 CONNECT FAILED")
