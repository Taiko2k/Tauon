"""Custom layout edit operations (t_custom.CustomLayout tree actions).

Covers the structural editing tools: inserting and deleting single cells,
splitting a cell into rows/columns, drag-and-drop moves onto a cell's edge,
editing a tabbed switcher's pages, and the gutter-aware cell hit-test the
edit overlay and context menu target with.
"""

from __future__ import annotations

import builtins
import os
from types import SimpleNamespace

os.environ["SDL_DISABLE_METADATA"] = "1"
os.environ["SDL_DOC_GENERATOR"] = "0"
builtins.__dict__.setdefault("_", lambda text: text)

from tauon.t_modules.t_custom import (  # noqa: E402
	CRUMB_SEP,
	HINT_SEP,
	CustomLayout,
	Leaf,
	Stack,
	TabStack,
	ancestors,
	cell_at,
	tree_signature,
	find_parent,
	iter_leaves,
	layout,
	make_widget,
)

W, H = 1000, 600


def make_engine(root) -> CustomLayout:
	gui = SimpleNamespace(
		scale=1.0, update_layout=False, custom_edit=True,
		request_frame=lambda: None, request_tracklist_redraw=lambda: None)
	tauon = SimpleNamespace(gui=gui, ddt=None, renderer=None, show_message=lambda *a, **k: None)
	engine = CustomLayout(tauon)
	engine._loaded = True
	engine._save_ok = False  # never touch the user's custom_layouts.json
	engine.slots = [root]
	engine.slot_names = [None]
	engine.slot_columns = [None]
	relayout(engine)
	return engine


def relayout(engine: CustomLayout) -> None:
	layout(engine.slots[engine.active_slot], 0, 0, W, H, 1.0)


def leaf(kind: str | None = None, gutter: int = 0) -> Leaf:
	node = Leaf(make_widget(kind) if kind else None)
	node.gutter = gutter
	return node


def kinds(node) -> list[str | None]:
	return [lf.kind for lf in iter_leaves(node)]


def bars(body):
	top = leaf("top_panel")
	bottom = leaf("playback_panel")
	return Stack("v", [top, body, bottom])


# -- cell_at -----------------------------------------------------------------

def test_cell_at_gutter_resolves_to_cell_not_stack():
	a, b = leaf("art", gutter=8), leaf("details", gutter=8)
	root = Stack("h", [a, b])
	make_engine(root)
	# The boundary sits at x=500; both cells inset 4px there, so x=498 is gap.
	assert a.rect[0] + a.rect[2] < 498
	assert cell_at(root, 498, 300) is a
	assert cell_at(root, 502, 300) is b
	# Outer gutter at the window edge resolves to the edge cell too.
	assert cell_at(root, 1, 300) is a


def test_cell_at_tab_strip_targets_active_page():
	p1, p2 = leaf("art"), leaf("details")
	tabs = TabStack([p1, p2], active=1)
	root = Stack("h", [leaf("tracklist"), tabs])
	make_engine(root)
	assert cell_at(root, tabs.rect[0] + 5, tabs.rect[1] + 5) is p2


# -- insert / delete ---------------------------------------------------------

def test_insert_sibling_along_stack_axis_takes_an_even_share():
	a, b = leaf("art"), leaf("details")
	root = Stack("h", [a, b])
	engine = make_engine(root)
	engine.act_insert_cell(b, "r")
	assert root.children[:2] == [a, b]
	new = root.children[2]
	assert new.widget is None
	assert a.weight == b.weight == new.weight == 1.0
	relayout(engine)
	assert [round(c.slot_rect[2]) for c in root.children] == [333, 333, 333]


def test_insert_into_nested_rows_adds_a_member_not_a_split():
	# Header / [Albumflow, Details] / playback: the inner rows gain a third
	# member that takes space from both, in proportion; Details keeps its weight.
	flow, details = leaf("albumflow"), leaf("details")
	flow.weight, details.weight = 0.8, 0.43
	inner = Stack("v", [flow, details])
	root = bars(inner)
	engine = make_engine(root)
	before = [c.slot_rect[3] for c in inner.children]
	engine.act_insert_cell(details, "b")
	assert len(inner.children) == 3 and inner.children[2].widget is None
	assert (flow.weight, details.weight) == (0.8, 0.43)
	relayout(engine)
	after = [c.slot_rect[3] for c in inner.children]
	assert after[0] < before[0] and after[1] < before[1]
	assert abs(after[0] / after[1] - before[0] / before[1]) < 1e-9


def test_insert_preview_matches_result_and_restores_tree():
	flow, details = leaf("albumflow"), leaf("details")
	inner = Stack("v", [flow, details])
	root = bars(inner)
	engine = make_engine(root)
	rect_before = details.slot_rect
	new_rect, others = engine._insert_preview(root, details, "b")
	assert inner.children == [flow, details]
	assert details.slot_rect == rect_before
	assert len(others) == 2
	engine.act_insert_cell(details, "b")
	relayout(engine)
	assert inner.children[2].slot_rect == new_rect


def test_insert_across_axis_wraps_and_keeps_fixed_bar_height():
	top = leaf("top_panel")
	assert top.lock_v
	body = leaf("tracklist")
	root = Stack("v", [top, body])
	engine = make_engine(root)
	engine.act_insert_cell(top, "r")
	wrapper = root.children[0]
	assert isinstance(wrapper, Stack) and wrapper.orient == "h"
	assert wrapper.children[0] is top
	assert wrapper.lock_v and wrapper.fixed_h == top.fixed_h
	relayout(engine)
	assert round(wrapper.slot_rect[3]) == top.fixed_h


def test_insert_next_to_fixed_cell_gets_average_flex_share():
	fixed = leaf("art")
	fixed.lock_h, fixed.fixed_w = True, 200
	a = leaf("tracklist")
	a.weight = 3.0
	root = Stack("h", [a, fixed])
	engine = make_engine(root)
	engine.act_insert_cell(fixed, "l")
	assert root.children[1].widget is None
	assert root.children[1].weight == 3.0
	assert fixed.fixed_w == 200


def test_delete_cell_collapses_single_child_into_parent_slot():
	art, empty = leaf("art"), leaf()
	row = Stack("h", [art, empty])
	row.lock_v, row.fixed_h = True, 120
	root = bars(row)
	engine = make_engine(root)
	assert engine.can_delete_cell(empty)
	engine.act_delete_cell(empty)
	assert root.children[1] is art
	assert art.lock_v and art.fixed_h == 120


def test_delete_cell_unavailable_for_root_and_lone_tab():
	only = leaf("art")
	engine = make_engine(only)
	assert not engine.can_delete_cell(only)
	page = leaf("art")
	tabs = TabStack([page])
	engine = make_engine(Stack("h", [tabs, leaf("tracklist")]))
	assert not engine.can_delete_cell(page)


# -- split -------------------------------------------------------------------

def test_split_keeps_content_and_equal_weights():
	tracks = leaf("tracklist")
	tracks.weight = 1.76
	root = bars(tracks)
	engine = make_engine(root)
	engine.act_add_stack(tracks, "h", 3)
	split = root.children[1]
	assert isinstance(split, Stack) and split.orient == "h"
	assert split.weight == 1.76
	assert split.children[0] is tracks
	assert [c.weight for c in split.children] == [1.0, 1.0, 1.0]


def test_split_on_stack_target_keeps_the_stack():
	inner = Stack("h", [leaf("art"), leaf("details")])
	root = bars(inner)
	engine = make_engine(root)
	engine.act_add_stack(inner, "h", 2)
	assert kinds(root).count("art") == 1 and kinds(root).count("details") == 1
	assert root.children[1].children[0] is inner


# -- drag-and-drop moves -------------------------------------------------------

def test_move_within_stack_reorders_and_keeps_sizes():
	a, b, c = leaf("art"), leaf("details"), leaf("lyrics")
	a.weight, b.weight, c.weight = 1.0, 2.0, 3.0
	root = Stack("h", [a, b, c])
	engine = make_engine(root)
	engine.act_move_widget(a, c, "r")
	assert root.children == [b, c, a]
	assert [n.weight for n in root.children] == [2.0, 3.0, 1.0]


def test_move_across_stacks_inserts_and_removes_source_cell():
	art, details = leaf("art"), leaf("details")
	right = Stack("v", [art, details])
	tracks = leaf("tracklist")
	body = Stack("h", [tracks, right])
	root = bars(body)
	engine = make_engine(root)
	engine.act_move_widget(art, tracks, "b")
	left = body.children[0]
	assert isinstance(left, Stack) and left.orient == "v"
	assert kinds(left) == ["tracklist", "art"]
	# The right column lost its only other member and collapsed to Details.
	assert body.children[1] is details
	assert kinds(root).count("art") == 1


def test_move_out_of_tab_page_leaves_empty_page():
	page = leaf("art")
	tabs = TabStack([page, leaf("details")])
	tracks = leaf("tracklist")
	root = Stack("h", [tracks, tabs])
	engine = make_engine(root)
	engine.act_move_widget(page, tracks, "l")
	assert tabs.children[0] is page and page.widget is None
	assert kinds(root) == ["art", "tracklist", None, "details"]


def side_panels_layout():
	"""Columns[Rows[Folder Navigator, Playlist List], Tracklist, Art Box]."""
	panels = Stack("v", [leaf("folder_nav"), leaf("playlist_list")])
	tracks, art = leaf("tracklist"), leaf("art")
	body = Stack("h", [panels, tracks, art])
	return bars(body), body, panels, tracks, art


def test_simulated_move_matches_real_move_and_leaves_tree_alone():
	root, body, panels, tracks, art = side_panels_layout()
	engine = make_engine(root)
	before = tree_signature(root)
	preview = engine._simulate_move(root, panels.children[0], art, "r")
	assert tree_signature(root) == before
	assert engine.slots[0] is root
	engine.act_move_widget(panels.children[0], art, "r")
	assert tree_signature(engine.slots[0]) == tree_signature(preview)
	# The emptied Rows collapsed to Playlist List; Folder Navigator is last.
	assert kinds(body) == ["playlist_list", "tracklist", "art", "folder_nav"]


def test_edge_drop_beside_its_current_spot_is_a_no_op():
	root, body, panels, tracks, art = side_panels_layout()
	engine = make_engine(root)
	engine.widget_drag = art
	assert engine._drop_is_noop(root, tracks, "r")
	assert not engine._drop_is_noop(root, tracks, "l")
	assert not engine._drop_is_noop(root, tracks, "b")


def test_edge_drop_across_axis_stacks_without_adding_cells():
	root, body, panels, tracks, art = side_panels_layout()
	engine = make_engine(root)
	engine.act_move_widget(art, tracks, "b")
	column = body.children[1]
	assert isinstance(column, Stack) and column.orient == "v"
	assert kinds(column) == ["tracklist", "art"]
	assert len(list(iter_leaves(root))) == 6


def test_drop_zone_bands():
	cell = leaf("tracklist")
	engine = make_engine(cell)
	assert engine._drop_zone(cell, 500, 300) == "c"
	assert engine._drop_zone(cell, 10, 300) == "l"
	assert engine._drop_zone(cell, 990, 300) == "r"
	assert engine._drop_zone(cell, 500, 10) == "t"
	assert engine._drop_zone(cell, 500, 590) == "b"
	# Edge bands are capped, so the middle of a big cell stays a swap.
	assert engine._drop_zone(cell, 150, 300) == "c"


# -- tabs ----------------------------------------------------------------------

def test_tab_add_remove_move_track_selection():
	a, b = leaf("art"), leaf("details")
	tabs = TabStack([a, b], active=1)
	engine = make_engine(Stack("h", [leaf("tracklist"), tabs]))
	engine.act_add_tab(tabs, 0)
	assert len(tabs.children) == 3 and tabs.active == 1
	assert tabs.children[1].widget is None
	engine.act_move_tab(tabs, 1, 1)
	assert tabs.children[2].widget is None and tabs.active == 2
	engine.act_remove_tab(tabs, 0)
	assert tabs.children[0] is b and tabs.active == 1
	engine.act_remove_tab(tabs, 1)
	engine.act_remove_tab(tabs, 0)  # refuses to drop the last page
	assert tabs.children == [b] and tabs.active == 0


# -- overlay text and menu previews -----------------------------------------------

def test_breadcrumb_and_ancestors():
	art = leaf("art")
	right = Stack("v", [art, leaf("details")])
	root = bars(Stack("h", [leaf("tracklist"), right]))
	engine = make_engine(root)
	assert ancestors(root, art) == [root, root.children[1], right]
	assert engine._breadcrumb(root, art) == "Rows 2/3  ›  Columns 2/2  ›  Rows 1/2  ›  Art Box"


def test_menu_previews_point_at_the_node_that_changes():
	art = leaf("art")
	right = Stack("v", [art, leaf("details")])
	body = Stack("h", [leaf("tracklist"), right])
	root = bars(body)
	engine = make_engine(root)
	engine.menu_target = art
	assert engine._pv_remove_stack()[1] is right
	# Width locks resolve up to the column inside the horizontal stack.
	assert engine._pv_lock("h")[1] is right
	assert engine._pv_lock("v")[1] is art
	assert engine.remove_stack_label() == "Remove Rows (2)"
	engine.menu_target = body.children[0]
	assert engine.remove_stack_label() == "Remove Columns (2)"
	engine.menu_target = root.children[0]
	assert engine.remove_stack_label() == "Remove Whole Layout…"
	assert find_parent(root, art) is right


def test_hint_rows_wrap_at_separators_only():
	engine = make_engine(leaf("art"))
	engine.ddt = SimpleNamespace(get_text_w=lambda text, font: len(text) * 7)
	parts = ["Right-click a cell to edit", "Drag a widget to move it", "Esc to finish"]
	row = HINT_SEP.join(parts)
	assert engine._wrap_at_separators(row, 12, len(row) * 7) == [row]
	two = engine._wrap_at_separators(row, 12, len(HINT_SEP.join(parts[:2])) * 7)
	assert two == [HINT_SEP.join(parts[:2]), parts[2]]
	# A part wider than the space still gets its own (ellipsized) line.
	assert engine._wrap_at_separators(row, 12, 10) == parts
	crumb = CRUMB_SEP.join(["Rows 2/3", "Columns 1/2", "Tracklist"])
	assert engine._wrap_at_separators(crumb, 211, 100) == ["Rows 2/3", "Columns 1/2", "Tracklist"]
