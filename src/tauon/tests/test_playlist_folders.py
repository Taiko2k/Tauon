# Copyright © 2026, Tauon contributors

from tauon.t_modules.t_playlist_folders import MAX_DEPTH, PlaylistFolder, PlaylistFolders


def make(order: list[int]) -> PlaylistFolders:
	folders = PlaylistFolders()
	folders.sync(order)
	return folders


def test_first_sync_builds_flat_root() -> None:
	folders = make([1, 2, 3])
	assert folders.root == [1, 2, 3]
	assert not folders.sync([1, 2, 3])


def test_folder_moves_keep_dfs_order() -> None:
	folders = make([1, 2, 3, 4])
	f = folders.new_folder("F")
	assert folders.move(2, f)
	assert folders.move(3, f)
	assert folders.playlist_order() == [1, 4, 2, 3]
	assert folders.parent_of(2) is f
	assert folders.move_beside(f, 1, after=False)
	assert folders.playlist_order() == [2, 3, 1, 4]


def test_new_playlist_joins_folder_of_previous() -> None:
	folders = make([1, 2, 3])
	f = folders.new_folder("F", index=0)
	folders.move(1, f)
	folders.move(2, f)
	# A playlist inserted after 1 (e.g. a duplicate) lands in the same folder
	folders.sync([1, 9, 2, 3])
	assert f.children == [1, 9, 2]
	# Appended playlists go to the end of the root
	folders.sync([1, 9, 2, 3, 10])
	assert folders.root[-1] == 10
	assert folders.playlist_order() == [1, 9, 2, 3, 10]


def test_deleted_playlist_is_dropped() -> None:
	folders = make([1, 2, 3])
	f = folders.new_folder("F")
	folders.move(2, f)
	folders.sync(folders.playlist_order())
	folders.sync([1, 3])
	assert f.children == []
	assert folders.playlist_order() == [1, 3]


def test_outside_move_follows_neighbour() -> None:
	folders = make([1, 2, 3, 4])
	f = folders.new_folder("F", index=1)
	folders.move(2, f)
	folders.move(3, f)
	assert folders.playlist_order() == [1, 2, 3, 4]
	folders.sync([1, 2, 3, 4])
	# Playlist 4 dragged to just after 2 in the top bar joins the folder
	folders.sync([1, 2, 4, 3])
	assert f.children == [2, 4, 3]
	# Playlist 1 moved to the end leaves the root order intact otherwise
	folders.sync([2, 4, 3, 1])
	assert folders.root == [f, 1]


def test_nesting_depth_limit() -> None:
	folders = make([1])
	a = folders.new_folder("A")
	b = folders.new_folder("B", a)
	c = folders.new_folder("C", b)
	assert folders.level(c) == MAX_DEPTH
	assert folders.new_folder("D", c) is None
	d = folders.new_folder("D")
	e = folders.new_folder("E", d)
	assert e is not None
	# d holds two levels so it can only go one level down
	assert folders.move(d, a)
	assert not folders.move(d, b)
	# A folder can't be moved into itself or its descendants
	assert not folders.move(a, b)
	assert not folders.move(a, a)


def test_delete_folder_keeps_contents() -> None:
	folders = make([1, 2, 3])
	f = folders.new_folder("F", index=1)
	folders.move(2, f)
	folders.delete_folder(f)
	assert folders.root == [1, 2, 3]
	assert not folders.has_folders()


def test_rows_skip_collapsed() -> None:
	folders = make([1, 2, 3])
	f = folders.new_folder("F")
	folders.move(2, f)
	folders.move(3, f)
	rows = folders.rows()
	assert [(r.entry, r.depth) for r in rows] == [(1, 0), (f, 0), (2, 1), (3, 1)]
	assert rows[2].ancestors == (f,)
	f.collapsed = True
	assert [r.entry for r in folders.rows()] == [1, f]


def test_top_items_pinned_folder_replaces_contents() -> None:
	folders = make([1, 2, 3, 4])
	f = folders.new_folder("F", index=1)
	folders.move(2, f)
	g = folders.new_folder("G", f)
	folders.move(3, g)
	hidden = {4}
	assert folders.top_items(lambda u: u in hidden) == [1, 2, 3]
	g.pinned = True
	assert folders.top_items(lambda u: u in hidden) == [1, 2, g]
	f.pinned = True
	assert folders.top_items(lambda u: u in hidden) == [1, f]
	assert folders.pinned_folder_of(3) is f


def test_save_round_trip() -> None:
	folders = make([1, 2, 3])
	f = folders.new_folder("F")
	f.pinned = True
	f.colour = 3
	folders.move(2, f)
	sub = folders.new_folder("Sub", f)
	folders.move(3, sub)
	sub.collapsed = True

	loaded = PlaylistFolders()
	loaded.load(folders.to_saved())
	assert loaded.to_saved() == folders.to_saved()
	lf = loaded.root[1]
	assert isinstance(lf, PlaylistFolder)
	assert lf.pinned
	assert loaded.parent_of(3).title == "Sub"


def test_load_ignores_bad_data() -> None:
	folders = PlaylistFolders()
	folders.load(None)
	assert folders.root == []
	folders.load([1, 1, "x", {"title": "no uuid"}, {"uuid": 5, "children": [2, True]}])
	assert folders.playlist_order() == [1, 2]
