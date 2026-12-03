"""Candy Factory's GPU sky: painted into keyframe B whenever it moves, with
Pillow keyframes as the fallback."""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from tauon.t_modules import t_aero
from tauon.t_modules.t_aero import Aero


@pytest.fixture
def gl(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	state = SimpleNamespace(init_error=None, render_error=None, renders=[], released=0, created=0, destroyed=[])

	def create_texture(*_a) -> str:
		state.created += 1
		return f"tex{state.created}"

	def render(_r, sky, frost, w, h, params) -> str | None:
		state.renders.append((sky, frost, w, h, len(params)))
		return state.render_error

	monkeypatch.setattr(t_aero.sdl3, "gl_sky_init", lambda r: state.init_error, raising=False)
	monkeypatch.setattr(t_aero.sdl3, "gl_sky_render", render, raising=False)
	monkeypatch.setattr(t_aero.sdl3, "gl_sky_release", lambda: setattr(state, "released", state.released + 1), raising=False)
	monkeypatch.setattr(t_aero.sdl3, "create_texture", create_texture, raising=False)
	monkeypatch.setattr(t_aero.sdl3, "destroy_texture", lambda t: state.destroyed.append(t), raising=False)
	for name in ("set_texture_scale_mode", "set_texture_blend_mode"):
		monkeypatch.setattr(t_aero.sdl3, name, lambda *a: None, raising=False)
	return state


def make_aero() -> Aero:
	aero = Aero.__new__(Aero)
	aero.renderer = "renderer"
	aero.gui = SimpleNamespace(scale=1.0)
	aero.tauon = SimpleNamespace(window_size=[1000, 700])
	aero.h1, aero.h2, aero.acc = Aero.DEFAULT_PALETTE
	aero.mono = 0.0
	aero.oacc = Aero.ICE
	aero.sky_t = 3.0
	rnd = random.Random(7)
	aero.parts = [{"x": rnd.random(), "y": rnd.random(), "r": 20.0, "vy": 6, "ph": 1.0, "a": 0.5} for _ in range(30)]
	aero._misc = {}
	aero._key_a = aero._key_b = None
	aero._sky_size = (0, 0)
	aero._sky_dirty = True
	aero._sky_gen = 0
	aero._sky_job = None
	aero._in_backdrop = True
	aero.gpu_sky_enabled = True
	aero._gpu_sky = None
	aero.pillow = []
	aero._update_sky_keys = lambda lw, lh: aero.pillow.append((lw, lh))
	return aero


def test_paints_on_the_gpu_only_when_the_sky_moves(gl: SimpleNamespace) -> None:
	aero = make_aero()
	aero._prepare_sky()
	assert aero._gpu_sky
	assert gl.renders == [("tex1", "tex2", 200, 140, Aero.GL_SKY_PARAMS)]
	assert aero._key_b == ["tex1", "tex2"] and aero._key_a is None
	assert aero.frost_layers() == [("tex2", 1.0)]
	assert aero._is_frost(aero._key_b[1])
	assert not aero.sky_settling()
	# Still: nothing to paint
	aero._prepare_sky()
	assert len(gl.renders) == 1
	# Moved: painted again into the same textures
	aero._sky_dirty = True
	aero._prepare_sky()
	assert gl.renders[-1][:2] == ("tex1", "tex2")
	assert aero.pillow == []


def test_no_opengl_renderer_keeps_pillow(gl: SimpleNamespace) -> None:
	gl.init_error = "renderer is metal, not opengl"
	aero = make_aero()
	aero._prepare_sky()
	aero._prepare_sky()
	assert aero._gpu_sky is False
	assert gl.renders == []
	assert aero.pillow == [(200, 140), (200, 140)]


def test_a_failed_render_falls_back_to_pillow(gl: SimpleNamespace) -> None:
	gl.render_error = "framebuffer incomplete"
	aero = make_aero()
	aero._prepare_sky()
	assert aero._gpu_sky is False
	assert aero._key_b is None
	assert sorted(gl.destroyed) == ["tex1", "tex2"]
	assert aero.pillow == [(200, 140)]
	assert aero._sky_dirty


def test_turning_the_gpu_sky_off_starts_pillow_afresh(gl: SimpleNamespace) -> None:
	aero = make_aero()
	aero._prepare_sky()
	aero.gpu_sky_enabled = False
	aero._prepare_sky()
	assert aero._key_b is None
	assert aero._gpu_sky is None
	assert aero.pillow == [(200, 140)]


def test_params_match_the_layers() -> None:
	aero = make_aero()
	snap = aero._sky_snapshot()
	p = aero._sky_gl_params(200, 140, snap)
	layers = aero._sky_layers(200, 140, snap)
	assert len(p) == Aero.GL_SKY_PARAMS
	assert p[:3] == [t for t, _c in layers["stops"]]
	bokeh = layers["bokeh"]
	n = p[3 + 9 + 12 + 9 + 12 + 12 + 12 + 9]
	assert n == len(bokeh)
	left, top, d, a = bokeh[0]
	first = 3 + 9 + 12 + 9 + 12 + 12 + 12 + 9 + 1
	assert p[first:first + 4] == pytest.approx([left + d / 2, top + d / 2, d / 2, a])
	assert p[-3:] == pytest.approx([Aero.FROST_BLUR / Aero.SKY_DIV, Aero.FROST_SAT, Aero.SKY_SOFTEN])


def test_logs_the_chosen_painter_once(gl: SimpleNamespace, caplog: pytest.LogCaptureFixture) -> None:
	caplog.set_level("INFO")
	aero = make_aero()
	aero._prepare_sky()
	# A reset tries the GPU again, without saying so twice
	aero._gpu_sky = None
	aero._prepare_sky()
	gl.init_error = "renderer is metal, not opengl"
	aero._gpu_sky = None
	aero._prepare_sky()
	lines = [r.getMessage() for r in caplog.records if "Candy Factory" in r.getMessage()]
	assert lines == [
		"Candy Factory: sky painted on the GPU (OpenGL shaders)",
		"Candy Factory: sky painted on the CPU by Pillow (renderer is metal, not opengl)"]
