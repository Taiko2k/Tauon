#pragma once

#define PY_SSIZE_T_CLEAN
#include <Python.h>

// Dragging tracks out to other apps on Windows (#562): windows_drag_start
int add_native_windows_drag_methods(PyObject* module);
