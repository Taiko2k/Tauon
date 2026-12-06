// Drag tracks out of Tauon into other apps on Windows (#562).
//
// SDL can take drops but can't start a drag. The shell builds the data
// object (CF_HDROP plus its own formats) from a shell item array, and
// SHDoDragDrop runs OLE's modal drag loop with the shell's default source,
// which also draws the drag image. The loop blocks until the drop, so it runs
// with the GIL released; nothing here touches Python inside it.

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <ole2.h>
#include <shlobj.h>

#include "windows_drag.h"

#include <cstdint>
#include <string>
#include <vector>

namespace {

std::wstring wide_path(const char* utf8) {
	const int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8, -1, nullptr, 0);
	if (length <= 1) return {};
	std::wstring wide(static_cast<size_t>(length), L'\0');
	MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8, -1, wide.data(), length);
	wide.resize(static_cast<size_t>(length - 1));
	// SHParseDisplayName wants backslashes
	for (wchar_t& c : wide) {
		if (c == L'/') c = L'\\';
	}
	return wide;
}

// Drop effect on success, -1 if the drag couldn't start
long run_drag(HWND window, const std::vector<std::wstring>& paths) {
	const HRESULT ole = OleInitialize(nullptr);
	// S_FALSE means OLE was already up on this thread (SDL starts it); a
	// thread in the multithreaded apartment can't host an OLE drag
	if (FAILED(ole)) return -1;

	std::vector<PIDLIST_ABSOLUTE> items;
	items.reserve(paths.size());
	for (const std::wstring& path : paths) {
		PIDLIST_ABSOLUTE item = nullptr;
		if (SUCCEEDED(SHParseDisplayName(path.c_str(), nullptr, &item, 0, nullptr)) && item != nullptr) {
			items.push_back(item);
		}
	}

	long result = -1;
	IShellItemArray* array = nullptr;
	if (!items.empty()) {
		// SHCreateDataObject with no parent folder gives an empty data object;
		// a shell item array's own one has CF_HDROP and takes mixed folders
		SHCreateShellItemArrayFromIDLists(
			static_cast<UINT>(items.size()), const_cast<PCIDLIST_ABSOLUTE_ARRAY>(items.data()), &array);
	}
	if (array != nullptr) {
		IDataObject* data = nullptr;
		const HRESULT created = array->BindToHandler(nullptr, BHID_DataObject, IID_IDataObject, reinterpret_cast<void**>(&data));
		array->Release();
		if (SUCCEEDED(created) && data != nullptr) {
			DWORD effect = DROPEFFECT_NONE;
			// Copy only, so a drop can never move the user's library files
			const HRESULT dragged = SHDoDragDrop(window, data, nullptr, DROPEFFECT_COPY, &effect);
			if (SUCCEEDED(dragged)) result = dragged == DRAGDROP_S_DROP ? static_cast<long>(effect) : 0;
			data->Release();
		}
	}

	for (PIDLIST_ABSOLUTE item : items) ILFree(item);
	OleUninitialize();
	return result;
}

PyObject* windows_drag_start(PyObject*, PyObject* args) {
	unsigned long long window_pointer = 0;
	PyObject* path_list = nullptr;
	if (!PyArg_ParseTuple(args, "KO!", &window_pointer, &PyList_Type, &path_list)) return nullptr;

	std::vector<std::wstring> paths;
	const Py_ssize_t count = PyList_GET_SIZE(path_list);
	paths.reserve(static_cast<size_t>(count));
	for (Py_ssize_t i = 0; i < count; ++i) {
		const char* utf8 = PyUnicode_AsUTF8(PyList_GET_ITEM(path_list, i));
		if (utf8 == nullptr) return nullptr;
		std::wstring path = wide_path(utf8);
		if (!path.empty()) paths.push_back(std::move(path));
	}
	if (paths.empty() || window_pointer == 0) return PyLong_FromLong(-1);

	HWND window = reinterpret_cast<HWND>(static_cast<uintptr_t>(window_pointer));
	long result = -1;
	// Modal until the drop; Python threads keep running meanwhile
	Py_BEGIN_ALLOW_THREADS
	result = run_drag(window, paths);
	Py_END_ALLOW_THREADS
	return PyLong_FromLong(result);
}

PyMethodDef windows_drag_methods[] = {
	{"windows_drag_start", windows_drag_start, METH_VARARGS,
		"Drag these files out of the window until they're dropped. Returns the drop effect, 0 if cancelled, -1 if it couldn't start."},
	{nullptr, nullptr, 0, nullptr},
};

}  // namespace

int add_native_windows_drag_methods(PyObject* module) {
	return PyModule_AddFunctions(module, windows_drag_methods);
}
