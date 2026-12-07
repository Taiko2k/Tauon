from enum import IntEnum


class LoaderCommand(IntEnum):
	NONE = 0
	DONE = 1
	FOLDER = 2
	FILE = 3


class PlayerState(IntEnum):
	STOPPED = 0
	PLAYING = 1
	PAUSED = 2
	URL_STREAM = 3


class PlayingState(IntEnum):
	STOPPED = 0
	PLAYING = 1
	PAUSED = 2
	URL_STREAM = 3


class StopMode(IntEnum):
	OFF = 0
	TRACK = 1
	ALBUM = 2
	TRACK_PERSIST = 3
	ALBUM_PERSIST = 4


class Backend(IntEnum):
	NONE = 0
	GSTREAMER = 2
	PHAZOR = 4


class MiniModeMode(IntEnum):
	MINI = 0
	SQUARE = 1
	LARGE = 2
	SQUARE_LARGE = 3
	TAB = 4
	SLATE = 5
	SIGNAL = 6


class GuiMode(IntEnum):
	MAIN = 1
	MINI = 3


class QueueType(IntEnum):
	TRACK = 0
	ALBUM = 1


class TextAnchor(IntEnum):
	"""What the y given to TDraw.text() means."""
	LEGACY = 0    # Baseline about 13px (scaled) below y, the old convention
	BASELINE = 1  # y is the baseline
	CAP = 2       # y is the top of a capital H
	MIDDLE = 3    # y is where the middle of the capitals sits, to centre in a box
