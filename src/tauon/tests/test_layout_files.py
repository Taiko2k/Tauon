"""Custom layout storage: one portable .tlayout file per layout in
<user data>/layouts, the order in layouts/order.json, and migration from the
old custom_layouts.json."""

from __future__ import annotations

import builtins
import json
import os
from types import SimpleNamespace

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"
builtins.__dict__.setdefault("_", lambda text: text)

from tauon.t_modules.t_custom import (  # noqa: E402
	PRESET_LAYOUTS,
	CustomLayout,
	layout_file_stem,
)


def make_engine(tmp_path) -> CustomLayout:
	gui = SimpleNamespace(
		scale=1.0, update_layout=False, custom_edit=False, custom_mode=False,
		request_frame=lambda: None, request_tracklist_redraw=lambda: None)
	tauon = SimpleNamespace(
		gui=gui, ddt=None, renderer=None, user_directory=tmp_path,
		show_message=lambda *a, **k: None)
	return CustomLayout(tauon)


def files(tmp_path) -> list[str]:
	return sorted(p.name for p in (tmp_path / "layouts").iterdir())


def order_file(tmp_path) -> dict:
	return json.loads((tmp_path / "layouts" / "order.json").read_text())


def test_first_run_writes_builtin_layouts(tmp_path):
	e = make_engine(tmp_path)
	e.load_slots()
	assert files(tmp_path) == [
		"Empty Slot.tlayout", "Tracks + Gallery (Compact).tlayout", "Volcano.tlayout", "order.json"]
	data = json.loads((tmp_path / "layouts" / "Volcano.tlayout").read_text())
	assert data["format"] == "tauon-layout" and data["name"] == "Volcano" and data["tree"]
	assert order_file(tmp_path)["active"] == "Volcano"


def test_migration_copies_old_file_and_skips_builtins(tmp_path):
	seed = make_engine(tmp_path)
	tree = seed.template("Volcano").to_dict()
	cols = {"pl_st": [["Title", 200, False]], "set_bar": True, "set_mode": False, "pl_st_left": 0}
	(tmp_path / "custom_layouts.json").write_text(json.dumps({
		"0": tree, "1": None, "active": 1,
		"names": {"0": "My/Layout"}, "columns": {"0": cols},
		"order": ["slot:1", "tracks", "slot:0"],
	}))
	e = make_engine(tmp_path)
	e.load_slots()
	assert files(tmp_path) == ["Empty Slot.tlayout", "My_Layout.tlayout", "order.json"]
	assert e.slot_names == ["My/Layout", None]
	assert e.slot_columns[0] == cols
	o = order_file(tmp_path)
	assert o["active"] == "Empty Slot"
	assert o["order"][:3] == ["layout:Empty Slot", "tracks", "layout:My_Layout"]
	assert (tmp_path / "custom_layouts.json").exists()  # left in place, unused

	# A fresh session reads the folder back identically.
	e2 = make_engine(tmp_path)
	e2.load_slots()
	# Slot indexes follow the saved display order.
	assert e2.slot_names == [None, "My/Layout"]  # stored name keeps the "/"
	assert e2.slot_columns[1] == cols
	assert e2.active_slot == 0
	assert e2.layout_items()[:3] == [("slot", 0), ("preset", "tracks"), ("slot", 1)]
	assert e2.slots[1].to_dict() == tree


def test_unreadable_legacy_file_is_not_migrated(tmp_path):
	(tmp_path / "custom_layouts.json").write_text("{nope")
	e = make_engine(tmp_path)
	e.load_slots()
	assert not (tmp_path / "layouts").exists()
	e.save_slots()
	assert not (tmp_path / "layouts").exists()


def test_rename_new_and_delete_track_files(tmp_path):
	e = make_engine(tmp_path)
	e.load_slots()
	e.active_slot = 0
	e.act_rename_slot("Lava")
	assert "Lava.tlayout" in files(tmp_path) and "Volcano.tlayout" not in files(tmp_path)
	e.add_slot()  # second unnamed empty slot
	assert "Empty Slot (2).tlayout" in files(tmp_path)
	e.delete_slot(0)
	assert files(tmp_path) == [
		"Empty Slot (2).tlayout", "Empty Slot.tlayout", "Tracks + Gallery (Compact).tlayout", "order.json"]
	o = order_file(tmp_path)
	assert [k for k in o["order"] if k.startswith("layout:")] == [
		"layout:Tracks + Gallery (Compact)", "layout:Empty Slot", "layout:Empty Slot (2)"]
	assert set(PRESET_LAYOUTS) <= set(o["order"])


def test_duplicate_names_get_unique_files(tmp_path):
	e = make_engine(tmp_path)
	e.load_slots()
	e.active_slot = 1
	e.act_rename_slot("Volcano")
	assert "Volcano (2).tlayout" in files(tmp_path)
	e2 = make_engine(tmp_path)
	e2.load_slots()
	assert e2.slot_names[:2] == ["Volcano", "Volcano"]


def test_unchanged_files_are_not_rewritten(tmp_path):
	e = make_engine(tmp_path)
	e.load_slots()
	p = tmp_path / "layouts" / "Volcano.tlayout"
	os.utime(p, (1, 1))
	e.save_slots()
	assert p.stat().st_mtime == 1


def test_dropped_in_and_hand_renamed_files(tmp_path):
	e = make_engine(tmp_path)
	e.load_slots()
	folder = tmp_path / "layouts"
	# A shared file dropped in, and a file renamed in the file manager.
	(folder / "Shared.tlayout").write_text((folder / "Volcano.tlayout").read_text())
	(folder / "Volcano.tlayout").rename(folder / "Fire.tlayout")
	e2 = make_engine(tmp_path)
	e2.load_slots()
	assert "Fire" in e2.slot_names and "Shared" in e2.slot_names
	assert "Volcano" not in e2.slot_names
	# Unknown files join the end of the order.
	keys = [k for _kind, k in e2.layout_items() if _kind == "slot"]
	assert [e2.slot_names[i] for i in keys][-2:] == ["Fire", "Shared"]


def test_unreadable_layout_file_is_preserved(tmp_path):
	e = make_engine(tmp_path)
	e.load_slots()
	folder = tmp_path / "layouts"
	(folder / "Broken.tlayout").write_text("{not json")
	(folder / "Future.tlayout").write_text(json.dumps({"format": "tauon-layout", "version": 99}))
	e2 = make_engine(tmp_path)
	e2.load_slots()
	e2.active_slot = 0
	e2.act_rename_slot("Broken")
	assert (folder / "Broken.tlayout").read_text() == "{not json"
	assert "Broken (2).tlayout" in files(tmp_path)
	assert "Future.tlayout" in files(tmp_path)


def test_file_stem_sanitising():
	assert layout_file_stem('a/b:c*?"<>|d') == "a_b_c______d"
	assert layout_file_stem("  .hidden. ") == "hidden"
	assert layout_file_stem("...") == "Layout"
	assert layout_file_stem("con") == "con_"
	assert len(layout_file_stem("x" * 300)) == 100


def test_unknown_widgets_nodes_and_fields_survive_a_save(tmp_path):
	from tauon.t_modules.t_custom import Leaf, UnknownWidget, clone_tree, node_from_dict

	tree = {
		"type": "stack", "orient": "v", "future_field": 7, "children": [
			{"type": "leaf", "kind": "top_panel", "weight": 1.0},
			{"type": "leaf", "kind": "hologram", "conf": {"glow": 3}, "weight": 2.0},
			{"type": "leaf", "kind": "gallery_grid", "conf": {"per_row": 3, "future_opt": "x"}},
			{"type": "grid", "cols": 2, "children": [{"type": "leaf", "kind": "queue"}]},
		],
	}
	folder = tmp_path / "layouts"
	folder.mkdir()
	(folder / "Future.tlayout").write_text(json.dumps(
		{"format": "tauon-layout", "version": 1, "name": "Future", "tree": tree, "columns": None}))
	e = make_engine(tmp_path)
	e.load_slots()
	root = e.slots[0]
	assert isinstance(root.children[1].widget, UnknownWidget)
	assert isinstance(root.children[3], Leaf) and isinstance(root.children[3].widget, UnknownWidget)

	# Editing elsewhere in the layout rewrites the file; nothing unknown is lost.
	root.children[0].weight = 0.5
	e.save_slots()
	saved = json.loads((folder / "Future.tlayout").read_text())["tree"]
	assert saved["future_field"] == 7
	assert saved["children"][0]["weight"] == 0.5
	assert saved["children"][1]["kind"] == "hologram" and saved["children"][1]["conf"] == {"glow": 3}
	assert saved["children"][1]["weight"] == 2.0
	assert saved["children"][2]["conf"]["future_opt"] == "x"
	assert saved["children"][2]["conf"]["per_row"] == 3
	grid = saved["children"][3]
	assert {k: grid[k] for k in tree["children"][3]} == tree["children"][3]  # kept verbatim

	# Structural copies (edit previews) keep them too.
	assert clone_tree(root, {}).to_dict() == root.to_dict()
	assert node_from_dict(root.to_dict()).to_dict() == root.to_dict()

	# Removing the placeholder discards it.
	e.act_remove_widget(root.children[1])
	assert root.children[1].to_dict()["kind"] is None
