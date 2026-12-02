"""Watch playlist import folders and report changes once they settle."""

# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import TYPE_CHECKING

try:
	from watchdog.events import FileSystemEventHandler
	from watchdog.observers import Observer
except ImportError:
	Observer = None
	FileSystemEventHandler = object

if TYPE_CHECKING:
	from collections.abc import Callable, Collection, Iterable

	from watchdog.events import FileSystemEvent

SETTLE_SECONDS = 5.0
# How often folders that couldn't be watched are tried again
RETRY_SECONDS = 30.0
# Reading a file (playback, tag scans) raises opened and closed_no_write; those aren't changes
CHANGE_EVENTS = frozenset({"created", "deleted", "moved", "modified", "closed"})


def within(path: str, root: str) -> bool:
	return path == root or path.startswith(root.rstrip("/\\") + os.sep)


def settled_folder(root: str, changed: Iterable[str]) -> str | None:
	"""Deepest existing folder under root holding every changed folder.

	None when root is missing or empty, as an unmounted drive would look,
	so its tracks aren't dropped.
	"""
	base = os.path.normpath(root)
	try:
		with os.scandir(base) as entries:
			if not any(entries):
				return None
	except OSError:  # Missing, or not a folder
		return None
	folders = [os.path.normpath(folder) for folder in changed]
	try:
		stem = os.path.commonpath(folders) if folders else base
	except ValueError:  # Mixed drives
		stem = base
	if not within(stem, base):
		stem = base
	while stem != base and not os.path.isdir(stem):
		stem = os.path.dirname(stem)
	return root if stem == base else stem



def parent_folder(folder: str) -> str:
	"""Parent of a "/" separated folder path, "" above the top."""
	return folder.rsplit("/", 1)[0] if "/" in folder else ""


def natural_path_key(folder: str) -> tuple[tuple[int | str, ...], ...]:
	"""Natural sort key for a folder path, compared folder by folder, so "Disc 2" sorts before "Disc 10"."""
	return tuple(
		tuple(int(piece) if i % 2 else piece for i, piece in enumerate(re.split(r"([0-9]+)", part)))
		for part in folder.lower().split("/"))


def place_new_tracks(
	ids: list[int], removed: Collection[int], new: list[int],
	folder_of: Callable[[int], str], name_of: Callable[[int], str],
) -> dict[int, list[int]]:
	"""Where tracks found by a rescan go: {position in ids: tracks to insert after it}, -1 for the start.

	Removed tracks still hold their positions in ids. Each new track goes:
	- in place of a removed track with the same name, from its own folder or, when its folder is new,
	  a folder with the same parent (renamed or converted)
	- else after the last track from its folder
	- else among the tracks of its nearest parent folder that has any, before the first
	  folder sorting after it in natural path order, or after the last one
	- else at the end
	Tracks sharing a position keep natural folder order, then their order in new.
	"""
	folders = [folder_of(track_id) for track_id in ids]
	runs: list[list] = []  # [first, last, folder] for consecutive tracks from one folder
	for k, folder in enumerate(folders):
		if runs and runs[-1][2] == folder:
			runs[-1][1] = k
		else:
			runs.append([k, k, folder])
	last_in_folder = {folder: last for _first, last, folder in runs}

	# Folders holding tracks, and every folder above them
	has_tracks: set[str] = set()
	for folder in last_in_folder:
		while folder and folder not in has_tracks:
			has_tracks.add(folder)
			folder = parent_folder(folder)

	renamed: dict[tuple[str, str], int] = {}
	for k in sorted(removed):
		renamed.setdefault((parent_folder(folders[k]), name_of(ids[k])), k)

	keys: dict[str, tuple] = {}

	def key_of(folder: str) -> tuple:
		if folder not in keys:
			keys[folder] = natural_path_key(folder)
		return keys[folder]

	def scope_of(folder: str) -> str:
		"""Nearest folder, from this one up, with tracks under it; "" when there's none."""
		scope = folder
		while scope and scope not in has_tracks:
			scope = parent_folder(scope)
		return scope

	# Runs under each scope a new folder needs, gathered in one pass
	scopes = {scope_of(folder_of(t)) for t in new if folder_of(t) not in last_in_folder} - {""}
	scoped: dict[str, list[list]] = {scope: [] for scope in scopes}
	for run in runs:
		folder = run[2]
		while folder:
			if folder in scoped:
				scoped[folder].append(run)
			folder = parent_folder(folder)

	folder_anchor: dict[str, int] = {}

	def anchor_for(folder: str) -> int:
		if folder in folder_anchor:
			return folder_anchor[folder]
		if folder in last_in_folder:
			anchor = last_in_folder[folder]
		else:
			anchor = len(ids) - 1
			key = key_of(folder)
			for first, last, other in scoped.get(scope_of(folder), ()):
				if key_of(other) > key:
					anchor = first - 1
					break
				anchor = last
		folder_anchor[folder] = anchor
		return anchor

	placed: dict[int, list[tuple[tuple, int, int]]] = {}
	for seq, track_id in enumerate(new):
		folder = folder_of(track_id)
		match = (parent_folder(folder), name_of(track_id))
		anchor = renamed.get(match)
		# A folder that has other tracks keeps its own; names like "01.flac" repeat across albums
		if anchor is not None and (folders[anchor] == folder or folder not in last_in_folder):
			del renamed[match]
		else:
			anchor = anchor_for(folder)
		placed.setdefault(anchor, []).append((key_of(folder), seq, track_id))
	return {anchor: [track_id for _key, _seq, track_id in sorted(run)] for anchor, run in placed.items()}


class _Handler(FileSystemEventHandler):
	def __init__(self, watcher: FolderWatcher, root: str) -> None:
		super().__init__()
		self.watcher = watcher
		self.root = root

	def on_any_event(self, event: FileSystemEvent) -> None:
		self.watcher.note(self.root, event)


class FolderWatcher:
	"""Watch folders recursively, reporting (root, folder) pairs once a root has
	had no relevant change for `settle` seconds. `folder` is the deepest folder
	under root that holds all of the changes.

	Watches are added and removed on a background thread, since a recursive
	watch walks the whole tree.
	"""

	def __init__(
		self, is_relevant: Callable[[str], bool], wake: Callable[[], None], settle: float = SETTLE_SECONDS,
	) -> None:
		self.is_relevant = is_relevant  # File path filter
		self.wake = wake  # Called when ready has something
		self.settle = settle
		self.cond = threading.Condition()
		self.wanted: set[str] = set()
		self.dirty = False
		self.running = False
		self.thread: threading.Thread | None = None
		self.observer = None
		self.watches: dict = {}  # root -> ObservedWatch
		self.failed: dict[str, str] = {}  # root -> reason it isn't watched
		self.retry_at = 0.0
		self.pending: dict[str, tuple[float, set[str]]] = {}  # root -> (last change, changed folders)
		self.ready: list[tuple[str, str]] = []

	@property
	def available(self) -> bool:
		return Observer is not None

	def set_roots(self, roots: Iterable[str]) -> None:
		"""Watch exactly these folders."""
		if not self.available:
			return
		with self.cond:
			self.wanted = {root for root in roots if root}
			self.dirty = True
			if self.thread is None and self.wanted:
				self.running = True
				self.thread = threading.Thread(target=self.run, name="FolderWatcher", daemon=True)
				self.thread.start()
			self.cond.notify()

	def take_ready(self) -> list[tuple[str, str]]:
		with self.cond:
			ready = self.ready
			self.ready = []
		return ready

	def stop(self) -> None:
		with self.cond:
			self.running = False
			self.cond.notify()
		if self.thread is not None:
			self.thread.join(timeout=2)
		if self.observer is not None:
			try:
				self.observer.stop()
			except Exception:
				logging.exception("Failed to stop folder watcher")

	def note(self, root: str, event: FileSystemEvent) -> None:
		if event.event_type not in CHANGE_EVENTS:
			return
		paths = [event.src_path]
		if event.event_type == "moved" and event.dest_path:
			paths.append(event.dest_path)
		paths = [os.fsdecode(path) for path in paths]
		if event.is_directory:
			# Contents changing marks the folder modified; those changes arrive on their own
			if event.event_type in ("modified", "closed"):
				return
		elif not any(self.is_relevant(path) for path in paths):
			return
		with self.cond:
			if root not in self.watches:
				return
			folders = self.pending[root][1] if root in self.pending else set()
			folders.update(os.path.dirname(path) for path in paths)
			self.pending[root] = (time.monotonic(), folders)
			self.cond.notify()

	def wait_time(self, now: float) -> float | None:
		times = [last + self.settle - now for last, _folders in self.pending.values()]
		if self.watches or "missing" in self.failed.values():
			times.append(self.retry_at - now)
		return max(0.0, min(times)) if times else None

	def run(self) -> None:
		while True:
			with self.cond:
				while self.running and not self.dirty:
					now = time.monotonic()
					if any(now - last >= self.settle for last, _folders in self.pending.values()):
						break
					if (self.watches or "missing" in self.failed.values()) and now >= self.retry_at:
						break
					self.cond.wait(self.wait_time(now))
				if not self.running:
					return
				now = time.monotonic()
				wanted = set(self.wanted)
				if self.dirty:
					self.failed.clear()  # Try everything again when the folders change
				self.dirty = False
				due = [root for root, (last, _folders) in self.pending.items() if now - last >= self.settle]
				changes = [(root, self.pending.pop(root)[1]) for root in due]

			if now >= self.retry_at:
				self.retry_at = now + RETRY_SECONDS
				# Missing folders may have been mounted since
				for root in [root for root, reason in self.failed.items() if reason == "missing"]:
					del self.failed[root]
			self.apply(wanted)

			settled = []
			for root, folders in changes:
				folder = settled_folder(root, folders)
				if folder is not None:
					settled.append((root, folder))
			if settled:
				with self.cond:
					self.ready.extend(settled)
				self.wake()

	def apply(self, wanted: set[str]) -> None:
		"""Bring the watches in line with wanted. Runs on the watcher thread."""
		for root in list(self.watches):
			if root not in wanted or not os.path.isdir(root):
				self.unwatch(root)
				if root in wanted:
					self.failed[root] = "missing"
		for root in list(self.failed):
			if root not in wanted:
				del self.failed[root]
		for root in sorted(wanted):
			if root in self.watches or root in self.failed:
				continue
			if not os.path.isdir(root):
				self.failed[root] = "missing"
				continue
			try:
				if self.observer is None:
					self.observer = Observer()
					self.observer.daemon = True
					self.observer.start()
				watch = self.observer.schedule(_Handler(self, root), root, recursive=True)
			except OSError as e:
				# Such as running out of inotify watches
				logging.warning(f"Can't watch folder for changes: {root} ({e})")
				self.failed[root] = str(e)
				continue
			except Exception:
				logging.exception(f"Can't watch folder for changes: {root}")
				self.failed[root] = "error"
				continue
			with self.cond:
				self.watches[root] = watch
			logging.info(f"Watching folder for changes: {root}")

	def unwatch(self, root: str) -> None:
		with self.cond:
			watch = self.watches.pop(root, None)
			self.pending.pop(root, None)
		if watch is not None and self.observer is not None:
			try:
				self.observer.unschedule(watch)
			except Exception:
				logging.exception(f"Failed to stop watching folder: {root}")

	def watching(self, root: str) -> bool:
		return root in self.watches
