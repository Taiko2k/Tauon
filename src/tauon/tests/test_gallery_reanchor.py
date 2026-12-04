"""Gallery scroll keeps its place when the grid reflows (#2443)"""
from tauon.t_modules.t_gallery_prefetch import anchor_scroll, reanchor_scroll, scroll_anchor

SLIDE = 50
PITCH = 250.0


def test_top_stays_at_top() -> None:
	assert reanchor_scroll(-SLIDE, SLIDE, (4, PITCH), (8, PITCH)) == -SLIDE


def test_widening_keeps_top_album() -> None:
	# Row 10 of 4 starts at album 40, which is row 5 of 8
	scroll = 10 * PITCH - SLIDE
	assert reanchor_scroll(scroll, SLIDE, (4, PITCH), (8, PITCH)) == 5 * PITCH - SLIDE


def test_narrowing_keeps_top_album_and_part_row() -> None:
	# Halfway into row 5 of 8 (album 40) -> halfway into row 10 of 4
	scroll = 5.5 * PITCH - SLIDE
	assert reanchor_scroll(scroll, SLIDE, (8, PITCH), (4, PITCH)) == 10.5 * PITCH - SLIDE


def test_pitch_change_scales_offset() -> None:
	scroll = 3.25 * PITCH - SLIDE
	assert reanchor_scroll(scroll, SLIDE, (5, PITCH), (5, 2 * PITCH)) == 3.25 * 2 * PITCH - SLIDE


def test_unknown_layout_leaves_scroll() -> None:
	assert reanchor_scroll(1234.0, SLIDE, (0, 0.0), (5, PITCH)) == 1234.0


def test_kept_anchor_round_trips() -> None:
	# Album 60 at the top of 2 columns; 7 columns shows its row (from 56), and going
	# back with the kept anchor returns to 60 rather than 56
	scroll = 30 * PITCH - SLIDE
	anchor = scroll_anchor(scroll, SLIDE, (2, PITCH))
	assert anchor == (60, 0.0)
	assert scroll_anchor(anchor_scroll(anchor, SLIDE, (7, PITCH)), SLIDE, (7, PITCH)) == (56, 0.0)
	assert anchor_scroll(anchor, SLIDE, (2, PITCH)) == scroll
