# Copyright © 2026, Tauon contributors

"""The modal, staged tag editor."""

from __future__ import annotations

import copy
import io
import logging
import os
import threading
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image

from tauon.t_modules.t_draw import QuickThumbnail
from tauon.t_modules.t_enums import TextAnchor
from tauon.t_modules.t_extra import ColourRGBA, alpha_blend, rgb_add_hls, shooter
from tauon.t_modules.t_lookup_cache import LookupCache
from tauon.t_modules.t_musicbrainz_lookup import (
	LOOKUP_LIMIT,
	LookupCancelledError,
	LookupResult,
	MusicBrainzLookup,
	MusicBrainzLookupError,
	stage_album,
)
from tauon.t_modules.t_rgscan import Measurement, ScanCancelledError, ScanError, measure_all, replaygain_entries
from tauon.t_modules.t_tagedit import (
	ARTWORK_TYPES,
	MAIN_FIELDS,
	SPLIT_FIELDS,
	VALUE_FIELDS,
	TagChanges,
	TagEditSession,
	TagEntry,
)

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Menu, Tauon, TrackClass

CONTROL_GREY = ColourRGBA(170, 170, 170, 255)


@dataclass(frozen=True)
class LookupComparison:
	before: tuple[str, str, str]
	after: tuple[str, str, str]
	matched: bool
	pending: bool = False


class TransEditBox:
	def __init__(self, tauon: Tauon) -> None:
		from tauon.t_modules.t_main import MultiLineTextBox, TextBox2, readable_text_colour  # noqa: PLC0415
		from tauon.t_modules.t_tag_textbox import TagTextBox  # noqa: PLC0415

		self.tauon = tauon
		self.gui = tauon.gui
		self.inp = tauon.inp
		self.ddt = tauon.ddt
		self.colours = tauon.colours
		self.readable_colour = readable_text_colour
		self.draw = tauon.draw
		self.coll = tauon.coll
		self.fields = tauon.fields
		self.pctl = tauon.pctl
		self.window_size = tauon.window_size
		self.show_message = tauon.show_message
		self.active = False
		self.session: TagEditSession | None = None
		self.tracks = []
		self.boxes = {field: (TagTextBox(tauon) if field in VALUE_FIELDS else TextBox2(tauon)) for field in MAIN_FIELDS}
		for box in self.boxes.values():
			box.tap_to_type = True  # title is focused on open: no on-screen keyboard until tapped
		self.auto_slashes = getattr(getattr(tauon, "prefs", None), "tag_editor_auto_slashes", True)
		for field in VALUE_FIELDS:
			self.boxes[field].auto_slash_conversion = self.auto_slashes and field in SPLIT_FIELDS
		self.loading = False
		self.load_cancel = threading.Event()
		self.load_lock = threading.Lock()
		self.load_result: tuple[TagEditSession | None, str | None] | None = None
		self.load_done = 0
		self.load_file = ""
		self.load_thread: threading.Thread | None = None
		self.original: dict[str, str | None] = {}
		self.active_field = 0
		self.main_page = 0
		self.tab = 0
		self.row_page = 0
		self.row_key: str | None = None
		self.row_value_index: int | None = None
		self.row_value_slots: dict[Path, tuple[int, bool]] | None = None
		self.row_paths: set[Path] | None = None  # files a collapsed row edits
		self.row_focus_new = False
		self.row_original = ""
		self.row_expected = ""
		self.row_box = MultiLineTextBox(tauon)
		self.row_scroll = 0
		self.new_key = TextBox2(tauon)
		self.key_active = False
		self.preview = QuickThumbnail(tauon)
		self.preview_dimensions = (0, 0)
		self.art_rect = (0, 0, 0, 0)
		self.art_count = 0
		self.art_mixed = False
		self.art_type: int | None = 3
		self.art_index: int | None = None
		self.art_menu = None
		self.write_result: tuple[int, str | None] | None = None
		self.write_pre_state = 0
		self.scope_open = False
		self.tools_menu = None
		self.presets_menu = None
		self.undo_icon = None
		self.trash_icon = None
		self.scope_scroll = 0.0
		self.scope_query = ""
		self.scope_dragging = False
		self.scope_drag_offset = 0.0
		self.wheel_pending = 0.0
		self.right_click_pending = False
		self.scope_filter = TextBox2(tauon)
		self.scope_anchor = (0, 0, 0, 0)
		self.notice = ""
		self.input_enabled = True
		self.row_values: list[str] | None = None
		self.row_is_list = False
		self.lookup_cancel = threading.Event()
		self.lookup_lock = threading.Lock()
		self.lookup_cache = LookupCache()
		self.lookup_running = False
		self.lookup_progress = ""
		self.lookup_result: tuple[LookupResult | None, str | None] | None = None
		self.lookup_results: LookupResult | None = None
		self.lookup_update: LookupResult | None = None
		self.lookup_apply_id: str | None = None
		self.lookup_error = ""
		self.lookup_open = False
		self.lookup_fraction = 0.0
		self.lookup_album = 0
		self.lookup_scroll = 0
		self.lookup_dragging = False
		self.rename_scroll = 0
		self.rename_cache: tuple[tuple, list[tuple[TrackClass, str, str]]] | None = None
		self.path_cache: tuple[int, list[Path]] | None = None
		self.rg_cancel = threading.Event()
		self.rg_lock = threading.Lock()
		self.rg_running = False
		self.rg_done = 0
		self.rg_file = ""
		self.rg_total = 0
		self.rg_result: tuple[TagEditSession, dict[Path, Measurement] | None, str | None] | None = None
		self.rg_album = True

	def activate(self, tracks: list[TrackClass] | None = None) -> None:
		"""Open the editor on the given tracks, or on the tracklist selection."""
		if self.gui.write_tag_in_progress:
			return
		self._cancel_lookup()
		self._cancel_replaygain()
		with self.load_lock:
			self.load_cancel.set()
			self.load_result = None
		self.active = False
		self.loading = False
		self.gui.box_over = False
		self.lookup_results = None
		self.lookup_error = ""
		self.lookup_open = False
		self.lookup_album = 0
		self.lookup_scroll = 0
		self.scope_open = False
		self.scope_dragging = False
		self.wheel_pending = 0.0
		self._close_tools()
		self._close_presets()
		self._close_menu(self.art_menu)
		self.art_type, self.art_index = 3, None
		self.notice = ""
		if tracks is not None:
			self.tracks = list({track.index: track for track in tracks}.values())
		else:
			positions = sorted(set(self.gui.shift_selection))
			if not positions and self.pctl.selected_ready():
				positions = [self.pctl.selected_in_playlist]
			self.tracks = list(
				{
					track.index: track
					for position in positions
					if 0 <= position < len(self.pctl.default_playlist)
					for track in [self.pctl.get_track(self.pctl.default_playlist[position])]
				}.values()
			)
		if not self.tracks:
			return
		if any(track.is_network or track.is_cue or track.is_embed_cue for track in self.tracks):
			self.show_message(_("Only local audio files without CUE subtracks can be edited."), mode="error")
			return
		self.session = None
		self.loading = True
		self.load_cancel = threading.Event()
		cancel = self.load_cancel
		paths = [track.fullpath for track in self.tracks]
		with self.load_lock:
			self.load_result = None
			self.load_done = 0
			self.load_file = ""
		self.tab = 0
		self.active_field = 0
		self.main_page = 0
		self.row_key = None
		self.row_page = 0
		self.rename_scroll = 0
		self.rename_cache = None
		self.path_cache = None
		self.new_key.clear()
		self.key_active = False
		self.active = True
		self.gui.box_over = True
		self.gui.side_drag = False
		self.gui.cursor_want = 0
		self.gui.request_frame()

		def progress(done: int, _total: int, path: Path) -> None:
			with self.load_lock:
				if cancel.is_set() or self.load_cancel is not cancel:
					raise InterruptedError
				self.load_done, self.load_file = done, path.name
			self.gui.request_frame()

		def read_tags() -> None:
			result, error = None, None
			try:
				result = TagEditSession(paths, progress=progress)
			except InterruptedError:
				return
			except Exception as failure:
				logging.exception("Could not read tags for editor")
				error = str(failure)
			with self.load_lock:
				if not cancel.is_set() and self.load_cancel is cancel:
					self.load_result = (result, error)
					self.gui.request_frame()

		self.load_thread = threading.Thread(target=read_tags, name="tauon-tag-read", daemon=True)
		self.load_thread.start()

	def _finish_loading(self) -> None:
		with self.load_lock:
			completed, self.load_result = self.load_result, None
		if completed is None:
			return
		self.session, error = completed
		self.rename_cache = self.path_cache = None
		self.loading = False
		if error is not None:
			self._close()
			self.show_message(_("Cannot open tag editor"), error, mode="error")
			return
		try:
			self._load_fields()
		except Exception as failure:
			logging.exception("Could not prepare tag editor")
			self._close()
			self.show_message(_("Cannot open tag editor"), str(failure), mode="error")

	def _loading_screen(self, x: int, y: int, width: int) -> None:
		with self.load_lock:
			done, filename = self.load_done, self.load_file
		heading = _("Reading tags… {N}/{T}").format(N=done, T=len(self.tracks))
		if self._progress_screen(
			x, y, width, heading=heading, detail=filename, fraction=done / max(1, len(self.tracks)), button=_("Close")
		):
			self._close()

	def _progress_screen(
		self, x: int, y: int, width: int, *, heading: str, detail: str, fraction: float, button: str
	) -> bool:
		"""Draw a heading, detail line and progress bar; return True when the button or Esc is pressed."""
		scale = self.gui.scale
		self.ddt.text((x, y), heading, self.input_colour, 13, max_w=width, bg=self.colours.box_background)
		self.ddt.text(
			(x, y + round(25 * scale)), detail, self.label_colour, 11, max_w=width, bg=self.colours.box_background
		)
		bar = (x, y + round(55 * scale), width, round(14 * scale))
		self._field(bar, scale, self.colours.box_thumb_background)
		inset = round(2 * scale)
		self.ddt.rect(
			(bar[0] + inset, bar[1] + inset, round((width - 2 * inset) * min(1.0, fraction)), bar[3] - 2 * inset),
			CONTROL_GREY,
		)
		if (not self.gui.message_box and self.inp.key_esc_press) or self.draw.button(
			button,
			x + width - round(84 * scale),
			self.editor_bottom - round(54 * scale),
			w=round(84 * scale),
			h=round(32 * scale),
			press=not self.gui.message_box and self.inp.mouse_click,
		):
			self.inp.key_esc_press = False
			self.inp.mouse_click = False
			return True
		return False

	def _scan(self, track: TrackClass) -> TrackClass:
		from tauon.t_modules.t_main import TrackClass  # noqa: PLC0415

		scanned = TrackClass()
		for field in ("fullpath", "filename", "parent_folder_path", "parent_folder_name", "format", "index"):
			setattr(scanned, field, getattr(track, field))
		self.tauon.tag_scan(scanned)
		if not scanned.found:
			raise ValueError(_("Could not read {file}").format(file=track.filename))
		return scanned

	def _load_fields(self) -> None:
		self.original = {field: self.session.common_main(field, False) for field in MAIN_FIELDS}
		self.effective = {field: self.session.common_main(field) for field in MAIN_FIELDS}
		self.value_lists = {field: self.session.common_values(field, main=True) for field in VALUE_FIELDS}
		for field, box in self.boxes.items():
			if field in VALUE_FIELDS:
				box.set_values(self.value_lists[field] or [])
			else:
				box.set_text(self.effective[field] or "")
		self.field_baseline = {field: box.text for field, box in self.boxes.items()}
		self._load_art()

	def _load_art(self) -> None:
		documents = [self.session.effective_document(doc) for doc in self.session.scope_documents]
		items = [doc.artwork_items() for doc in documents]
		if self.art_index is not None and (len(items) != 1 or self.art_index >= len(items[0])):
			self.art_index = None
		families = {doc.family for doc in documents}
		if (
			self.art_index is None
			and self.art_type is not None
			and (("MP4" in families and self.art_type != 3) or ("APE" in families and self.art_type not in (3, 4)))
		):
			self.art_type = 3
		art = [
			[
				item.data
				for index, item in enumerate(pictures)
				if (
					index == self.art_index
					if self.art_index is not None
					else self.art_type is None or item.picture_type == self.art_type
				)
			]
			for pictures in items
		]
		self.art_count = len(items[0])
		self.art_mixed = any(value != art[0] for value in art)
		self._preview(art[0][0] if art[0] else None)

	def select_artwork(self, picture_type: int | None, index: int | None = None) -> None:
		self._close_menu(self.art_menu)
		self.art_type, self.art_index = picture_type, index
		self._load_art()
		self.gui.request_frame()

	def open_artwork(self, x: int, y: int) -> None:
		from tauon.t_modules.t_main import Menu, MenuItem  # noqa: PLC0415

		if self.art_menu is not None and self.art_menu.active:
			self._close_menu(self.art_menu)
			return
		self.scope_open = False
		self._close_tools()
		self._close_presets()
		if self.art_menu is None:
			self.art_menu = Menu(self.tauon, 220)
		self.art_menu.items.clear()
		documents = self.session.scope_documents
		families = {doc.family for doc in documents}
		artwork = [self.session.effective_document(doc).artwork_items() for doc in documents]
		present_types = {item.picture_type for pictures in artwork for item in pictures}
		labels = (
			(3, _("Front cover")),
			(4, _("Back cover")),
			(5, _("Leaflet")),
			(6, _("Media")),
			(8, _("Artist")),
			(0, _("Other")),
		)
		for picture_type, label in labels:
			if ("MP4" in families and picture_type != 3) or ("APE" in families and picture_type not in (3, 4)):
				continue
			self.art_menu.add(
				MenuItem(
					label,
					partial(self.select_artwork, picture_type),
					check_test=lambda value=picture_type: self.art_type == value and self.art_index is None,
					check_secondary_test=lambda value=picture_type: value in present_types,
				)
			)
		if len(documents) == 1:
			for index, item in enumerate(artwork[0]):
				label = _("Image {N}: {T}").format(N=index + 1, T=_(ARTWORK_TYPES.get(item.picture_type, "Other")))
				self.art_menu.add(
					MenuItem(
						label,
						partial(self.select_artwork, item.picture_type, index),
						check_test=lambda value=index: self.art_index == value,
						check_secondary_test=lambda: True,
					)
				)
		self.art_menu.add(
			MenuItem(
				_("All images"),
				partial(self.select_artwork, None),
				check_test=lambda: self.art_type is None and self.art_index is None,
				check_secondary_test=lambda: bool(present_types),
			)
		)
		self._activate_menu(self.art_menu, x, y)

	def remove_artwork(self) -> None:
		try:
			self.session.stage_artwork(None, picture_type=self.art_type, index=self.art_index)
			self.art_index = None
			self._load_art()
			self.gui.request_frame()
		except Exception as error:
			logging.exception("Could not change embedded artwork")
			self.show_message(_("Could not change embedded artwork"), str(error), mode="error")

	def _preview(self, data: bytes | None) -> None:
		self.preview.destruct()
		self.preview_dimensions = (0, 0)
		if data:
			try:
				size = round(145 * self.gui.scale)
				self.preview.read_and_thumbnail(io.BytesIO(data), size, size)
			except Exception:
				logging.exception("Tag editor operation failed")
				self.show_message(_("Could not preview embedded artwork"), mode="warning")

	def accept_image_drop(self, target: str) -> bool:
		if not self.active:
			return False
		if (
			self.gui.write_tag_in_progress
			or self.lookup_running
			or self.lookup_open
			or self.tab != 0
			or self.loading
			or self.scope_open
			or (self.tools_menu is not None and self.tools_menu.active)
			or (self.presets_menu is not None and self.presets_menu.active)
			or (self.art_menu is not None and self.art_menu.active)
			or not self.coll(self.art_rect)
		):
			return True
		try:
			with Image.open(Path(target)) as image:
				image.load()
				output = io.BytesIO()
				image.convert("RGBA" if "A" in image.getbands() else "RGB").save(output, "PNG")
			data = output.getvalue()
			legacy_image = False
			if self.art_index is not None:
				doc = self.session.effective_document(self.session.scope_documents[0])
				legacy_image = doc.artwork_items()[self.art_index].key == "coverart"
			self.session.stage_artwork(data, picture_type=self.art_type, index=self.art_index)
			if legacy_image:
				doc = self.session.effective_document(self.session.scope_documents[0])
				self.art_index = max(
					index for index, item in enumerate(doc.artwork_items()) if item.key == "metadata_block_picture"
				)
			self._load_art()
			self.gui.request_frame()
		except Exception as error:
			logging.exception("Tag editor operation failed")
			self.show_message(_("Could not use that artwork"), str(error), mode="error")
		return True

	def _flush_fields(self) -> bool:
		if self.loading or self.session is None:
			return False
		updates = {}
		try:
			for field, box in self.boxes.items():
				if box.text == self.field_baseline[field]:
					continue
				if field in VALUE_FIELDS:
					changes = self.session.value_changes(field, box.values(), main=True)
				else:
					changes = {doc.path: TagChanges(main={field: box.text}) for doc in self.session.scope_documents}
				for path, change in changes.items():
					update = updates.setdefault(path, TagChanges())
					update.main.update(change.main)
					update.entries.update(change.entries)
			if self._row_dirty():
				value = [self.row_box.text] if self.row_box.text else []
				if self.row_is_list:
					for path, change in self.session.value_changes(
						self.row_key, value, slots=self.row_value_slots
					).items():
						if self.row_paths is None or path in self.row_paths:
							updates.setdefault(path, TagChanges()).entries.update(change.entries)
				else:
					for doc in self.session.scope_documents:
						updates.setdefault(doc.path, TagChanges()).entries[self.row_key] = self.row_box.text
			self.session.stage_tracks(updates)
			if self._row_dirty() and self.row_value_slots is not None:
				self.row_value_slots = {
					path: (index, bool(self.row_box.text)) for path, (index, _present) in self.row_value_slots.items()
				}
			self.field_baseline = {field: box.text for field, box in self.boxes.items()}
			self.effective = {field: self.session.common_main(field) for field in MAIN_FIELDS}
			self.value_lists = {field: self.session.common_values(field, main=True) for field in VALUE_FIELDS}
			self.row_expected = self.row_box.text
			return True
		except Exception as error:
			logging.exception("Invalid tag editor values")
			self.show_message(_("Invalid tag value"), str(error), mode="error")
			return False

	def _row_dirty(self) -> bool:
		return self.row_key is not None and self.row_box.text != self.row_expected

	def _select_row(self, entry: TagEntry) -> None:
		same_row = self._row_selected(entry)
		if self._row_dirty() and not same_row and self.row_key == entry.key and entry.value_match is not None:
			selected = next((row for row in self._misc_rows() if self._row_selected(row)), None)
			if (
				selected is not None
				and selected.value_match == entry.value_match
				and selected.value_occurrence < entry.value_occurrence
			):
				entry = replace(entry, value_occurrence=entry.value_occurrence - 1)
		if not self._flush_fields():
			return
		if not same_row:
			self._load_row(entry)

	def _load_row(self, entry: TagEntry) -> None:
		self.row_key = entry.key
		self.row_value_index = entry.value_index
		self.row_value_slots = None
		self.row_values = self.session.common_values(entry.key) if entry.editable else []
		self.row_is_list = entry.editable and (entry.kind in ("text", "JSON text values") or entry.lyrics)
		self.row_original = entry.value
		self.row_paths = self._collapsed_paths(entry) if self.row_is_list else None
		if self.row_is_list and self.row_paths is None and all(
			self.session.effective_document(doc).supports_multiple_values(
				self.session.effective_document(doc).portable_key(entry.key)
			)
			for doc in self.session.scope_documents
		):
			self.row_value_index = entry.value_index if entry.value_index is not None else 0
			values = []
			self.row_value_slots = {}
			for original in self.session.scope_documents:
				doc = self.session.effective_document(original)
				items = doc.text_values(doc.portable_key(entry.key)) or []
				if self.row_value_index == -1:
					index, present = len(items), False
				elif entry.value_match is not None:
					matches = [index for index, value in enumerate(items) if value == entry.value_match]
					if entry.value_occurrence >= len(matches):
						continue
					index, present = matches[entry.value_occurrence], True
				else:
					index = self.row_value_index
					present = index < len(items)
				self.row_value_slots[doc.path] = (min(index, len(items)), present)
				values.append(items[index] if present else "")
			self.row_original = values[0] if values and all(value == values[0] for value in values) else ""
			self.row_expected = "" if self.row_original == "<Multiple values>" else self.row_original
			self.row_box.set_text(self.row_expected)
			self.row_scroll = 0
			self.key_active = False
			return
		self.row_expected = (
			(self.row_values[0] if self.row_values else "")
			if self.row_is_list
			else ""
			if entry.value == "<Multiple values>"
			else entry.value
		)
		self.row_box.set_text(self.row_expected)
		self.row_scroll = 0
		self.key_active = False

	def _misc_rows(self, lyrics: bool | None = None) -> list[TagEntry]:
		rows = []
		documents = [self.session.effective_document(doc) for doc in self.session.scope_documents]
		appending = self.row_key is not None and self.row_value_index == -1 and self.row_value_slots is not None
		seen = set()
		for entry in self.session.entries(lyrics):
			# Formats spell the same tag differently; list it once
			try:
				identity = documents[0].portable_key(entry.key)
			except ValueError:
				identity = entry.key
			if identity in seen:
				continue
			seen.add(identity)
			if (
				not entry.editable
				or entry.kind not in ("text", "JSON text values")
				or any(not doc.supports_multiple_values(doc.portable_key(entry.key)) for doc in documents)
			):
				rows.append(entry)
				continue
			lists = []
			for doc in documents:
				native = doc.portable_key(entry.key)
				items = doc.text_values(native) if native in doc.tags else []
				if items is None:
					break
				if appending and entry.key == self.row_key:
					index, present = self.row_value_slots[doc.path]
					if present:
						del items[index : index + 1]
				lists.append(items)
			else:
				if appending and entry.key == self.row_key and not any(lists):
					continue
				if len({tuple(items) for items in lists if items}) > 1:
					# Files disagree: one row for the key rather than one per value
					if not (appending and entry.key == self.row_key):
						rows.append(replace(entry, value="<Multiple values>"))
					continue
				identities = {}
				for items in lists:
					counts = {}
					for value in items:
						occurrence = counts.get(value, 0)
						counts[value] = occurrence + 1
						identities[value, occurrence] = None
				for index, (value, occurrence) in enumerate(identities):
					rows.append(
						TagEntry(
							entry.key,
							value,
							entry.kind,
							lyrics=entry.lyrics,
							value_index=index,
							value_match=value,
							value_occurrence=occurrence,
						)
					)
				if not identities:
					rows.append(entry)
				continue
			rows.append(entry)
		if appending:
			is_lyric = documents[0].is_lyric_key(documents[0].portable_key(self.row_key))
			rows.append(TagEntry(self.row_key, self.row_box.text or _("New value"), lyrics=is_lyric, value_index=-1))
			rows.sort(key=lambda row: row.key)
		return rows

	def _collapsed_paths(self, entry: TagEntry) -> set[Path] | None:
		"""Files holding a key whose values differ between them, or None if the key isn't collapsed."""
		if entry.value_index is not None or entry.value_match is not None or len(self.session.scope_documents) < 2:
			return None
		holders = {}
		for original in self.session.scope_documents:
			doc = self.session.effective_document(original)
			try:
				native = doc.portable_key(entry.key)
			except ValueError:
				return None
			if native in doc.tags:
				holders[original.path] = tuple(doc.text_values(native) or ())
		return set(holders) if len(set(holders.values())) > 1 else None

	def _entry_present(self, entry: TagEntry) -> bool:
		"""Whether any file in scope still holds the entry; a staged removal leaves the row for undo."""
		for original in self.session.scope_documents:
			doc = self.session.effective_document(original)
			try:
				if doc.portable_key(entry.key) in doc.tags:
					return True
			except ValueError:
				continue
		return False

	def _delete_row(self, entry: TagEntry) -> None:
		"""Stage removal of a Misc entry in every file in scope; a value row removes just that value."""
		if not self._flush_fields():
			return
		try:
			updates = {}
			for original in self.session.scope_documents:
				doc = self.session.effective_document(original)
				native = doc.portable_key(entry.key)
				if native not in doc.tags:
					continue
				if entry.value_match is None:
					updates[original.path] = TagChanges(entries={entry.key: ""})
					continue
				values = doc.text_values(native) or []
				matches = [index for index, value in enumerate(values) if value == entry.value_match]
				if entry.value_occurrence < len(matches):
					del values[matches[entry.value_occurrence]]
					updates[original.path] = TagChanges(entries={entry.key: values})
			self.session.stage_tracks(updates)
		except Exception as error:
			logging.exception("Could not remove tag entry")
			self.show_message(_("Cannot remove tag"), str(error), mode="error")
			return
		if self.row_key == entry.key:
			self.row_key = None
		self.notice = ""
		self.gui.request_frame()

	def _add_misc_key(self, key: str) -> None:
		if not self._flush_fields():
			return
		try:
			documents = [self.session.effective_document(doc) for doc in self.session.scope_documents]
			keys = {doc.portable_key(key) for doc in documents}
			is_lyric = documents[0].is_lyric_key(documents[0].portable_key(key))
			entry = next(
				(row for row in self.session.entries(None) if row.key in keys),
				TagEntry(documents[0].portable_key(key), "", lyrics=is_lyric),
			)
			entry = replace(entry, key=documents[0].portable_key(key))
			if not entry.editable or entry.kind not in ("text", "JSON text values"):
				self._load_row(entry)
				self.notice = _("This tag has a structured value; edit it as a whole.")
			elif any(not doc.supports_multiple_values(doc.portable_key(key)) for doc in documents):
				self._load_row(entry)
				self.notice = _("This tag stores one value; use a distinct description or language for another entry.")
			else:
				self._load_row(TagEntry(entry.key, "", lyrics=is_lyric, value_index=-1))
			self.new_key.clear()
			self.row_focus_new = True
			self.gui.request_frame()
		except Exception as error:
			logging.exception("Could not add tag value")
			self.show_message(_("Cannot add tag value"), str(error), mode="error")

	def _field_edited(self, field: str) -> bool:
		box = self.boxes[field]
		if box.text == self.field_baseline[field]:
			return self.session.field_edited(field, main=True)
		if field in VALUE_FIELDS:
			values = box.values()
			return any((doc.text_values(doc.key_for(field)) or []) != values for doc in self.session.scope_documents)
		return any(doc.main_value(field) != box.text for doc in self.session.scope_documents)

	def _entry_edited(self, key: str) -> bool:
		return (self.row_key == key and self._row_dirty()) or self.session.field_edited(key)

	def _row_selected(self, entry: TagEntry) -> bool:
		if entry.key != self.row_key:
			return False
		if self.row_value_slots is None or self.row_value_index == -1 or entry.value_match is None:
			return entry.value_index == self.row_value_index
		for original in self.session.scope_documents:
			if original.path not in self.row_value_slots:
				continue
			index, present = self.row_value_slots[original.path]
			if not present:
				continue
			doc = self.session.effective_document(original)
			values = doc.text_values(doc.portable_key(entry.key)) or []
			if index < len(values):
				return entry.value_match == values[index] and entry.value_occurrence == values[:index].count(
					values[index]
				)
		return False

	def _changes_pending(self) -> bool:
		return (
			self.session.changed
			or self._row_dirty()
			or any(box.text != self.field_baseline[field] for field, box in self.boxes.items())
		)

	def _rollback_field(self, key: str, *, main: bool = False) -> None:
		self.session.rollback_field(key, main=main)
		if main:
			self.original[key] = self.session.common_main(key, False)
			self.effective[key] = self.session.common_main(key)
			self.field_baseline[key] = self.effective[key] or ""
			if key in VALUE_FIELDS:
				self.value_lists[key] = self.session.common_values(key, main=True)
				self.boxes[key].set_values(self.value_lists[key] or [])
			else:
				self.boxes[key].set_text(self.field_baseline[key])
			self.field_baseline[key] = self.boxes[key].text
		elif self.row_key == key:
			self.row_key = None
			entry = next((row for row in self._misc_rows() if row.key == key), None)
			if entry is None:
				self.row_key = None
			else:
				self._load_row(entry)
		self.notice = ""
		self.inp.mouse_click = False
		self.gui.request_frame()

	def _rollback_button(self, x: int, y: int, *, enabled: bool | None = None) -> bool:
		from tauon.t_modules.t_main import asset_loader  # noqa: PLC0415

		if self.undo_icon is None:
			self.undo_icon = asset_loader(self.tauon.bag, self.tauon.bag.loaded_asset_dc, "tag-undo.png", True)
		length = round(23 * self.gui.scale)
		colour = self.readable_colour(CONTROL_GREY, self.colours.box_background)
		hit = self.draw.button(
			"",
			x,
			y,
			w=length,
			h=length,
			font=14,
			text_colour=colour,
			press=(self.input_enabled if enabled is None else enabled) and self.inp.mouse_click,
			tooltip=_("Restore each file's original value in the current track scope."),
		)
		self.undo_icon.render(
			x + (length - self.undo_icon.w) / 2,
			y + (length - self.undo_icon.h) / 2,
			colour,
		)
		return hit

	def _edited_outline(self, rect: tuple[int, int, int, int]) -> None:
		x, y, width, height = rect
		border = max(1, round(self.gui.scale))
		for edge in (
			(x - border, y - border, width + 2 * border, border),
			(x - border, y + height, width + 2 * border, border),
			(x - border, y, border, height),
			(x + width, y, border, height),
		):
			self.ddt.rect(edge, self.colours.level_green)

	def write(self) -> None:
		if self.gui.write_tag_in_progress or self.lookup_running:
			return
		if not self._flush_fields():
			return
		if not self.session.changed:
			self.show_message(_("No tag changes to save."), mode="info")
			return
		self.gui.write_tag_in_progress = True
		self.write_result = None
		session = self.session
		self.write_pre_state = self._release_playing(session)

		def save() -> None:
			try:
				self.write_result = (session.write(), None)
			except Exception as error:
				logging.exception("Tag editor operation failed")
				self.write_result = (0, str(error))
			self.gui.request_frame()

		shooter(save)

	def _release_playing(self, session: TagEditSession) -> int:
		"""Stop playback if it holds a file about to be rewritten; Windows can't replace open files."""
		from tauon.t_modules.t_enums import PlayingState  # noqa: PLC0415

		pctl = self.pctl
		if pctl.playing_state == PlayingState.STOPPED or not 0 <= pctl.queue_step < len(pctl.track_queue):
			return 0
		track = pctl.get_track(pctl.track_queue[pctl.queue_step])
		if track.is_network or not track.fullpath:
			return 0
		try:
			playing_path = Path(track.fullpath).resolve()
		except OSError:
			return 0
		if any(doc.path == playing_path and session.pending[doc.path].changed for doc in session.documents):
			return pctl.stop(True)
		return 0

	def _finish_write(self) -> None:
		pre_state = self.write_pre_state
		self.write_pre_state = 0
		try:
			self._finish_write_result()
		finally:
			if pre_state == 1:
				self.pctl.revert()

	def _finish_write_result(self) -> None:
		count, error = self.write_result
		self.write_result = None
		self.gui.write_tag_in_progress = False
		if error is not None:
			self.show_message(_("Could not write tags"), error, mode="error")
			return
		try:
			self._refresh_database()
			selected = self.session.selected_document
			self.session = TagEditSession([track.fullpath for track in self.tracks])
			self.session.selected_document = selected
			self.rename_cache = self.path_cache = None
			self.lookup_results = None
			self.art_index = None
			self._load_fields()
			self.row_key = None
		except Exception as error:
			logging.exception("Tag editor operation failed")
			self.active = False
			self.gui.box_over = False
			self.show_message(_("Tags saved, but the library could not be refreshed"), str(error), mode="error")
			return
		self.show_message(_("{N} files rewritten").format(N=count), mode="done")

	def _refresh_database(self) -> None:
		scanned_tracks = [self._scan(track) for track in self.tracks]
		for track, scanned in zip(self.tracks, scanned_tracks, strict=True):
			star = copy.deepcopy(self.tauon.star_store.full_get(track.index))
			self.tauon.star_store.remove(track.index)
			for field in track.__slots__:
				if field not in (
					"lfm_friend_likes",
					"lfm_scrobbles",
					"skips",
					"position",
					"is_network",
					"url_key",
					"art_url_key",
					"subtrack",
					"start_time",
					"is_cue",
					"is_embed_cue",
					"subsonic_folder_id",
					"tidal_album",
					"jellyfin_album_id",
				):
					setattr(track, field, getattr(scanned, field))
			if star is not None:
				self.tauon.star_store.merge(track.index, star)
			if "rating" in self.session.pending[Path(track.fullpath).resolve()].main:
				self.tauon.star_store.set_rating(track.index, round((scanned.FMPS_Rating or 0) * 10))
			for cache in (
				self.tauon.search_string_cache,
				self.tauon.search_dia_string_cache,
				self.tauon.search_field_cache,
				self.tauon.search_dia_field_cache,
			):
				cache.pop(track.index, None)
		self.tauon.album_art_gen.clear_cache()
		self.pctl.notify_database_changed()
		self.tauon.bg_save()
		self.gui.request_tracklist_redraw()
		self.gui.album_artist_dict.clear()
		self.gui.album_year_dict.clear()

	def fix_mojibake(self) -> None:
		self._close_tools()
		if self.gui.write_tag_in_progress or self.lookup_running or not self._flush_fields():
			return
		try:
			fields, files, undetected = self.session.fix_mojibake()
			if not fields:
				self.show_message(_("No text could be repaired automatically."), mode="info")
				return
			self._load_fields()
			self.row_key = None
			self.row_page = 0
			message = _("{N} fields fixed in {F} files; review before writing tags.").format(N=fields, F=files)
			if undetected:
				message += " " + _("Encoding not detected for {N} files.").format(N=undetected)
			self.show_message(message, mode="info")
			self.gui.request_frame()
		except Exception as error:
			logging.exception("Could not fix Mojibake in tag editor")
			self.show_message(_("Could not fix Mojibake"), str(error), mode="error")

	def replaygain_scan(self) -> None:
		self._close_tools()
		if self.gui.write_tag_in_progress or self.lookup_running or self.rg_running or not self._flush_fields():
			return
		if not self.tauon.test_ffmpeg():
			return
		documents = self.session.documents
		albums = {self.session.effective_document(doc).main_value("album") for doc in documents}
		if len(albums) > 1:
			self.tauon.show_choice(
				_("These files have different album names. Analyse them as one album?"),
				_("Album gain would be measured across all {N} files in the tag editor.").format(N=len(documents)),
				[
					(_("Analyse as one album"), self._start_replaygain),
					(_("Track gain only"), partial(self._start_replaygain, album=False)),
					(_("Cancel"), None),
				],
			)
			return
		siblings = self._album_siblings() if len(documents) == 1 else 0
		if siblings:
			self._confirm_replaygain(
				_("Only one track of this album is selected. Analyse it anyway?"),
				_("{N} more tracks of “{A}” are in this folder; album gain will only reflect this track.").format(
					N=siblings, A=next(iter(albums))
				),
			)
			return
		self._start_replaygain()

	def _album_siblings(self) -> int:
		"""Count other library files in the single selected file's folder with the same album."""
		doc = self.session.documents[0]
		album = self.session.effective_document(doc).main_value("album")
		if not album:
			return 0
		siblings = set()
		for track in self.pctl.master_library.values():
			if track.album != album or track.is_network or not track.fullpath:
				continue
			try:
				path = Path(track.fullpath).resolve()
			except OSError:
				continue
			if path.parent == doc.path.parent and path != doc.path:
				siblings.add(path)
		return len(siblings)

	def _confirm_replaygain(self, question: str, detail: str) -> None:
		self.gui.message_box_confirm_callback = self._start_replaygain
		self.gui.message_box_no_callback = None
		self.gui.message_box_confirm_reference = ()
		self.show_message(question, detail, mode="confirm")

	def _start_replaygain(self, *, album: bool = True) -> None:
		if (
			not self.active
			or self.loading
			or self.session is None
			or self.rg_running
			or self.lookup_running
			or self.gui.write_tag_in_progress
		):
			return
		ffmpeg = self.tauon.get_ffmpeg()
		if ffmpeg is None:
			return
		session = self.session
		paths = [doc.path for doc in session.documents]
		cancel = threading.Event()
		with self.rg_lock:
			self.rg_cancel = cancel
			self.rg_result = None
			self.rg_done, self.rg_file, self.rg_total = 0, "", len(paths)
		self.rg_running = True
		self.rg_album = album
		self.notice = ""
		self.gui.request_frame()

		def progress(done: int, path: Path) -> None:
			with self.rg_lock:
				if self.rg_cancel is cancel:
					self.rg_done, self.rg_file = done, path.name
			self.gui.request_frame()

		def scan() -> None:
			measurements, error = None, None
			try:
				measurements = measure_all(str(ffmpeg), paths, cancel, progress)
			except ScanCancelledError:
				return
			except ScanError as failure:
				error = str(failure)
			except Exception as failure:
				logging.exception("ReplayGain analysis failed")
				error = str(failure)
			with self.rg_lock:
				if self.rg_cancel is cancel and not cancel.is_set():
					self.rg_result = (session, measurements, error)
			self.gui.request_frame()

		threading.Thread(target=scan, name="tauon-replaygain", daemon=True).start()

	def _cancel_replaygain(self) -> None:
		with self.rg_lock:
			self.rg_cancel.set()
			self.rg_result = None
		self.rg_running = False

	def _replaygain_screen(self, x: int, y: int, width: int) -> None:
		with self.rg_lock:
			done, filename, total = self.rg_done, self.rg_file, self.rg_total
		heading = _("Analysing ReplayGain… {N}/{T}").format(N=done, T=total)
		if self._progress_screen(
			x, y, width, heading=heading, detail=filename, fraction=done / max(1, total), button=_("Cancel")
		):
			self._cancel_replaygain()
			self.gui.request_frame()

	def _finish_replaygain(self) -> None:
		with self.rg_lock:
			completed, self.rg_result = self.rg_result, None
		if completed is None:
			return
		self.rg_running = False
		session, measurements, error = completed
		if session is not self.session:
			return
		if error is not None:
			self.show_message(_("Could not analyse ReplayGain"), error, mode="error")
			return
		try:
			album = list(measurements.values())
			updates = {}
			for doc in session.documents:
				entries = replaygain_entries(
					session.effective_document(doc), measurements[doc.path], album if self.rg_album else None
				)
				if entries:
					updates[doc.path] = TagChanges(entries=entries)
			session.stage_tracks(updates)
		except Exception as failure:
			logging.exception("Could not stage ReplayGain tags")
			self.show_message(_("Could not stage ReplayGain tags"), str(failure), mode="error")
			return
		self._load_fields()
		self.row_key = None
		silent = sum(1 for measurement in album if measurement.loudness is None)
		if updates and not self.rg_album:
			message = (
				_("Track ReplayGain measured for 1 file; review, then Write tags to save.")
				if len(updates) == 1
				else _("Track ReplayGain measured for {N} files; review, then Write tags to save.").format(
					N=len(updates)
				)
			)
		elif updates:
			message = (
				_("ReplayGain measured for 1 file; review, then Write tags to save.")
				if len(updates) == 1
				else _("ReplayGain measured for {N} files; review, then Write tags to save.").format(N=len(updates))
			)
		elif silent < len(album):
			message = _("ReplayGain tags are already up to date.")
		else:
			message = ""
		if silent:
			message = (message + " " + _("{N} silent files skipped.").format(N=silent)).strip()
		self.notice = message
		self.gui.request_frame()

	def _close_tools(self) -> None:
		self._close_menu(self.tools_menu)

	def _close_presets(self) -> None:
		self._close_menu(self.presets_menu)

	@staticmethod
	def _close_menu(menu: Menu | None) -> None:
		if menu is None:
			return
		from tauon.t_modules.t_main import Menu  # noqa: PLC0415

		menu.active = False
		Menu.active = any(menu.active for menu in Menu.instances)

	def open_presets(self, x: int, y: int) -> None:
		from tauon.t_modules.t_main import Menu, MenuItem  # noqa: PLC0415

		self._close_tools()
		self._close_menu(self.art_menu)
		self.scope_open = False
		if self.presets_menu is None:
			self.presets_menu = Menu(self.tauon, 180)
			for label, field in (
				(_("Unsynced lyrics"), "unsyncedlyrics"),
				(_("Synced lyrics"), "syncedlyrics"),
				(_("Comment"), "comment"),
				(_("BPM"), "bpm"),
				(_("Copyright"), "copyright"),
				(_("ISRC"), "isrc"),
				(_("Language"), "language"),
				(_("Grouping"), "grouping"),
				(_("Subtitle"), "subtitle"),
			):
				self.presets_menu.add(MenuItem(label, partial(self.add_preset, field)))
			for index, (title, fields) in enumerate(
				(
					(
						_("Credits"),
						(
							(_("Original artist"), "originalartist"),
							(_("Conductor"), "conductor"),
							(_("Remixer"), "remixer"),
							(_("Lyricist"), "lyricist"),
							(_("Encoded by"), "encodedby"),
						),
					),
					(
						_("Sort order"),
						(
							(_("Artist"), "artistsort"),
							(_("Album"), "albumsort"),
							(_("Title"), "titlesort"),
						),
					),
				)
			):
				self.presets_menu.add_sub(title, 180)
				for label, field in fields:
					self.presets_menu.add_to_sub(index, MenuItem(label, partial(self.add_preset, field)))
		self._activate_menu(self.presets_menu, x, y)

	def add_preset(self, field: str) -> None:
		self._close_presets()
		doc = self.session.effective_document(self.session.scope_documents[0])
		key = (
			doc.lyric_defaults()[field == "syncedlyrics"]
			if field in ("unsyncedlyrics", "syncedlyrics")
			else doc.key_for(field)
		)
		self._add_misc_key(key)

	def open_tools(self, x: int, y: int) -> None:
		from tauon.t_modules.t_main import Menu, MenuItem  # noqa: PLC0415

		self.scope_open = False
		self._close_presets()
		self._close_menu(self.art_menu)
		if self.tools_menu is None:
			self.tools_menu = Menu(self.tauon, 200)
			self.tools_menu.add(MenuItem(_("Upgrade ID3 tags to v2.4"), self.upgrade_id3))
			self.tools_menu.add(MenuItem(_("Fix Mojibake"), self.fix_mojibake))
			self.tools_menu.add(MenuItem(_("Analyse ReplayGain"), self.replaygain_scan))
			self.tools_menu.add(
				MenuItem(
					_("Automatically split slashes"),
					self.toggle_auto_slashes,
					check_test=lambda: self.auto_slashes,
				)
			)
		self._activate_menu(self.tools_menu, x, y)

	def toggle_auto_slashes(self) -> None:
		self.auto_slashes = not self.auto_slashes
		for field in SPLIT_FIELDS:
			box = self.boxes[field]
			box.normalize_input()
			box.auto_slash_conversion = self.auto_slashes
		if hasattr(self.tauon, "prefs"):
			self.tauon.prefs.tag_editor_auto_slashes = self.auto_slashes
		self.gui.request_frame()

	def _activate_menu(self, menu: Menu, x: int, y: int) -> None:
		if menu.active:
			self._close_menu(menu)
			return
		menu.rescale()
		menu.update_widths()
		width, height = menu.popup_size()
		x = max(0, min(x - width, self.window_size[0] - width))
		y = max(0, min(y, self.window_size[1] - height))
		menu.activate(position=[x, y])

	def upgrade_id3(self) -> None:
		if self.gui.write_tag_in_progress or self.lookup_running:
			return
		try:
			count, skipped = self.session.upgrade_id3()
			if not self._flush_fields():
				return
			self._load_fields()
			self.row_key = None
			self.notice = _("{N} ID3 files will upgrade to v2.4 on Write tags; {S} other formats kept.").format(
				N=count, S=skipped
			)
			self.gui.request_frame()
		except Exception as error:
			logging.exception("Could not upgrade ID3 tags")
			self.show_message(_("Cannot safely upgrade these tags"), str(error), mode="error")

	def select_track(self, index: int | None) -> None:
		if not self._flush_fields():
			return
		self.session.selected_document = index
		self.art_index = None
		self.scope_open = False
		self.scope_dragging = False
		self.row_key = None
		self.row_page = 0
		self._load_fields()

	def _scope_selector(self, x: int, y: int, width: int, _height: int) -> None:
		scale = self.gui.scale
		index = self.session.selected_document
		label = _("All selected files") if index is None else self.session.documents[index].path.name
		rect = (x, y, width, round(28 * scale))
		self.scope_anchor = rect
		if self.draw.dropdown(
			label, x, y, w=width, h=rect[3], font=12, align_left=True,
			expanded=self.scope_open, enabled=self.input_enabled or self.scope_open, dim=False,
			press=self.input_enabled and self.inp.mouse_click,
			text_colour=self.input_colour, text_highlight_colour=self.input_colour,
			background_colour=self.colours.box_thumb_background, border_colour=self.colours.box_text_border,
		):
			self.scope_open = not self.scope_open
			self.scope_filter.clear()
			self.scope_query = ""
			self.scope_scroll = float(index + 1) if index is not None else 0.0
			self.scope_dragging = False
			self.inp.mouse_click = False

	def _scope_popover(self, x: int, y: int, width: int, height: int) -> None:
		scale = self.gui.scale
		ax, ay, aw, ah = self.scope_anchor
		pw = min(width - round(32 * scale), max(aw, round(340 * scale)))
		px = min(ax, x + width - pw - round(16 * scale))
		py = ay + ah + round(4 * scale)
		ph = min(round(330 * scale), y + height - round(8 * scale) - py)
		rect = (px, py, pw, ph)
		if self.inp.mouse_click and not self.coll(rect):
			self.scope_open = False
			self.scope_dragging = False
			self.inp.mouse_click = False
			return
		self._box(rect, scale)
		self.ddt.text(
			(px + round(12 * scale), py + round(8 * scale)),
			_("Choose tracks"),
			self.title_colour,
			12,
			bg=self.colours.box_background,
		)
		filter_rect = (px + round(9 * scale), py + round(29 * scale), pw - round(18 * scale), round(23 * scale))
		self._field(filter_rect, scale, self.colours.box_thumb_background)
		filter_background = alpha_blend(self.colours.box_thumb_background, self.colours.box_background)
		filter_mid = filter_rect[1] + filter_rect[3] / 2
		if not self.scope_filter.text:
			self.ddt.text(
				(px + round(16 * scale), filter_mid),
				_("Filter by filename or title"),
				self.label_colour,
				11,
				max_w=pw - round(32 * scale),
				bg=filter_background,
				anchor=TextAnchor.MIDDLE,
			)
		previous_background = self.ddt.text_background_colour
		self.ddt.text_background_colour = filter_background
		try:
			self.scope_filter.draw(
				px + round(12 * scale),
				filter_mid,
				self.input_colour,
				active=True,
				width=pw - round(24 * scale),
				anchor=TextAnchor.MIDDLE,
			)
		finally:
			self.ddt.text_background_colour = previous_background
		query = self.scope_filter.text.casefold()
		if query != self.scope_query:
			self.scope_scroll = 0.0
			self.scope_query = query
			self.scope_dragging = False
		options = [(None, _("All selected files"), _("Apply edits to the full selection"))]
		for index, original in enumerate(self.session.documents):
			doc = self.session.effective_document(original)
			title = doc.main_value("title")
			if query in doc.path.name.casefold() or query in title.casefold():
				options.append((index, doc.path.name, title or str(doc.path.parent)))
		list_y = py + round(57 * scale)
		list_height = max(1, ph - round(63 * scale))
		row_height = min(round(44 * scale), list_height)
		visible = max(1, list_height // row_height)
		maximum = max(0, len(options) - visible)
		wheel = getattr(self.inp, "mouse_wheel", 0)
		if wheel and self.coll(rect):
			self.scope_scroll -= wheel * 3
			self.inp.mouse_wheel = 0
			self.gui.request_frame()
		self.scope_scroll = max(0.0, min(maximum, self.scope_scroll))
		row_width = pw - round(10 * scale)
		if maximum:
			track = (px + pw - round(14 * scale), list_y, round(9 * scale), visible * row_height)
			thumb_height = min(track[3], max(round(20 * scale), round(track[3] * visible / len(options))))
			travel = track[3] - thumb_height
			thumb_y = list_y + round(travel * self.scope_scroll / maximum)
			grabbed = self.inp.mouse_click and self.coll(track)
			if grabbed:
				self.scope_dragging = True
				pointer_y = self.inp.mouse_position[1]
				self.scope_drag_offset = (
					pointer_y - thumb_y if thumb_y <= pointer_y < thumb_y + thumb_height else thumb_height / 2
				)
				self.inp.mouse_click = False
			if self.scope_dragging:
				if grabbed or getattr(self.inp, "mouse_down", False):
					ratio = (self.inp.mouse_position[1] - list_y - self.scope_drag_offset) / max(1, travel)
					self.scope_scroll = max(0.0, min(1.0, ratio)) * maximum
					self.gui.request_frame()
				else:
					self.scope_dragging = False
			self.fields.add(track)
			self.ddt.rect(track, self.colours.box_thumb_background)
			self.ddt.rect(
				(
					track[0] + round(2 * scale),
					list_y + round(travel * self.scope_scroll / maximum),
					round(5 * scale),
					thumb_height,
				),
				self.label_colour,
			)
			row_width -= round(15 * scale)
		else:
			self.scope_dragging = False
		ry = list_y
		start = int(self.scope_scroll)
		for position, name, subtitle in options[start : start + visible]:
			row = (px + round(5 * scale), ry, row_width, row_height - round(scale))
			self.fields.add(row)
			background = self.colours.box_background
			if self.coll(row) or position == self.session.selected_document:
				self.ddt.rect(row, self.colours.box_button_background_highlight)
				background = alpha_blend(self.colours.box_button_background_highlight, background)
			self.ddt.text(
				(px + round(12 * scale), ry + round(3 * scale)),
				"✓" if position == self.session.selected_document else "",
				self.input_colour,
				12,
				bg=background,
			)
			self.ddt.text(
				(px + round(35 * scale), ry + round(3 * scale)),
				name,
				self.input_colour,
				12,
				max_w=row_width - round(55 * scale),
				bg=background,
			)
			self.ddt.text(
				(px + round(35 * scale), ry + round(23 * scale)),
				subtitle,
				self.label_colour,
				11,
				max_w=row_width - round(38 * scale),
				bg=background,
			)
			if position is not None and self.session.pending[self.session.documents[position].path].changed:
				self.ddt.text(
					(row[0] + row_width - round(15 * scale), ry + round(4 * scale)),
					"•",
					self.colours.level_green,
					12,
					bg=background,
				)
			if self.inp.mouse_click and self.coll(row):
				self.select_track(position)
				self.inp.mouse_click = False
				return
			ry += row_height
		self.inp.mouse_click = False

	def _cancel_lookup(self) -> None:
		with self.lookup_lock:
			self.lookup_cancel.set()
			self.lookup_running = False
			self.lookup_result = None
			self.lookup_update = None
			self.lookup_apply_id = None

	def start_lookup(self, more: bool = False, *, preview: str | None = None, apply_after: bool = False) -> None:
		if self.lookup_running or self.gui.write_tag_in_progress or not self._flush_fields():
			return
		prefs = getattr(self.tauon, "prefs", None)
		self.lookup_cancel = threading.Event()
		cancel = self.lookup_cancel
		self.lookup_open = True
		self.lookup_running = True
		self.lookup_fraction = 0.0
		self.lookup_dragging = False
		self.scope_open = False
		self._close_tools()
		self._close_presets()
		self.lookup_progress = (
			_("Loading album tracks…")
			if preview is not None
			else (_("Loading more editions…") if more else _("Starting fingerprint scan…"))
		)
		self.lookup_result = None
		self.lookup_update = None
		self.lookup_apply_id = preview if apply_after else None
		self.lookup_error = ""
		if not more and preview is None:
			self.lookup_results = None
			self.lookup_scroll = 0
		documents = list(self.session.documents)
		previous = self.lookup_results if more or preview is not None else None
		api_key = getattr(prefs, "acoustid_api_key", "")
		ffmpeg = self.tauon.get_ffmpeg()
		library_dirs = [self.tauon.install_directory, self.tauon.user_directory]

		def progress(message: str) -> None:
			if not cancel.is_set() and self.lookup_cancel is cancel:
				self.lookup_progress = message
				self.gui.request_frame()

		def fraction(value: float) -> None:
			if not cancel.is_set() and self.lookup_cancel is cancel:
				self.lookup_fraction = max(self.lookup_fraction, value)
				self.gui.request_frame()

		def results_ready(result: LookupResult) -> None:
			with self.lookup_lock:
				if not cancel.is_set() and self.lookup_cancel is cancel:
					self.lookup_update = result
					self.gui.request_frame()

		def lookup() -> None:
			result, error = None, None
			try:
				client = MusicBrainzLookup(
					api_key,
					"",
					getattr(self.tauon, "n_version", "unknown"),
					cancel,
					progress,
					ffmpeg=ffmpeg,
					library_dirs=library_dirs,
					cache=self.lookup_cache,
					progress_fraction=fraction,
					results_ready=results_ready,
					decode_audio=previous is None,
				)
				if preview is not None and previous is not None:
					result = client.load_preview(previous, preview)
				elif previous is not None:
					result = client.load_more(previous)
				else:
					result = client.run(documents)
			except LookupCancelledError:
				return
			except MusicBrainzLookupError as failure:
				error = str(failure)
			except Exception:
				logging.exception("MusicBrainz lookup failed")
				error = _("Unexpected lookup failure; check the application log.")
			with self.lookup_lock:
				if not cancel.is_set() and self.lookup_cancel is cancel:
					self.lookup_result = (result, error)
					self.gui.request_frame()

		shooter(lookup)

	def apply_lookup(self) -> None:
		if not self.lookup_results or not self.lookup_results.albums or not self._flush_fields():
			return
		try:
			album = self.lookup_results.albums[self.lookup_album]
			if not album.preview_loaded:
				if self.lookup_running:
					return
				self.start_lookup(preview=album.id, apply_after=True)
				return
			if not album.matches:
				self.show_message(
					_("Could not apply this album"), _("No selected files match this edition."), mode="error"
				)
				return
			if self.lookup_running:
				self._cancel_lookup()
			count = stage_album(self.session, album)
			self.session.selected_document = None
			self._load_fields()
			self.tab = 0
			self.row_key = None
			self.lookup_open = False
			self.notice = _("{N} matched files loaded into the editor.").format(N=count)
		except Exception as error:
			logging.exception("Could not stage MusicBrainz tags")
			self.show_message(_("Could not apply this album"), str(error), mode="error")

	def _close_lookup(self) -> None:
		self._cancel_lookup()
		self.lookup_open = False
		self.lookup_dragging = False

	def _lookup_comparisons(self) -> list[LookupComparison]:
		results = self.lookup_results
		album = results.albums[self.lookup_album] if results and results.albums else None
		errors = {source.path: source.error for source in results.files} if results else {}
		rows = []
		for original in self.session.documents:
			doc = self.session.effective_document(original)
			number = doc.main_value("tracknumber").split("/", 1)[0]
			disc = doc.main_value("discnumber").split("/", 1)[0]
			if disc.isdigit() and int(disc) > 1 and number:
				number = disc + "." + number.zfill(2)
			before = (number or "—", doc.main_value("artist"), doc.main_value("title") or _("Untitled"))
			if album is not None and album.preview_loaded and doc.path in album.matches:
				track = album.tracks[album.matches[doc.path]]
				number = f"{track.disc}.{track.number:02d}" if album.discs > 1 else f"{track.number:02d}"
				rows.append(LookupComparison(before, (number, track.credit, track.title), True))
			else:
				reason = errors.get(doc.path, "")
				pending = not reason and (
					(album is None and self.lookup_running)
					or (album is not None and not album.preview_loaded and not album.preview_error)
				)
				if not reason and album is not None:
					reason = album.preview_error or album.unmatched.get(doc.path, "")
				message = _("Loading tracks…") if pending else _("Unmatched") + (" · " + reason if reason else "")
				rows.append(LookupComparison(before, ("—", "", message), False, pending))
		return rows

	def _lookup_popover(self, x: int, y: int, width: int, height: int) -> None:
		scale = self.gui.scale
		pw, ph = min(round(720 * scale), width - round(16 * scale)), min(round(520 * scale), height - round(16 * scale))
		px, py = x + (width - pw) // 2, y + (height - ph) // 2
		if self.inp.mouse_click and not self.coll((px, py, pw, ph)):
			self.inp.mouse_click = False
			self._close_lookup()
			return
		self.ddt.rect((x, y, width, height), ColourRGBA(0, 0, 0, 115))
		self._box((px, py, pw, ph), scale)
		pad = round(14 * scale)
		self.ddt.text(
			(px + pad, py + round(12 * scale)),
			_("MusicBrainz Scan"),
			self.title_colour,
			14,
			max_w=pw - 2 * pad,
			bg=self.colours.box_background,
		)
		self.ddt.text(
			(px + pad, py + round(33 * scale)),
			_("{N} selected file(s)").format(N=len(self.session.documents)),
			self.label_colour,
			11,
			bg=self.colours.box_background,
		)
		footer_y = py + ph - round(40 * scale)
		results = self.lookup_results
		status = self.lookup_error or (
			self.lookup_progress if self.lookup_running else _("Select an album to compare tags.")
		)
		if results and results.warnings and not self.lookup_running and not self.lookup_error:
			status = results.warnings[0]
		self.ddt.text(
			(px + pad, py + round(49 * scale)),
			status,
			self.label_colour,
			11,
			max_w=pw - 2 * pad - round(46 * scale),
			bg=self.colours.box_background,
		)
		if self.lookup_running:
			bar = (px + pad, py + round(68 * scale), pw - 2 * pad, round(12 * scale))
			self._field(bar, scale, self.colours.box_thumb_background)
			fraction = max(0.0, min(1.0, self.lookup_fraction))
			inset = max(1, round(2 * scale))
			self.ddt.rect(
				(bar[0] + inset, bar[1] + inset, round((bar[2] - 2 * inset) * fraction), bar[3] - 2 * inset),
				self.colours.level_green,
			)
			self.ddt.text(
				(px + pw - pad - round(42 * scale), py + round(49 * scale)),
				f"{round(fraction * 100)}%",
				self.label_colour,
				11,
				bg=self.colours.box_background,
			)
		content_y = py + round(88 * scale)
		albums = results.albums[:LOOKUP_LIMIT] if results else []
		row_height = min(
			round(28 * scale), max(round(18 * scale), (footer_y - content_y - round(70 * scale)) // max(1, len(albums)))
		)
		if albums:
			self._lookup_albums(px + pad, content_y, pw - 2 * pad, row_height)
			content_y += len(albums) * row_height
		elif not self.lookup_running:
			self.ddt.text(
				(px + pad, content_y),
				self.lookup_error or _("No matching album editions found."),
				self.label_colour,
				11,
				max_w=pw - 2 * pad,
				bg=self.colours.box_background,
			)
			content_y += round(22 * scale)
		content_y += round(8 * scale)
		self._lookup_table(px + pad, content_y, pw - 2 * pad, footer_y - content_y - round(8 * scale))
		album = albums[self.lookup_album] if albums else None
		if (
			album
			and not album.preview_loaded
			and album.preview_error
			and not self.lookup_running
			and self.draw.button(_("Retry tracks"), px + pad, footer_y, w=round(110 * scale), h=round(28 * scale))
		):
			self.start_lookup(preview=album.id)
		if (
			album
			and album.preview_loaded
			and album.matches
			and self.draw.button(
				_("Use this album"), px + pw - round(212 * scale), footer_y, w=round(120 * scale), h=round(28 * scale)
			)
		):
			self.apply_lookup()
		if self.draw.button(
			_("Cancel") if self.lookup_running else _("Close"),
			px + pw - round(82 * scale),
			footer_y,
			w=round(68 * scale),
			h=round(28 * scale),
		):
			self._close_lookup()

	def _lookup_albums(self, x: int, y: int, width: int, row_height: int) -> None:
		results = self.lookup_results
		if results is None:
			return
		scale = self.gui.scale
		for index, album in enumerate(results.albums[:LOOKUP_LIMIT]):
			ry = y + index * row_height
			rect = (x, ry, width, row_height)
			self.fields.add(rect)
			background = self.colours.box_background
			if index == self.lookup_album or self.coll(rect):
				self.ddt.rect(rect, self.colours.box_button_background_highlight)
				background = alpha_blend(self.colours.box_button_background_highlight, background)
			if index == self.lookup_album:
				self.ddt.rect(
					(x, ry + round(2 * scale), round(3 * scale), row_height - round(4 * scale)),
					self.colours.level_green,
				)
			if self.inp.mouse_click and self.coll(rect):
				if self.lookup_album != index:
					self.lookup_scroll = 0
					self.lookup_dragging = False
				self.lookup_album = index
				self.inp.mouse_click = False
				self.gui.request_frame()
			matched = len(album.matches) if album.preview_loaded else album.supported_files
			counts = (
				_("{N}/{T} matched").format(N=matched, T=len(results.files))
				if album.preview_loaded
				else (_("Could not load tracks") if album.preview_error else _("Loading tracks…"))
			)
			details = " · ".join(
				value for value in (counts, album.date, album.country, album.format, album.disambiguation) if value
			)
			self.ddt.text(
				(x + round(8 * scale), ry + round(2 * scale)),
				album.title + (" · " + album.credit if album.credit else ""),
				self.input_colour,
				11,
				max_w=width * 0.6 - round(12 * scale),
				bg=background,
			)
			self.ddt.text(
				(x + width * 0.6, ry + round(2 * scale)),
				details,
				self.label_colour,
				11,
				max_w=width * 0.4 - round(4 * scale),
				bg=background,
			)

	def _lookup_table(self, x: int, y: int, width: int, height: int) -> None:
		scale = self.gui.scale
		header_height, row_height = round(32 * scale), round(22 * scale)
		arrow_width = round(24 * scale)
		rows = self._lookup_comparisons()
		y_rows = y + header_height
		body_height = max(row_height, height - header_height)
		visible = max(1, body_height // row_height)
		maximum = max(0, len(rows) - visible)
		area = (x, y_rows, width, visible * row_height)
		self.fields.add(area)
		wheel = getattr(self.inp, "mouse_wheel", 0)
		if wheel and self.coll(area):
			self.lookup_scroll -= round(wheel * 3)
			self.inp.mouse_wheel = 0
		self.lookup_scroll = max(0, min(maximum, self.lookup_scroll))
		if maximum:
			track = (x + width - round(8 * scale), y_rows, round(8 * scale), visible * row_height)
			self.fields.add(track)
			thumb_height = min(track[3], max(round(20 * scale), round(track[3] * visible / len(rows))))
			travel = track[3] - thumb_height
			if self.inp.mouse_click and self.coll(track):
				self.lookup_dragging = True
				self.inp.mouse_click = False
			if self.lookup_dragging:
				if getattr(self.inp, "mouse_down", False):
					ratio = (self.inp.mouse_position[1] - y_rows - thumb_height / 2) / max(1, travel)
					self.lookup_scroll = round(max(0, min(1, ratio)) * maximum)
					self.gui.request_frame()
				else:
					self.lookup_dragging = False
			self.ddt.rect(track, self.colours.box_thumb_background)
			self.ddt.rect(
				(
					track[0] + round(2 * scale),
					y_rows + round(travel * self.lookup_scroll / maximum),
					round(4 * scale),
					thumb_height,
				),
				self.label_colour,
			)
			width -= round(16 * scale)
		half = (width - arrow_width) // 2
		number_width = min(round(36 * scale), round(half * 0.17))
		artist_width = round((half - number_width) * 0.38)
		columns = (0, number_width, number_width + artist_width)
		widths = (number_width, artist_width, half - number_width - artist_width)
		for side, label in ((x, _("Before")), (x + half + arrow_width, _("After"))):
			self.ddt.text(
				(side + round(3 * scale), y), label, self.label_colour, 11, max_w=half, bg=self.colours.box_background
			)
			for offset, cell_width, heading in zip(columns, widths, ("#", _("Artist"), _("Title")), strict=True):
				self.ddt.text(
					(side + offset + round(3 * scale), y + round(16 * scale)),
					heading,
					self.label_colour,
					10,
					max_w=cell_width - round(6 * scale),
					bg=self.colours.box_background,
				)
		self.ddt.rect((x, y_rows - round(scale), width, max(1, round(scale))), self.colours.box_text_border)
		for index, row in enumerate(rows[self.lookup_scroll : self.lookup_scroll + visible]):
			ry = y_rows + index * row_height
			background = self.colours.box_background
			if index % 2 == 0:
				self.ddt.rect((x, ry, width, row_height), self.colours.box_button_background_highlight)
				background = alpha_blend(self.colours.box_button_background_highlight, background)
			colour = (
				self.input_colour
				if row.matched
				else (
					self.label_colour
					if row.pending
					else self.readable_colour(ColourRGBA(235, 169, 80, 255), self.colours.box_background)
				)
			)
			self.ddt.text(
				(x + half + round(4 * scale), ry + round(2 * scale)),
				"→" if row.matched else "—",
				colour,
				11,
				max_w=arrow_width - round(4 * scale),
				bg=background,
			)
			for side, values in ((x, row.before), (x + half + arrow_width, row.after)):
				for offset, cell_width, value in zip(columns, widths, values, strict=True):
					self.ddt.text(
						(side + offset + round(3 * scale), ry + round(2 * scale)),
						value.replace("\n", " / "),
						self.input_colour if side == x else colour,
						11,
						max_w=cell_width - round(6 * scale),
						bg=background,
					)

	def _input(self, field: str, label: str, x: int, y: int, width: int) -> None:
		scale = self.gui.scale
		index = MAIN_FIELDS.index(field)
		box = self.boxes[field]
		self.ddt.text((x, y), label, self.label_colour, 11, max_w=width, bg=self.colours.box_background)
		y += round(16 * scale)
		rect = (x, y, width, round(23 * scale))
		self.fields.add(rect)
		self._field(rect, scale)
		control_width = 0
		if self._field_edited(field):
			control_width += round(25 * scale)
			if self._rollback_button(x + width - round((49 if field in SPLIT_FIELDS else 23) * scale), y):
				self._rollback_field(field, main=True)
		if field in SPLIT_FIELDS:
			control_width += round(24 * scale)
			if self.draw.button(
				"/",
				x + width - round(24 * scale),
				y + round(2 * scale),
				w=round(21 * scale),
				h=round(19 * scale),
				font=14,
				text_y_offset=1,
				text_colour=self.readable_colour(CONTROL_GREY, self.colours.box_background),
				press=self.input_enabled and self.inp.mouse_click,
				tooltip=_("Insert a separator to add another value to this tag."),
			):
				self.active_field = index
				box.insert_separator()
				self.inp.mouse_click = False
				self.gui.request_frame()
		if self.input_enabled and self.inp.mouse_click and self.coll((x, y, width - control_width, rect[3])):
			self.active_field = index
		box.draw(
			x + round(4 * scale),
			rect[1] + rect[3] / 2,
			self.input_colour,
			active=self.input_enabled and self.active_field == index,
			width=width - round(8 * scale) - control_width,
			anchor=TextAnchor.MIDDLE,
		)
		mixed = self.value_lists[field] is None if field in VALUE_FIELDS else self.effective[field] is None
		if not box.text and mixed:
			self.ddt.text(
				(x + round(5 * scale), rect[1] + rect[3] / 2),
				_("Different values"),
				self.label_colour,
				12,
				max_w=width - round(10 * scale) - control_width,
				bg=self.colours.box_background,
				anchor=TextAnchor.MIDDLE,
			)
		if self._field_edited(field):
			self._edited_outline(rect)

	def _main(self, x: int, y: int, width: int, height: int) -> None:
		scale = self.gui.scale
		art_width = round(185 * scale)
		left_width = width - art_width - round(16 * scale)
		labels = (
			_("Track title"),
			_("Album"),
			_("Artist"),
			_("Album artist"),
			_("Year / date"),
			_("Original year / date"),
			_("Track number / total"),
			_("Disc number / total"),
			_("Genre"),
			_("Label"),
			_("Composer"),
		)
		groups = ((0,), (1,), (2,), (3,), (4, 5), (6, 7), (8,), (9, 10))
		if self.input_enabled and self.inp.key_tab_press:
			direction = -1 if self.inp.key_shift_down or self.inp.key_shiftr_down else 1
			self.active_field = (self.active_field + direction) % len(labels)
			self.inp.key_tab_press = False
			self.main_page = next(index for index, group in enumerate(groups) if self.active_field in group)
		row_height = round(42 * scale)
		rows_per_page = max(1, min(len(groups), (height - round(40 * scale)) // row_height))
		if rows_per_page < len(groups):
			rows_per_page = max(1, (height - round(64 * scale)) // row_height)
		self.main_page = min(self.main_page, len(groups) - rows_per_page)
		field_y = y
		if rows_per_page < len(groups):
			if self.draw.button("↑", x + left_width - round(55 * scale), field_y):
				self.main_page = max(0, self.main_page - rows_per_page)
			if self.draw.button("↓", x + left_width - round(25 * scale), field_y):
				self.main_page = min(len(groups) - rows_per_page, self.main_page + rows_per_page)
			field_y += round(25 * scale)
		for row, indices in enumerate(groups[self.main_page : self.main_page + rows_per_page]):
			for column, index in enumerate(indices):
				field_width = left_width if len(indices) == 1 else left_width // 2 - round(5 * scale)
				self._input(
					MAIN_FIELDS[index],
					labels[index],
					x + column * left_width // 2,
					field_y + row * row_height,
					field_width,
				)
		ry = field_y + rows_per_page * row_height + round(5 * scale)
		self.ddt.text((x, ry), _("Track rating"), self.label_colour, 11, bg=self.colours.box_background)
		value = self.boxes["rating"].text
		score = int(value or "0")
		self.tauon.draw_rating_widget(
			x + round(78 * scale),
			ry + round(5 * scale),
			self.tracks[0],
			allow_input=self.input_enabled,
			rating=score,
			on_change=lambda rating: self.boxes["rating"].set_text(str(rating)),
		)
		self.ddt.text(
			(x + round(165 * scale), ry + round(3 * scale)),
			_("Mixed") if self.effective["rating"] is None and not value else f"{score}/10",
			self.label_colour,
			11,
			bg=self.colours.box_background,
		)
		if self._field_edited("rating"):
			self._edited_outline((x, ry, left_width, round(24 * scale)))
			if self._rollback_button(x + left_width - round(23 * scale), ry):
				self._rollback_field("rating", main=True)
		ax = x + left_width + round(16 * scale)
		self.ddt.text((ax, y), _("Embedded album art"), self.label_colour, 11, bg=self.colours.box_background)
		target_label = (
			_("Image {N}").format(N=self.art_index + 1)
			if self.art_index is not None
			else _("All images")
			if self.art_type is None
			else _(ARTWORK_TYPES.get(self.art_type, "Other"))
		)
		art_open = self.art_menu is not None and self.art_menu.active
		if self.draw.dropdown(
			target_label,
			ax,
			y + round(19 * scale),
			w=art_width,
			h=round(23 * scale),
			expanded=art_open,
			enabled=self.input_enabled or art_open, dim=False,
			press=self.input_enabled and self.inp.mouse_click,
		):
			self.open_artwork(ax + art_width, y + round(44 * scale))
			self.inp.mouse_click = False
		art_height = max(round(30 * scale), min(round(160 * scale), height - round(140 * scale)))
		self.art_rect = (ax, y + round(48 * scale), art_width, art_height)
		self.fields.add(self.art_rect)
		background = (
			self.colours.box_button_background_highlight
			if self.gui.ext_drop_mode and self.coll(self.art_rect)
			else self.colours.box_thumb_background
		)
		self.ddt.bordered_rect(self.art_rect, background, self.colours.box_text_border, max(1, round(scale)))
		if self.preview.alive:
			if self.preview.texture is None:
				self.preview.prime()
				self.preview_dimensions = (self.preview.rect.w, self.preview.rect.h)
			source_w, source_h = self.preview_dimensions
			ratio = min((art_width - 8 * scale) / source_w, (art_height - 8 * scale) / source_h, 1)
			self.preview.rect.w, self.preview.rect.h = round(source_w * ratio), round(source_h * ratio)
			self.preview.draw(
				ax + (art_width - self.preview.rect.w) / 2,
				self.art_rect[1] + (self.art_rect[3] - self.preview.rect.h) / 2,
			)
		else:
			self.ddt.text(
				(ax + art_width / 2, self.art_rect[1] + art_height / 2 - 7 * scale, 2),
				_("No embedded art"),
				self.label_colour,
				11,
				bg=alpha_blend(background, self.colours.box_background),
			)
		for offset, text in enumerate(
			(
				_("Drop an image to replace art"),
				_("Mixed artwork; first file shown")
				if self.art_mixed
				else _("{N} embedded image(s)").format(N=self.art_count),
			)
		):
			if height < round(150 * scale):
				break
			self.ddt.text(
				(ax, self.art_rect[1] + art_height + round((5 + offset * 18) * scale)),
				text,
				self.label_colour,
				11,
				max_w=art_width,
				bg=self.colours.box_background,
			)
		art_button_y = self.art_rect[1] + art_height + round((44 if height >= round(150 * scale) else 5) * scale)
		if self.draw.button(
			_("Remove all art") if self.art_type is None and self.art_index is None else _("Remove image"),
			ax,
			art_button_y,
			w=art_width - round(27 * scale),
			h=round(23 * scale),
			tooltip=_("Change the selected image or the first image of the selected type in each active file."),
		):
			self.remove_artwork()
		if self.session.art_changed and art_button_y + round(29 * scale) < self.editor_bottom - round(65 * scale):
			self.ddt.text(
				(ax, art_button_y + round(29 * scale)),
				_("Artwork changed"),
				self.colours.level_green,
				11,
				bg=self.colours.box_background,
			)
		if self.session.art_changed:
			self._edited_outline(self.art_rect)
			if self._rollback_button(ax + art_width - round(23 * scale), art_button_y):
				self.session.art_changed = False
				self.session.art_data = None
				self.art_index = None
				self._load_art()
				self.inp.mouse_click = False

	def _table(self, x: int, y: int, width: int, height: int) -> None:
		scale = self.gui.scale
		rows = self._misc_rows()
		compact = height < round(180 * scale)
		reserved_height = 100 if compact else 220
		page_size = max(1, min(6, int(height / scale - reserved_height) // 24))
		if len(rows) > page_size:
			page_size = max(1, min(6, int(height / scale - reserved_height - 26) // 24))
		pages = max(1, (len(rows) + page_size - 1) // page_size)
		if self.row_focus_new:
			self.row_page = next(
				(index // page_size for index, entry in enumerate(rows) if self._row_selected(entry)),
				self.row_page,
			)
			self.row_focus_new = False
		self.row_page = min(self.row_page, pages - 1)
		self.ddt.text((x, y), _("Native key"), self.label_colour, 11, bg=self.colours.box_background)
		self.ddt.text((x + width * 0.45, y), _("Value / type"), self.label_colour, 11, bg=self.colours.box_background)
		y += round((18 if compact else 20) * scale)
		list_y = y
		row_height = round((22 if compact else 24) * scale)
		button_height = round((21 if compact else 23) * scale)
		trash_width = round(24 * scale)
		for entry in rows[self.row_page * page_size : (self.row_page + 1) * page_size]:
			rect = (x, y, width, row_height - round(scale))
			self.fields.add(rect)
			trash_rect = (x + width - trash_width, y, trash_width, rect[3])
			deletable = entry.editable and entry.value_index != -1 and self._entry_present(entry)
			background = self.colours.box_background
			if self._row_selected(entry):
				self.ddt.rect(rect, self.colours.box_button_background_highlight)
				background = alpha_blend(self.colours.box_button_background_highlight, background)
			self.ddt.text(
				(x + round(3 * scale), y + round(2 * scale)),
				("✓ " if self._entry_edited(entry.key) else "") + entry.key,
				self.input_colour,
				11,
				max_w=width * 0.43,
				bg=background,
			)
			self.ddt.text(
				(x + width * 0.45, y + round(2 * scale)),
				entry.value.replace("\n", " / ") if entry.editable else entry.kind,
				self.label_colour,
				11,
				max_w=width * 0.55 - trash_width,
				bg=background,
			)
			if deletable:
				self._trash_icon(trash_rect, background)
			if self._entry_edited(entry.key):
				self._edited_outline(rect)
			if deletable and self.inp.mouse_click and self.coll(trash_rect):
				self.inp.mouse_click = False
				self._delete_row(entry)
			if self.inp.mouse_click and self.coll(rect):
				self._select_row(entry)
				self.inp.mouse_click = False
			y += row_height
		if pages > 1:
			y = list_y + page_size * row_height
			if self.draw.button("<", x + width - round(100 * scale), y, w=round(23 * scale), h=button_height):
				self.row_page = max(0, self.row_page - 1)
			self.ddt.text(
				(x + width - round(72 * scale), y + round(2 * scale)),
				f"{self.row_page + 1}/{pages}",
				self.label_colour,
				11,
				bg=self.colours.box_background,
			)
			if self.draw.button(">", x + width - round(23 * scale), y, w=round(23 * scale), h=button_height):
				self.row_page = min(pages - 1, self.row_page + 1)
			y += round((23 if compact else 26) * scale)
		y += round(6 * scale)
		add_width = min(round((210 if compact else 260) * scale), round(width * 0.48))
		add_x = x + width - add_width
		self.ddt.text((add_x, y), _("Add key"), self.label_colour, 11, bg=self.colours.box_background)
		add_y = y + round(18 * scale)
		preset_space = max(round(80 * scale), self.ddt.get_text_w(_("Presets"), 212) + round(36 * scale))
		preset_space = min(preset_space, max(round(80 * scale), add_width - round(90 * scale)))
		preset_gap = round(4 * scale)
		rect = (add_x, add_y, add_width - round(49 * scale) - preset_space - preset_gap, round(23 * scale))
		self._field(rect, scale)
		if self.inp.mouse_click and self.coll(rect):
			self.key_active = True
		self.new_key.draw(
			add_x + round(3 * scale),
			rect[1] + rect[3] / 2,
			self.input_colour,
			active=self.input_enabled and self.key_active,
			width=rect[2] - round(6 * scale),
			anchor=TextAnchor.MIDDLE,
		)
		presets_open = self.presets_menu is not None and self.presets_menu.active
		if self.draw.dropdown(
			_("Presets"),
			x + width - preset_space,
			add_y,
			w=preset_space,
			h=round(23 * scale),
			expanded=presets_open,
			enabled=self.input_enabled or presets_open, dim=False,
			press=self.input_enabled and self.inp.mouse_click,
		):
			self.open_presets(x + width, add_y + round(26 * scale))
			self.inp.mouse_click = False
		if self.draw.button(
			_("Add"),
			x + width - round(44 * scale) - preset_space - preset_gap,
			add_y,
			w=round(44 * scale),
			h=round(23 * scale),
		):
			key = self.new_key.text.strip()
			if key:
				self._add_misc_key(key)
		if not compact:
			y = add_y + round(33 * scale)
		if self.row_key is None:
			self.ddt.text(
				(x, y),
				_("Select a tag to edit; add custom text by name."),
				self.label_colour,
				11,
				max_w=width - add_width - round(12 * scale) if compact else width,
				bg=self.colours.box_background,
			)
			return
		entry = next(
			(row for row in rows if self._row_selected(row)),
			TagEntry(self.row_key, ""),
		)
		if not compact:
			kind = _("Text value") if self.row_is_list else entry.kind
			if self.row_value_slots is not None and len(self.row_value_slots) < len(self.session.scope_documents):
				kind += " · " + _("{N}/{T} files").format(
					N=len(self.row_value_slots), T=len(self.session.scope_documents)
				)
			self.ddt.text(
				(x, y), self.row_key + " · " + kind, self.label_colour, 11, max_w=width, bg=self.colours.box_background
			)
			y += round(20 * scale)
		if not entry.editable:
			self.ddt.text(
				(x, y),
				_("Binary or structured tag: preserved without modification."),
				self.label_colour,
				11,
				bg=self.colours.box_background,
			)
			if not compact:
				self.ddt.text(
					(x, y + round(24 * scale)),
					entry.value,
					self.input_colour,
					11,
					max_w=width,
					bg=self.colours.box_background,
				)
			return
		bottom = self.editor_bottom - round(65 * scale)
		box_height = max(round(21 * scale), bottom - y - round(27 * scale))
		box_width = width
		if compact:
			box_width -= add_width + round(12 * scale)
		rect = (x, y, box_width, box_height)
		self._field(rect, scale)
		if self.inp.mouse_click and self.coll(rect):
			self.key_active = False
		if self.row_original == "<Multiple values>" and not self.row_box.text:
			self.ddt.text(
				(x + round(8 * scale), y + round(4 * scale)),
				_("Different values; editing replaces this entry in each file."),
				self.label_colour,
				11,
				max_w=box_width - round(16 * scale),
				bg=self.colours.box_background,
			)
		self.row_scroll += self.row_box.draw(
			x + round(4 * scale),
			y + round(4 * scale),
			self.input_colour,
			active=self.input_enabled and not self.key_active,
			width=box_width - round(8 * scale),
			height=box_height - round(4 * scale),
			scroll=self.row_scroll,
			bounded=True,
		)
		self._row_edit_controls(rect)

	def _trash_icon(self, rect: tuple[int, int, int, int], background: ColourRGBA) -> None:
		from tauon.t_modules.t_main import asset_loader  # noqa: PLC0415

		if self.trash_icon is None:
			self.trash_icon = asset_loader(self.tauon.bag, self.tauon.bag.loaded_asset_dc, "tag-trash.png", True)
		self.fields.add(rect)
		hover = self.input_enabled and self.coll(rect)
		colour = self.readable_colour(self.colours.box_input_text if hover else CONTROL_GREY, background)
		self.trash_icon.render(
			rect[0] + (rect[2] - self.trash_icon.w) / 2,
			rect[1] + (rect[3] - self.trash_icon.h) / 2,
			colour,
		)

	def _row_edit_controls(self, rect: tuple[int, int, int, int]) -> None:
		if self._entry_edited(self.row_key):
			self._edited_outline(rect)
			x, y = rect[:2]
			height = rect[3]
			if self._rollback_button(x, y + height + round(4 * self.gui.scale)):
				self._rollback_field(self.row_key)

	# -- Rename tab --

	def _track_paths(self) -> list[Path]:
		"""Resolved file path of each editor track, matching the session's document paths."""
		if self.path_cache is None or self.path_cache[0] != id(self.session):
			self.path_cache = (id(self.session), [Path(track.fullpath).resolve() for track in self.tracks])
		return self.path_cache[1]

	def _rename_rows(self, template: str) -> list[tuple[TrackClass, str, str]]:
		"""(track, new name, problem) for each file in the current scope. A row with a problem is skipped."""
		from tauon.t_modules.t_main import parse_template2  # noqa: PLC0415

		key = (template, id(self.session), self.session.selected_document)
		if self.rename_cache is not None and self.rename_cache[0] == key:
			return self.rename_cache[1]
		scope = {doc.path for doc in self.session.scope_documents}
		rows = []
		taken: set[tuple[str, str]] = set()
		for track, path in zip(self.tracks, self._track_paths(), strict=True):
			if path not in scope:
				continue
			folder = os.path.dirname(track.fullpath)
			problem = ""
			try:
				after = parse_template2(template, track, strict=True, filename=True)
			except AssertionError:
				after = parse_template2(template, track, filename=True)
				problem = _("Missing tag")
			if not problem:
				target = os.path.join(folder, after)
				if not os.path.splitext(after)[0]:
					problem = _("No filename")
				elif (folder, after.casefold()) in taken:
					problem = _("Same name as another file")
				elif after != track.filename and os.path.exists(target) and not os.path.samefile(target, track.fullpath):
					problem = _("File already exists")
			taken.add((folder, after.casefold()))
			rows.append((track, after, problem))
		self.rename_cache = (key, rows)
		return rows

	def rename_files(self) -> None:
		"""Renames the files in the current scope from the template."""
		from tauon.t_modules.t_enums import PlayingState  # noqa: PLC0415

		if self.gui.write_tag_in_progress or self.lookup_running or self._changes_pending():
			return
		rows = [
			(track, after) for track, after, problem in self._rename_rows(self.tauon.rename_files.text)
			if not problem and after != track.filename
		]
		if not rows:
			return
		pctl = self.pctl
		star_store = self.tauon.star_store
		pre_state = 0
		done = 0
		for track, after in rows:
			if (
				pctl.playing_state != PlayingState.STOPPED
				and 0 <= pctl.queue_step < len(pctl.track_queue)
				and track.index == pctl.track_queue[pctl.queue_step]
			):
				pre_state = pctl.stop(True)
			star = star_store.full_get(track.index)
			star_key = star_store.key(track.index)
			new_path = os.path.join(os.path.dirname(track.fullpath), after)
			try:
				os.rename(track.fullpath, new_path)
			except OSError:
				logging.exception("Could not rename %s", track.fullpath)
				continue
			track.fullpath = new_path
			track.filename = after
			for cache in (
				self.tauon.search_string_cache,
				self.tauon.search_dia_string_cache,
				self.tauon.search_field_cache,
				self.tauon.search_dia_field_cache,
			):
				cache.pop(track.index, None)
			if star is not None:
				star_store.db.pop(star_key, None)
				star_store.insert(track.index, star)
			done += 1
		if pre_state == 1:
			pctl.revert()
		pctl.notify_database_changed()
		self.tauon.bg_save()
		self.gui.request_tracklist_redraw()
		# The session reads files by path, so reopen it at the new names
		selected = self.session.selected_document
		try:
			self.session = TagEditSession([track.fullpath for track in self.tracks])
			self.session.selected_document = selected
			self.rename_cache = self.path_cache = None
			self._load_fields()
		except Exception as error:
			logging.exception("Could not reload tags after renaming")
			self._close()
			self.show_message(_("Files renamed, but the tag editor could not reload them"), str(error), mode="error")
			return
		mode = "done" if done == len(rows) else "warning"
		self.show_message(
			_("Rename complete."), _("{N} / {T} filenames were written.").format(N=done, T=len(rows)), mode=mode)
		# The button's click is already consumed, so skip the dismiss guard
		self.tauon.message_box_min_timer.force_set(2)

	def _rename(self, x: int, y: int, width: int, height: int) -> None:
		from tauon.t_modules.t_main import unique_template  # noqa: PLC0415

		scale = self.gui.scale
		bg = self.colours.box_background
		warn_colour = ColourRGBA(245, 90, 90, 255)
		box = self.tauon.rename_files
		default = self.tauon.prefs.rename_tracks_template
		bottom = y + height

		self.ddt.text((x, y), _("Filename template"), self.label_colour, 11, max_w=width, bg=bg)
		y += round(16 * scale)
		button_width = round(80 * scale)
		input_height = round(23 * scale)
		input_width = width - button_width - round(8 * scale)
		rect = (x, y, input_width, input_height)
		self.fields.add(rect)
		self._field(rect, scale, bg)
		box.draw(
			x + round(4 * scale), rect[1] + rect[3] / 2, self.input_colour,
			active=self.input_enabled, width=input_width - round(8 * scale), anchor=TextAnchor.MIDDLE)
		if box.text != default and self.draw.button(
			_("Default"), x + input_width + round(8 * scale), y, w=button_width, h=input_height,
			press=self.input_enabled and self.inp.mouse_click,
		):
			box.set_text(default)
			self.inp.mouse_click = False
		y += input_height + round(5 * scale)
		self.ddt.text(
			(x, y),
			_("<tn> track number, <disc>, <artist>, <albumartist>, <title>, <album>, <date>, <genre>, <ext>"),
			self.label_colour, 11, max_w=width, bg=bg)
		y += round(26 * scale)

		template = box.text
		rows = self._rename_rows(template)
		column = x + width // 2
		self.ddt.text((x, y), _("Current name"), self.label_colour, 11, max_w=width // 2, bg=bg)
		self.ddt.text((column, y), _("New name"), self.label_colour, 11, max_w=width // 2, bg=bg)
		y += round(18 * scale)

		list_bottom = bottom - round(74 * scale)
		row_height = round(21 * scale)
		visible = max(1, (list_bottom - y) // row_height)
		list_rect = (x, y, width, visible * row_height)
		if self.input_enabled and self.inp.mouse_wheel and self.coll(list_rect):
			self.rename_scroll -= int(self.inp.mouse_wheel)
			self.inp.mouse_wheel = 0
		self.rename_scroll = max(0, min(self.rename_scroll, len(rows) - visible))
		for index, (track, after, problem) in enumerate(rows[self.rename_scroll : self.rename_scroll + visible]):
			row_y = y + index * row_height
			if (self.rename_scroll + index) % 2:
				self.ddt.rect((x, row_y, width, row_height), self.colours.box_thumb_background)
				row_bg = self.colours.box_thumb_background
			else:
				row_bg = bg
			text_y = row_y + round(3 * scale)
			self.ddt.text(
				(x + round(4 * scale), text_y), track.filename, self.input_colour, 12,
				max_w=width // 2 - round(10 * scale), bg=row_bg)
			if problem:
				self.ddt.text((x + width - round(4 * scale), text_y, 1), problem, warn_colour, 11, bg=row_bg)
				problem_width = self.ddt.get_text_w(problem, 11) + round(10 * scale)
				colour = warn_colour
			else:
				problem_width = 0
				colour = self.label_colour if after == track.filename else self.input_colour
			self.ddt.text(
				(column, text_y), after, colour, 12,
				max_w=width - width // 2 - problem_width - round(4 * scale), bg=row_bg)
		if len(rows) > visible:
			self.ddt.text(
				(x + width, list_rect[1] - round(18 * scale), 1),
				_("{A}–{B} of {N}").format(
					A=self.rename_scroll + 1, B=min(len(rows), self.rename_scroll + visible), N=len(rows)),
				self.label_colour, 11, bg=bg)

		pending = self._changes_pending()
		warnings = []
		if pending:
			warnings.append(_("Write the tag changes on the Main or Misc tab, or discard them, before renaming."))
		if any(os.path.splitext(after)[1].lower() != os.path.splitext(track.filename)[1].lower() for track, after, _p in rows):
			warnings.append(_("Warning: This may change the file extension"))
		if not unique_template(template):
			warnings.append(_("Warning: The filename might not be unique"))
		skipped = sum(bool(problem) for _t, _a, problem in rows)
		if skipped:
			warnings.append(
				_("1 file will be skipped") if skipped == 1 else _("{N} files will be skipped").format(N=skipped))
		button_y = bottom - round(32 * scale)
		warn_y = list_bottom + round(8 * scale)
		for line in warnings[:4]:
			self.ddt.text((x, warn_y), line, warn_colour, 11, max_w=width - round(170 * scale), bg=bg)
			warn_y += round(16 * scale)

		count = sum(not problem and after != track.filename for track, after, problem in rows)
		label = _("Rename 1 file") if count == 1 else _("Rename {N} files").format(N=count)
		enabled = bool(count) and not pending and self.input_enabled
		if self.draw.button(
			label, x + width - round(150 * scale), button_y, w=round(150 * scale), h=round(30 * scale),
			text_colour=None if enabled else self.label_colour,
			text_highlight_colour=None if enabled else self.label_colour,
			press=enabled and self.inp.mouse_click,
			tooltip=_("Renames the files in the current track scope"),
		):
			self.inp.mouse_click = False
			self.rename_files()

	def _tabs(self, x: int, y: int, width: int) -> None:
		scale = self.gui.scale
		tab_width = min(round(94 * scale), width // 3)
		self.ddt.rect((x, y + round(32 * scale), width, max(1, round(scale))), self.colours.box_text_border)
		for index, label in enumerate((_("Main"), _("Misc"), _("Rename"))):
			rect = (x + index * tab_width, y, tab_width, round(32 * scale))
			self.fields.add(rect)
			background = self.colours.box_background
			if self.tab == index or self.coll(rect):
				self.ddt.rect(rect, self.colours.box_button_background_highlight)
				background = alpha_blend(self.colours.box_button_background_highlight, background)
			if self.tab == index:
				self.ddt.rect(
					(rect[0], y + round(30 * scale), tab_width, max(2, round(2 * scale))), self.colours.level_green
				)
			self.ddt.text(
				(rect[0] + round(12 * scale), y + round(7 * scale)),
				label,
				self.input_colour if self.tab == index else self.label_colour,
				12,
				max_w=tab_width - round(18 * scale),
				bg=background,
			)
			if self.input_enabled and self.inp.mouse_click and self.coll(rect):
				if not self._flush_fields():
					continue
				self.tab = index
				self.row_key = None
				self.row_page = 0
				self.key_active = False
				self.inp.mouse_click = False

	def _tag_badges(self, x: int, y: int, width: int) -> None:
		scale = self.gui.scale
		badges = dict.fromkeys(
			(self.session.effective_document(doc).label, doc.path.suffix[1:].upper())
			for doc in self.session.scope_documents
		)
		for label, extension in badges:
			colour = self.tauon.formats.colours.get(extension, ColourRGBA(130, 130, 130, 255))
			if sum(name == label for name, ext in badges) > 1:
				label += " · " + extension
			available = max(0, width)
			if available <= 0:
				break
			self.ddt.text(
				(x, y),
				label,
				self.readable_colour(colour, self.colours.box_background),
				211,
				max_w=available,
				bg=self.colours.box_background,
			)
			advance = self.ddt.get_text_w(label, 211) + round(14 * scale)
			x += advance
			width -= advance

	def _close(self) -> None:
		with self.load_lock:
			self.load_cancel.set()
			self.load_result = None
		self.loading = False
		self.active = False
		self.gui.box_over = False
		self._cancel_replaygain()
		self._close_lookup()
		self.preview.destruct()
		self._close_tools()
		self._close_presets()
		self._close_menu(self.art_menu)

	def _accept_lookup_results(self, result: LookupResult | None) -> None:
		previous = self.lookup_results
		selected = previous.albums[self.lookup_album].id if previous and previous.albums else None
		self.lookup_results = result
		self.lookup_album = 0
		if result is not None:
			result.albums = result.albums[:LOOKUP_LIMIT]
			for index, album in enumerate(result.albums):
				if selected in (album.id, album.requested_id):
					self.lookup_album = index
		if (
			result is None
			or not result.albums
			or selected not in (result.albums[self.lookup_album].id, result.albums[self.lookup_album].requested_id)
		):
			self.lookup_scroll = 0
			self.lookup_dragging = False

	def capture_wheel(self) -> None:
		if self.active:
			wheel = getattr(self.inp, "mouse_wheel", 0)
			if wheel:
				self.wheel_pending += wheel
				self.gui.request_frame()
			self.inp.mouse_wheel = 0
			# The modal owns right-clicks; panels behind would open their own menus
			if getattr(self.inp, "right_click", False):
				self.right_click_pending = True
				self.gui.request_frame()
			self.inp.right_click = False
			self.inp.level_2_right_click = False
			self.inp.mouse_wheel_precise = False

	def render(self) -> None:
		if not self.active:
			return
		self.inp.mouse_wheel = getattr(self.inp, "mouse_wheel", 0) + self.wheel_pending
		self.wheel_pending = 0.0
		# Only the editor's own text fields see the right-click
		self.inp.right_click = self.inp.level_2_right_click = self.right_click_pending
		self.right_click_pending = False
		saved = self._glass_colours() if self.tauon.aero.active else None
		try:
			self._render()
		finally:
			self.inp.mouse_wheel = 0
			self.inp.right_click = self.inp.level_2_right_click = False
			if saved:
				for name, colour in saved.items():
					setattr(self.colours, name, colour)

	def _glass_colours(self) -> dict[str, ColourRGBA]:
		"""Under Candy Factory, swap in a clear palette while the editor draws on glass
		(text backgrounds and row fills let the glass through); returns the
		colours to put back."""
		solid = self.tauon.aero.menu_bg()
		glass = {
			"box_background": ColourRGBA(solid.r, solid.g, solid.b, 0),
			"box_thumb_background": ColourRGBA(0, 8, 18, 110),
			"box_button_background_highlight": ColourRGBA(150, 220, 255, 26),
		}
		saved = {name: getattr(self.colours, name) for name in glass}
		for name, colour in glass.items():
			setattr(self.colours, name, colour)
		return saved

	def _box(self, rect, scale: float) -> None:
		"""The editor's frame or a popover's: glass under Candy Factory."""
		if not self.tauon.glass_box(rect):
			self.ddt.bordered_rect(rect, self.colours.box_background, self.colours.box_border, max(1, round(scale)))

	def _field(self, rect, scale: float, fill: ColourRGBA | None = None) -> None:
		"""A text field or progress trough: sunken glass under Candy Factory."""
		if not self.tauon.glass_field(rect):
			self.ddt.bordered_rect(
				rect, fill or self.colours.box_background, self.colours.box_text_border, max(1, round(scale)))

	def _render(self) -> None:
		if not self.active:
			return
		if self.loading:
			self._finish_loading()
			if not self.active:
				return
		with self.lookup_lock:
			update, completed = self.lookup_update, self.lookup_result
			self.lookup_update = None
			self.lookup_result = None
		if update is not None:
			self._accept_lookup_results(update)
		if completed is not None:
			result, error = completed
			self._accept_lookup_results(result)
			self.lookup_error = error or ""
			self.lookup_running = False
			self.lookup_fraction = 1.0
			apply_id, self.lookup_apply_id = self.lookup_apply_id, None
			if apply_id is not None and result is not None:
				album = next((album for album in result.albums if apply_id in (album.id, album.requested_id)), None)
				if album is not None:
					self.lookup_album = result.albums.index(album)
					if album.preview_loaded:
						self.apply_lookup()
					else:
						self.show_message(_("Could not load album tracks"), album.preview_error, mode="error")
		if self.write_result is not None:
			self._finish_write()
		self._finish_replaygain()
		message_open = self.gui.message_box
		if not message_open:
			if self.gui.level_2_click:
				self.inp.mouse_click = True
			self.gui.level_2_click = False
		self.label_colour = self.readable_colour(self.colours.box_text_label, self.colours.box_background)
		self.input_colour = self.readable_colour(self.colours.box_input_text, self.colours.box_background)
		self.title_colour = self.readable_colour(self.colours.box_title_text, self.colours.box_background, 5.4)
		scale = self.gui.scale
		width = min(round(760 * scale), self.window_size[0] - round(24 * scale))
		height = min(round(590 * scale), self.window_size[1] - round(24 * scale))
		x = (self.window_size[0] - width) // 2
		y = (self.window_size[1] - height) // 2
		menu_open = self.tools_menu is not None and self.tools_menu.active
		presets_open = self.presets_menu is not None and self.presets_menu.active
		art_open = self.art_menu is not None and self.art_menu.active
		if (
			not message_open
			and not self.gui.write_tag_in_progress
			and not self.rg_running
			and not (menu_open or presets_open or art_open or self.scope_open or self.lookup_open)
			and self.inp.mouse_click
			and not self.coll((x, y, width, height))
		):
			self.inp.mouse_click = False
			if self.loading or not self._changes_pending():
				self._close()
				return
		self.editor_bottom = y + height
		self._box((x, y, width, height), scale)
		self.ddt.text_background_colour = self.colours.box_background
		self.gui.box_over = True
		body_x, body_y = x + round(16 * scale), y + round(140 * scale)
		body_width, body_height = width - round(32 * scale), height - round(199 * scale)
		title = _("Tag editor")
		self.ddt.text((body_x, y + round(18 * scale)), title, self.title_colour, 215, bg=self.colours.box_background)
		file_count = len(self.tracks) if self.loading else len(self.session.scope_documents)
		file_label = _("{N} active file") if file_count == 1 else _("{N} active files")
		self.ddt.text(
			(body_x + body_width, y + round(20 * scale), 1),
			file_label.format(N=file_count),
			self.label_colour,
			11,
			max_w=body_width - self.ddt.get_text_w(title, 215) - round(16 * scale),
			bg=self.colours.box_background,
		)
		if self.loading:
			self._loading_screen(body_x, body_y, body_width)
			return
		if self.gui.write_tag_in_progress:
			self.ddt.text((body_x, body_y), _("Writing tags…"), self.input_colour, 13, bg=self.colours.box_background)
			return
		if self.rg_running:
			self._replaygain_screen(body_x, body_y, body_width)
			return
		if self.inp.key_esc_press and not message_open:
			self.inp.key_esc_press = False
			if menu_open:
				self._close_tools()
			elif presets_open:
				self._close_presets()
			elif art_open:
				self._close_menu(self.art_menu)
			elif self.lookup_open:
				self._close_lookup()
			elif self.scope_open:
				self.scope_open = False
				self.scope_dragging = False
			elif not self._changes_pending():
				self._close()
			return
		self.input_enabled = not (
			message_open or menu_open or presets_open or art_open or self.scope_open or self.lookup_open
		)
		click = self.inp.mouse_click
		right_click = getattr(self.inp, "right_click", False)
		level_right_click = getattr(self.inp, "level_2_right_click", False)
		wheel = getattr(self.inp, "mouse_wheel", 0)
		if not self.input_enabled:
			self.inp.mouse_click = False
			self.inp.right_click = False
			self.inp.level_2_right_click = False
			self.inp.mouse_wheel = 0
		self._tabs(body_x, y + round(61 * scale), body_width - round(90 * scale))
		if not self.lookup_running and self.draw.dropdown(
			_("Tools"),
			x + width - round(96 * scale),
			y + round(64 * scale),
			w=round(80 * scale),
			h=round(26 * scale),
			expanded=menu_open,
			enabled=self.input_enabled or menu_open, dim=False,
		):
			self.open_tools(x + width - round(16 * scale), y + round(95 * scale))
		renaming = self.tab == 2
		scope_width = body_width if renaming else body_width - round(175 * scale)
		self._scope_selector(body_x, body_y - round(34 * scale), scope_width, body_height)
		# The Rename tab has its own button, so the tag actions are hidden there
		if not renaming and not self.lookup_running and self.draw.button(
			_("MusicBrainz Scan"),
			x + width - round(180 * scale),
			body_y - round(34 * scale),
			w=round(164 * scale),
			h=round(28 * scale),
		):
			self.start_lookup()
			self.inp.mouse_click = False
		if self.tab == 0:
			self._main(body_x, body_y, body_width, body_height)
		elif self.tab == 1:
			self._table(body_x, body_y, body_width, body_height)
		else:
			self._rename(body_x, body_y, body_width, body_height)
		footer_y = y + height - round(54 * scale)
		button_space = round(230 * scale)
		if not renaming and not self.lookup_running and self.draw.button(
			_("Write tags"),
			x + width - round(230 * scale),
			footer_y,
			w=round(120 * scale),
			h=round(32 * scale),
			tooltip=_("Save the fields and every pending file, including tracks outside this view."),
		):
			self.write()
		if self.draw.button(
			_("Discard") if self._changes_pending() else _("Close"),
			x + width - round(100 * scale),
			footer_y,
			w=round(84 * scale),
			h=round(32 * scale),
		):
			self._close()
		self._tag_badges(body_x, footer_y + round(7 * scale), width - button_space - round(32 * scale))
		notice = self.notice
		if not notice and any(
			doc.family == "ID3"
			and doc.id3_version == 3
			and any(len(doc.text_values(key) or []) > 1 for key in doc.tags)
			for doc in (self.session.effective_document(source) for source in self.session.scope_documents)
		):
			notice = _("Multiple ID3v2.3 values may not work in other players. Tools can upgrade to ID3v2.4.")
		pending_width = 0
		if self._changes_pending():
			pending = _("Changes pending")
			pending_width = min(body_width, self.ddt.get_text_w(pending, 311) + round(16 * scale))
			self.ddt.text(
				(x + width - round(100 * scale) + round(84 * scale), y + height - round(18 * scale), 1),
				pending,
				rgb_add_hls(self.colours.level_green, l=0.10),
				311,
				max_w=pending_width,
				bg=self.colours.box_background,
			)
		if notice and body_width > pending_width:
			self.ddt.text(
				(body_x, y + height - round(18 * scale)),
				notice,
				self.label_colour,
				11,
				max_w=body_width - pending_width,
				bg=self.colours.box_background,
			)
		if not self.input_enabled:
			self.inp.mouse_click = click
			self.inp.right_click = right_click
			self.inp.level_2_right_click = level_right_click
			self.inp.mouse_wheel = wheel
		if message_open:
			return
		if self.scope_open:
			self._scope_popover(x, y, width, height)
		elif self.lookup_open:
			self._lookup_popover(x, y, width, height)
