// Candy Factory's sky, painted by shaders on SDL's OpenGL renderer.
//
// The same picture t_aero._paint_sky paints with Pillow (that stays the
// fallback for every other renderer): a gradient with three glows and three
// light ribbons added, then the frost: the sky with its bokeh, blurred and
// saturated. Both are drawn at the sky's low resolution into SDL textures the
// rest of the skin samples as before.
//
// SDL caches its GL state, so the calls here flush SDL first and put back
// every binding and switch they change.

#include "native_sky.h"

#include <SDL3/SDL.h>
#define GL_SILENCE_DEPRECATION
#include <SDL3/SDL_opengl.h>

#include <cmath>
#include <cstring>
#include <string>

namespace {

// The parameter block t_aero builds (Aero._sky_gl_params), in floats
constexpr int kStopT = 0;        // 3 stop positions
constexpr int kStopC = 3;        // 3 x rgb
constexpr int kBloom = 12;       // 3 x (cx, cy, radius, 0), sky pixels
constexpr int kBloomC = 24;      // 3 x rgb, already scaled by strength
constexpr int kRib = 33;         // 3 x (amplitude, base, phase, frequency)
constexpr int kRibHalf = 45;     // 3 x (three stroke half widths, 0)
constexpr int kRibAlpha = 57;    // 3 x (three stroke alphas, 0)
constexpr int kRibC = 69;        // 3 x rgb
constexpr int kBokN = 78;        // bokeh count
constexpr int kBok = 79;         // 30 x (cx, cy, radius, alpha)
constexpr int kFrostSigma = 199;
constexpr int kSaturation = 200;
constexpr int kSkySigma = 201;
constexpr int kParamCount = 202;
constexpr int kMaxBokeh = 30;

struct GL {
	decltype(&glGetString) GetString;
	decltype(&glGetError) GetError;
	decltype(&glGetIntegerv) GetIntegerv;
	decltype(&glIsEnabled) IsEnabled;
	decltype(&glEnable) Enable;
	decltype(&glDisable) Disable;
	decltype(&glViewport) Viewport;
	decltype(&glBindTexture) BindTexture;
	decltype(&glGenTextures) GenTextures;
	decltype(&glDeleteTextures) DeleteTextures;
	decltype(&glTexImage2D) TexImage2D;
	decltype(&glTexParameteri) TexParameteri;
	decltype(&glBegin) Begin;
	decltype(&glEnd) End;
	decltype(&glVertex2f) Vertex2f;
	PFNGLACTIVETEXTUREPROC ActiveTexture;
	PFNGLCREATESHADERPROC CreateShader;
	PFNGLSHADERSOURCEPROC ShaderSource;
	PFNGLCOMPILESHADERPROC CompileShader;
	PFNGLGETSHADERIVPROC GetShaderiv;
	PFNGLGETSHADERINFOLOGPROC GetShaderInfoLog;
	PFNGLDELETESHADERPROC DeleteShader;
	PFNGLCREATEPROGRAMPROC CreateProgram;
	PFNGLATTACHSHADERPROC AttachShader;
	PFNGLLINKPROGRAMPROC LinkProgram;
	PFNGLGETPROGRAMIVPROC GetProgramiv;
	PFNGLGETPROGRAMINFOLOGPROC GetProgramInfoLog;
	PFNGLDELETEPROGRAMPROC DeleteProgram;
	PFNGLUSEPROGRAMPROC UseProgram;
	PFNGLGETUNIFORMLOCATIONPROC GetUniformLocation;
	PFNGLUNIFORM1IPROC Uniform1i;
	PFNGLUNIFORM1FPROC Uniform1f;
	PFNGLUNIFORM2FPROC Uniform2f;
	PFNGLUNIFORM1FVPROC Uniform1fv;
	PFNGLUNIFORM3FVPROC Uniform3fv;
	PFNGLUNIFORM4FVPROC Uniform4fv;
	PFNGLGENFRAMEBUFFERSPROC GenFramebuffers;
	PFNGLBINDFRAMEBUFFERPROC BindFramebuffer;
	PFNGLFRAMEBUFFERTEXTURE2DPROC FramebufferTexture2D;
	PFNGLCHECKFRAMEBUFFERSTATUSPROC CheckFramebufferStatus;
	PFNGLDELETEFRAMEBUFFERSPROC DeleteFramebuffers;
};

GL gl{};
bool gl_loaded = false;

// Programs, the framebuffer and three working textures at the sky's size
GLuint prog_base = 0;
GLuint prog_bokeh = 0;
GLuint prog_blur = 0;
GLuint framebuffer = 0;
GLuint work[3] = {0, 0, 0};  // base sky, sky + bokeh, half-blurred
int work_w = 0;
int work_h = 0;
// Targets already found complete, so a frame doesn't ask again
GLuint complete[5] = {0, 0, 0, 0, 0};

// Uniform locations, looked up once after linking
struct {
	GLint size, stop_t, stop_c, bloom, bloom_c, rib, rib_half, rib_alpha, rib_c;
} u_base;
struct {
	GLint src, size, bok_n, bok;
} u_bokeh;
struct {
	GLint src, size, dir, sigma, sat;
} u_blur;

template<typename T>
bool load(T& slot, const char* name, const char* fallback = nullptr) {
	slot = reinterpret_cast<T>(SDL_GL_GetProcAddress(name));
	if (slot == nullptr && fallback != nullptr) {
		slot = reinterpret_cast<T>(SDL_GL_GetProcAddress(fallback));
	}
	return slot != nullptr;
}

bool load_gl(std::string& error) {
	if (gl_loaded) return true;
	bool ok = true;
	ok &= load(gl.GetString, "glGetString");
	ok &= load(gl.GetError, "glGetError");
	ok &= load(gl.GetIntegerv, "glGetIntegerv");
	ok &= load(gl.IsEnabled, "glIsEnabled");
	ok &= load(gl.Enable, "glEnable");
	ok &= load(gl.Disable, "glDisable");
	ok &= load(gl.Viewport, "glViewport");
	ok &= load(gl.BindTexture, "glBindTexture");
	ok &= load(gl.GenTextures, "glGenTextures");
	ok &= load(gl.DeleteTextures, "glDeleteTextures");
	ok &= load(gl.TexImage2D, "glTexImage2D");
	ok &= load(gl.TexParameteri, "glTexParameteri");
	ok &= load(gl.Begin, "glBegin");
	ok &= load(gl.End, "glEnd");
	ok &= load(gl.Vertex2f, "glVertex2f");
	ok &= load(gl.ActiveTexture, "glActiveTexture", "glActiveTextureARB");
	ok &= load(gl.CreateShader, "glCreateShader");
	ok &= load(gl.ShaderSource, "glShaderSource");
	ok &= load(gl.CompileShader, "glCompileShader");
	ok &= load(gl.GetShaderiv, "glGetShaderiv");
	ok &= load(gl.GetShaderInfoLog, "glGetShaderInfoLog");
	ok &= load(gl.DeleteShader, "glDeleteShader");
	ok &= load(gl.CreateProgram, "glCreateProgram");
	ok &= load(gl.AttachShader, "glAttachShader");
	ok &= load(gl.LinkProgram, "glLinkProgram");
	ok &= load(gl.GetProgramiv, "glGetProgramiv");
	ok &= load(gl.GetProgramInfoLog, "glGetProgramInfoLog");
	ok &= load(gl.DeleteProgram, "glDeleteProgram");
	ok &= load(gl.UseProgram, "glUseProgram");
	ok &= load(gl.GetUniformLocation, "glGetUniformLocation");
	ok &= load(gl.Uniform1i, "glUniform1i");
	ok &= load(gl.Uniform1f, "glUniform1f");
	ok &= load(gl.Uniform2f, "glUniform2f");
	ok &= load(gl.Uniform1fv, "glUniform1fv");
	ok &= load(gl.Uniform3fv, "glUniform3fv");
	ok &= load(gl.Uniform4fv, "glUniform4fv");
	ok &= load(gl.GenFramebuffers, "glGenFramebuffers", "glGenFramebuffersEXT");
	ok &= load(gl.BindFramebuffer, "glBindFramebuffer", "glBindFramebufferEXT");
	ok &= load(gl.FramebufferTexture2D, "glFramebufferTexture2D", "glFramebufferTexture2DEXT");
	ok &= load(gl.CheckFramebufferStatus, "glCheckFramebufferStatus", "glCheckFramebufferStatusEXT");
	ok &= load(gl.DeleteFramebuffers, "glDeleteFramebuffers", "glDeleteFramebuffersEXT");
	if (!ok) {
		error = "missing OpenGL functions";
		return false;
	}
	gl_loaded = true;
	return true;
}

// GLSL 1.20: SDL's renderer runs on an OpenGL 2.1 compatibility context, which
// on macOS is the legacy profile. The quad comes from glBegin, so none of
// SDL's vertex array state is touched.
const char* kVertex = R"(#version 120
void main() { gl_Position = gl_Vertex; }
)";

// The sky: gradient, glows and ribbons, added and clamped. gl_FragCoord is the
// pixel centre in sky pixels, y down (SDL keeps a texture's top row first).
const char* kBaseFragment = R"(#version 120
uniform vec2 u_size;
uniform float u_stop_t[3];
uniform vec3 u_stop_c[3];
uniform vec4 u_bloom[3];
uniform vec3 u_bloom_c[3];
uniform vec4 u_rib[3];
uniform vec4 u_rib_half[3];
uniform vec4 u_rib_alpha[3];
uniform vec3 u_rib_c[3];

// How much of a pixel a band of half width h, d from its centre, covers
float cover(float d, float h) {
	return clamp(min(0.5, d + h) - max(-0.5, d - h), 0.0, 1.0);
}

void main() {
	vec2 p = gl_FragCoord.xy;
	float t = p.y / u_size.y;
	vec3 c;
	if (t <= u_stop_t[1]) {
		c = mix(u_stop_c[0], u_stop_c[1], clamp((t - u_stop_t[0]) / (u_stop_t[1] - u_stop_t[0]), 0.0, 1.0));
	} else {
		c = mix(u_stop_c[1], u_stop_c[2], clamp((t - u_stop_t[1]) / (u_stop_t[2] - u_stop_t[1]), 0.0, 1.0));
	}
	for (int i = 0; i < 3; ++i) {
		c += u_bloom_c[i] * max(0.0, 1.0 - distance(p, u_bloom[i].xy) / u_bloom[i].z);
	}
	for (int k = 0; k < 3; ++k) {
		vec4 r = u_rib[k];
		float a1 = p.x * r.w + r.z;
		float a2 = p.x * r.w * 2.3 - r.z * 1.3;
		float y = r.y + sin(a1) * r.x + sin(a2) * r.x * 0.35 - p.x * 0.14;
		float slope = cos(a1) * r.x * r.w + cos(a2) * r.x * 0.35 * r.w * 2.3 - 0.14;
		// Distance across the stroke, not straight down
		float d = abs(p.y - y) / sqrt(1.0 + slope * slope);
		float v = u_rib_alpha[k].x * cover(d, u_rib_half[k].x)
			+ u_rib_alpha[k].y * cover(d, u_rib_half[k].y)
			+ u_rib_alpha[k].z * cover(d, u_rib_half[k].z);
		c += u_rib_c[k] * v;
	}
	gl_FragColor = vec4(clamp(c, 0.0, 1.0), 1.0);
}
)";

// The sky with its bokeh discs added, for the frost
const char* kBokehFragment = R"(#version 120
uniform sampler2D u_src;
uniform vec2 u_size;
uniform vec4 u_bok[30];
uniform int u_bok_n;

// _bokeh_profile's stops, by the distance from the centre (0-1)
float profile(float v) {
	v = min(v, 1.0);
	if (v < 0.72) return mix(0.26, 0.15, v / 0.72);
	if (v < 0.9) return mix(0.15, 0.55, (v - 0.72) / 0.18);
	return mix(0.55, 0.0, (v - 0.9) / 0.1);
}

void main() {
	vec2 p = gl_FragCoord.xy;
	vec3 c = texture2D(u_src, p / u_size).rgb;
	float b = 0.0;
	for (int i = 0; i < 30; ++i) {
		if (i >= u_bok_n) break;
		vec4 q = u_bok[i];
		float rho = distance(p, q.xy) / q.z;
		if (rho < 1.0) b += profile(rho * 48.0 / 47.0) * q.w;
	}
	gl_FragColor = vec4(clamp(c + min(b, 1.0), 0.0, 1.0), 1.0);
}
)";

// One direction of a Gaussian blur, clamped at the edges; the frost's second
// pass also saturates (Pillow's convert matrix)
const char* kBlurFragment = R"(#version 120
uniform sampler2D u_src;
uniform vec2 u_size;
uniform vec2 u_dir;
uniform float u_sigma;
uniform float u_sat;

void main() {
	vec2 p = gl_FragCoord.xy;
	int radius = int(min(ceil(u_sigma * 3.0), 32.0));
	float k = -0.5 / (u_sigma * u_sigma);
	vec3 acc = vec3(0.0);
	float total = 0.0;
	// A dynamic bound: a fixed one gets unrolled, which is slow to compile
	for (int i = -radius; i <= radius; ++i) {
		float w = exp(float(i * i) * k);
		acc += w * texture2D(u_src, (p + u_dir * float(i)) / u_size).rgb;
		total += w;
	}
	vec3 c = acc / total;
	if (u_sat != 1.0) {
		float s = u_sat;
		c = vec3(
			(0.213 + 0.787 * s) * c.r + (0.715 - 0.715 * s) * c.g + (0.072 - 0.072 * s) * c.b,
			(0.213 - 0.213 * s) * c.r + (0.715 + 0.285 * s) * c.g + (0.072 - 0.072 * s) * c.b,
			(0.213 - 0.213 * s) * c.r + (0.715 - 0.715 * s) * c.g + (0.072 + 0.928 * s) * c.b);
	}
	gl_FragColor = vec4(clamp(c, 0.0, 1.0), 1.0);
}
)";

GLuint compile(GLenum type, const char* source, std::string& error) {
	GLuint shader = gl.CreateShader(type);
	gl.ShaderSource(shader, 1, &source, nullptr);
	gl.CompileShader(shader);
	GLint ok = 0;
	gl.GetShaderiv(shader, GL_COMPILE_STATUS, &ok);
	if (!ok) {
		char log[1024] = {};
		gl.GetShaderInfoLog(shader, sizeof(log) - 1, nullptr, log);
		error = std::string("shader compile failed: ") + log;
		gl.DeleteShader(shader);
		return 0;
	}
	return shader;
}

GLuint link(const char* fragment, std::string& error) {
	GLuint vs = compile(GL_VERTEX_SHADER, kVertex, error);
	if (vs == 0) return 0;
	GLuint fs = compile(GL_FRAGMENT_SHADER, fragment, error);
	if (fs == 0) {
		gl.DeleteShader(vs);
		return 0;
	}
	GLuint program = gl.CreateProgram();
	gl.AttachShader(program, vs);
	gl.AttachShader(program, fs);
	gl.LinkProgram(program);
	// Flagged for deletion; they go with the program
	gl.DeleteShader(vs);
	gl.DeleteShader(fs);
	GLint ok = 0;
	gl.GetProgramiv(program, GL_LINK_STATUS, &ok);
	if (!ok) {
		char log[1024] = {};
		gl.GetProgramInfoLog(program, sizeof(log) - 1, nullptr, log);
		error = std::string("shader link failed: ") + log;
		gl.DeleteProgram(program);
		return 0;
	}
	return program;
}

void release() {
	if (!gl_loaded || SDL_GL_GetCurrentContext() == nullptr) return;
	for (GLuint* program : {&prog_base, &prog_bokeh, &prog_blur}) {
		if (*program != 0) gl.DeleteProgram(*program);
		*program = 0;
	}
	if (framebuffer != 0) gl.DeleteFramebuffers(1, &framebuffer);
	framebuffer = 0;
	if (work[0] != 0) gl.DeleteTextures(3, work);
	work[0] = work[1] = work[2] = 0;
	work_w = work_h = 0;
	for (GLuint& name : complete) name = 0;
}

void find_uniforms() {
	auto at = [](GLuint program, const char* name) { return gl.GetUniformLocation(program, name); };
	u_base = {at(prog_base, "u_size"), at(prog_base, "u_stop_t"), at(prog_base, "u_stop_c"),
		at(prog_base, "u_bloom"), at(prog_base, "u_bloom_c"), at(prog_base, "u_rib"),
		at(prog_base, "u_rib_half"), at(prog_base, "u_rib_alpha"), at(prog_base, "u_rib_c")};
	u_bokeh = {at(prog_bokeh, "u_src"), at(prog_bokeh, "u_size"), at(prog_bokeh, "u_bok_n"), at(prog_bokeh, "u_bok")};
	u_blur = {at(prog_blur, "u_src"), at(prog_blur, "u_size"), at(prog_blur, "u_dir"),
		at(prog_blur, "u_sigma"), at(prog_blur, "u_sat")};
}

// Everything the passes change, put back afterwards so SDL's cached GL state
// still holds
struct SavedState {
	GLint framebuffer = 0;
	GLint viewport[4] = {0, 0, 0, 0};
	GLint program = 0;
	GLint active_texture = GL_TEXTURE0;
	GLint texture0 = 0;
	GLboolean blend = GL_FALSE;
	GLboolean scissor = GL_FALSE;
	GLboolean depth = GL_FALSE;
	GLboolean cull = GL_FALSE;

	void save() {
		gl.GetIntegerv(GL_FRAMEBUFFER_BINDING, &framebuffer);
		gl.GetIntegerv(GL_VIEWPORT, viewport);
		gl.GetIntegerv(GL_CURRENT_PROGRAM, &program);
		gl.GetIntegerv(GL_ACTIVE_TEXTURE, &active_texture);
		gl.ActiveTexture(GL_TEXTURE0);
		gl.GetIntegerv(GL_TEXTURE_BINDING_2D, &texture0);
		blend = gl.IsEnabled(GL_BLEND);
		scissor = gl.IsEnabled(GL_SCISSOR_TEST);
		depth = gl.IsEnabled(GL_DEPTH_TEST);
		cull = gl.IsEnabled(GL_CULL_FACE);
	}

	void restore() const {
		auto set = [](GLenum cap, GLboolean on) { on ? gl.Enable(cap) : gl.Disable(cap); };
		set(GL_BLEND, blend);
		set(GL_SCISSOR_TEST, scissor);
		set(GL_DEPTH_TEST, depth);
		set(GL_CULL_FACE, cull);
		gl.ActiveTexture(GL_TEXTURE0);
		gl.BindTexture(GL_TEXTURE_2D, static_cast<GLuint>(texture0));
		gl.ActiveTexture(static_cast<GLenum>(active_texture));
		gl.UseProgram(static_cast<GLuint>(program));
		gl.Viewport(viewport[0], viewport[1], viewport[2], viewport[3]);
		gl.BindFramebuffer(GL_FRAMEBUFFER, static_cast<GLuint>(framebuffer));
	}
};

bool ensure_work_textures(int w, int h) {
	if (work[0] != 0 && work_w == w && work_h == h) return true;
	if (work[0] != 0) gl.DeleteTextures(3, work);
	for (GLuint& name : complete) name = 0;
	gl.GenTextures(3, work);
	for (GLuint texture : work) {
		gl.BindTexture(GL_TEXTURE_2D, texture);
		gl.TexImage2D(GL_TEXTURE_2D, 0, GL_RGBA8, w, h, 0, GL_RGBA, GL_UNSIGNED_BYTE, nullptr);
		gl.TexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
		gl.TexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
		gl.TexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
		gl.TexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
	}
	work_w = w;
	work_h = h;
	return true;
}

bool draw_into(GLuint texture, int w, int h) {
	gl.FramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, texture, 0);
	bool known = false;
	for (GLuint name : complete) known = known || name == texture;
	if (!known) {
		if (gl.CheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) return false;
		// SDL may hand a deleted texture's name to a new one: keep the newest
		for (int i = 4; i > 0; --i) complete[i] = complete[i - 1];
		complete[0] = texture;
	}
	gl.Viewport(0, 0, w, h);
	gl.Begin(GL_QUADS);
	gl.Vertex2f(-1.0f, -1.0f);
	gl.Vertex2f(1.0f, -1.0f);
	gl.Vertex2f(1.0f, 1.0f);
	gl.Vertex2f(-1.0f, 1.0f);
	gl.End();
	return true;
}

void bind_source(GLuint program, GLint src, GLint size, GLuint texture, int w, int h) {
	gl.UseProgram(program);
	gl.BindTexture(GL_TEXTURE_2D, texture);
	gl.Uniform1i(src, 0);
	gl.Uniform2f(size, static_cast<float>(w), static_cast<float>(h));
}

bool blur(GLuint source, GLuint target, int w, int h, float dx, float dy, float sigma, float saturation) {
	bind_source(prog_blur, u_blur.src, u_blur.size, source, w, h);
	gl.Uniform2f(u_blur.dir, dx, dy);
	gl.Uniform1f(u_blur.sigma, std::fmax(sigma, 0.05f));
	gl.Uniform1f(u_blur.sat, saturation);
	return draw_into(target, w, h);
}

// The GL name of an SDL texture, or 0 if it isn't a plain 2D OpenGL texture
GLuint gl_texture(SDL_Texture* texture) {
	const SDL_PropertiesID properties = SDL_GetTextureProperties(texture);
	const Sint64 target = SDL_GetNumberProperty(properties, SDL_PROP_TEXTURE_OPENGL_TEXTURE_TARGET_NUMBER, 0);
	if (target != GL_TEXTURE_2D) return 0;
	return static_cast<GLuint>(SDL_GetNumberProperty(properties, SDL_PROP_TEXTURE_OPENGL_TEXTURE_NUMBER, 0));
}

SDL_Renderer* renderer_from(PyObject* value) {
	if (!PyCapsule_CheckExact(value)) {
		PyErr_SetString(PyExc_TypeError, "renderer must be an opaque native handle");
		return nullptr;
	}
	return static_cast<SDL_Renderer*>(PyCapsule_GetPointer(value, "tauon_native.Renderer"));
}

SDL_Texture* texture_from(PyObject* value) {
	if (!PyCapsule_CheckExact(value)) {
		PyErr_SetString(PyExc_TypeError, "texture must be an opaque native handle");
		return nullptr;
	}
	return static_cast<SDL_Texture*>(PyCapsule_GetPointer(value, "tauon_native.Texture"));
}

PyObject* error_or_none(const std::string& error) {
	if (error.empty()) Py_RETURN_NONE;
	return PyUnicode_FromString(error.c_str());
}

// gl_sky_init(renderer) -> None when ready, else why not (a str)
PyObject* native_gl_sky_init(PyObject*, PyObject* value) {
	SDL_Renderer* renderer = renderer_from(value);
	if (renderer == nullptr) return nullptr;
	std::string error;
	const char* name = SDL_GetRendererName(renderer);
	if (name == nullptr || std::strcmp(name, "opengl") != 0) {
		error = std::string("renderer is ") + (name ? name : "unknown") + ", not opengl";
		return error_or_none(error);
	}
	if (SDL_GL_GetCurrentContext() == nullptr) return error_or_none("no current OpenGL context");
	SDL_FlushRenderer(renderer);
	if (!load_gl(error)) return error_or_none(error);
	if (prog_base != 0) Py_RETURN_NONE;
	SavedState state;
	state.save();
	prog_base = link(kBaseFragment, error);
	if (prog_base != 0) prog_bokeh = link(kBokehFragment, error);
	if (prog_bokeh != 0) prog_blur = link(kBlurFragment, error);
	if (prog_blur != 0) {
		find_uniforms();
		gl.GenFramebuffers(1, &framebuffer);
	}
	state.restore();
	if (prog_blur == 0 || framebuffer == 0) {
		if (error.empty()) error = "no framebuffer";
		release();
	}
	return error_or_none(error);
}

// gl_sky_render(renderer, sky, frost, width, height, params) -> None, or an
// error (a str) after which the caller should fall back to Pillow
PyObject* native_gl_sky_render(PyObject*, PyObject* args) {
	PyObject* renderer_value = nullptr;
	PyObject* sky_value = nullptr;
	PyObject* frost_value = nullptr;
	int w = 0;
	int h = 0;
	PyObject* params_value = nullptr;
	if (!PyArg_ParseTuple(args, "OOOiiO", &renderer_value, &sky_value, &frost_value, &w, &h, &params_value)) {
		return nullptr;
	}
	SDL_Renderer* renderer = renderer_from(renderer_value);
	SDL_Texture* sky = texture_from(sky_value);
	SDL_Texture* frost = texture_from(frost_value);
	if (renderer == nullptr || sky == nullptr || frost == nullptr) return nullptr;
	PyObject* fast = PySequence_Fast(params_value, "params must be a sequence");
	if (fast == nullptr) return nullptr;
	if (PySequence_Fast_GET_SIZE(fast) != kParamCount) {
		Py_DECREF(fast);
		PyErr_Format(PyExc_ValueError, "params must hold %d floats", kParamCount);
		return nullptr;
	}
	float p[kParamCount];
	for (int i = 0; i < kParamCount; ++i) {
		p[i] = static_cast<float>(PyFloat_AsDouble(PySequence_Fast_GET_ITEM(fast, i)));
	}
	Py_DECREF(fast);
	if (PyErr_Occurred()) return nullptr;
	if (prog_blur == 0) return error_or_none("not initialised");
	if (w <= 0 || h <= 0) return error_or_none("empty sky");

	const GLuint sky_gl = gl_texture(sky);
	const GLuint frost_gl = gl_texture(frost);
	if (sky_gl == 0 || frost_gl == 0) return error_or_none("textures are not 2D OpenGL textures");

	// SDL's queued drawing goes out first; ours runs between its batches
	SDL_FlushRenderer(renderer);
	SavedState state;
	state.save();
	while (gl.GetError() != GL_NO_ERROR) {
	}
	gl.Disable(GL_BLEND);
	gl.Disable(GL_SCISSOR_TEST);
	gl.Disable(GL_DEPTH_TEST);
	gl.Disable(GL_CULL_FACE);
	ensure_work_textures(w, h);
	gl.BindFramebuffer(GL_FRAMEBUFFER, framebuffer);

	bool ok = true;
	// The sky
	gl.UseProgram(prog_base);
	gl.Uniform2f(u_base.size, static_cast<float>(w), static_cast<float>(h));
	gl.Uniform1fv(u_base.stop_t, 3, p + kStopT);
	gl.Uniform3fv(u_base.stop_c, 3, p + kStopC);
	gl.Uniform4fv(u_base.bloom, 3, p + kBloom);
	gl.Uniform3fv(u_base.bloom_c, 3, p + kBloomC);
	gl.Uniform4fv(u_base.rib, 3, p + kRib);
	gl.Uniform4fv(u_base.rib_half, 3, p + kRibHalf);
	gl.Uniform4fv(u_base.rib_alpha, 3, p + kRibAlpha);
	gl.Uniform3fv(u_base.rib_c, 3, p + kRibC);
	ok = ok && draw_into(work[0], w, h);

	// Frost: with its bokeh, blurred across then down and saturated
	bind_source(prog_bokeh, u_bokeh.src, u_bokeh.size, work[0], w, h);
	const int bokeh = static_cast<int>(std::fmin(std::fmax(p[kBokN], 0.0f), static_cast<float>(kMaxBokeh)));
	gl.Uniform1i(u_bokeh.bok_n, bokeh);
	gl.Uniform4fv(u_bokeh.bok, kMaxBokeh, p + kBok);
	ok = ok && draw_into(work[1], w, h);
	ok = ok && blur(work[1], work[2], w, h, 1.0f, 0.0f, p[kFrostSigma], 1.0f);
	ok = ok && blur(work[2], frost_gl, w, h, 0.0f, 1.0f, p[kFrostSigma], p[kSaturation]);

	// The sky shown, softened a little for its stretch to the window
	ok = ok && blur(work[0], work[1], w, h, 1.0f, 0.0f, p[kSkySigma], 1.0f);
	ok = ok && blur(work[1], sky_gl, w, h, 0.0f, 1.0f, p[kSkySigma], 1.0f);

	gl.FramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, 0, 0);
	const GLenum gl_error = gl.GetError();
	state.restore();
	if (!ok) return error_or_none("framebuffer incomplete");
	if (gl_error != GL_NO_ERROR) {
		return error_or_none("OpenGL error " + std::to_string(static_cast<unsigned>(gl_error)));
	}
	Py_RETURN_NONE;
}

// gl_sky_release(): drop the programs and textures (call with the renderer's
// context current, as after a render target reset)
PyObject* native_gl_sky_release(PyObject*, PyObject*) {
	release();
	Py_RETURN_NONE;
}

PyMethodDef native_sky_methods[] = {
	{"gl_sky_init", native_gl_sky_init, METH_O, nullptr},
	{"gl_sky_render", native_gl_sky_render, METH_VARARGS, nullptr},
	{"gl_sky_release", native_gl_sky_release, METH_NOARGS, nullptr},
	{nullptr, nullptr, 0, nullptr},
};

}  // namespace

int add_native_sky_methods(PyObject* module) {
	return PyModule_AddFunctions(module, native_sky_methods);
}
