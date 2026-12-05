#pragma once

#define PY_SSIZE_T_CLEAN
#include <Python.h>

// Dragging tracks out to other apps on macOS (#562): macos_drag_arm,
// macos_drag_cancel, macos_drag_state
int add_native_macos_drag_methods(PyObject* module);
