#pragma once

#define PY_SSIZE_T_CLEAN
#include <Python.h>

// Candy Factory's sky on the OpenGL renderer: gl_sky_init, gl_sky_render, gl_sky_release
int add_native_sky_methods(PyObject* module);
