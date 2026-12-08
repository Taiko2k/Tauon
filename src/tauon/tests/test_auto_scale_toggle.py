from types import SimpleNamespace

from tauon.t_modules import t_main
from tauon.t_modules.t_main import Over


def test_auto_scale_switch_uses_main_window(monkeypatch) -> None:
	# Toggling Auto scale in settings crashed: Over has no t_window (#2483)
	calls = []
	monkeypatch.setattr(t_main, "auto_scale", lambda bag, window: calls.append((bag, window)))
	over = Over.__new__(Over)
	over.bag = object()
	over.prefs = SimpleNamespace(x_scale=False)
	over.gui = SimpleNamespace(update_layout=False)
	over.tauon = SimpleNamespace(t_window="main window")

	over.toggle_x_scale()

	assert over.prefs.x_scale
	assert calls == [(over.bag, "main window")]
	assert over.gui.update_layout
