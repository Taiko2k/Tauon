#define PY_SSIZE_T_CLEAN
#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <shellapi.h>
#endif

#include <Python.h>
#include <SDL3/SDL.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cerrno>
#include <charconv>
#include <cctype>
#include <cstdint>
#include <cstring>
#include <cstdlib>
#include <deque>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <memory>
#include <mutex>
#include <optional>
#include <random>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#include "ipc.h"
#include "native_render.h"
#include "native_scan.h"
#include "native_sky.h"
#if defined(__APPLE__)
#include "macos_drag.h"
#endif
#if defined(_WIN32)
#include "windows_drag.h"
#endif

#if defined(__APPLE__)
#include <mach-o/dyld.h>
#endif

#if !defined(_WIN32)
#include <dlfcn.h>
#include <fcntl.h>
#include <signal.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace {

constexpr int kDefaultWidth = 1120;
constexpr int kDefaultHeight = 600;
#if defined(__APPLE__)
constexpr double kDefaultScale = 2.0;
#else
constexpr double kDefaultScale = 1.0;
#endif

struct WindowState {
	int width = kDefaultWidth;
	int height = kDefaultHeight;
	double scale = kDefaultScale;
	double opacity = 1.0;
	bool borderless = true;
	bool maximized = false;
	std::optional<std::pair<int, int>> position;
	// Show the Candy Factory skin's painted loading screen instead of the star field
	bool aqua_splash = false;
	// Use SDL's software renderer instead of OpenGL (#2471)
	bool software_renderer = false;
	// Startup progress against time from earlier launches: (progress, milliseconds) pairs
	std::vector<std::pair<float, float>> startup_timings;
	// False when there was no valid saved state, i.e. the first launch
	bool from_file = false;
};

struct WindowDeleter {
	void operator()(SDL_Window* window) const noexcept {
		if (window != nullptr) {
			SDL_DestroyWindow(window);
		}
	}
};

struct RendererDeleter {
	void operator()(SDL_Renderer* renderer) const noexcept {
		if (renderer != nullptr) {
			SDL_DestroyRenderer(renderer);
		}
	}
};

using WindowPtr = std::unique_ptr<SDL_Window, WindowDeleter>;
using RendererPtr = std::unique_ptr<SDL_Renderer, RendererDeleter>;

struct NativeState {
	WindowPtr window;
	RendererPtr renderer;
	std::filesystem::path executable_path;
	std::filesystem::path sdl_library_path;
	std::filesystem::path user_data_directory;
	// The same as user_data_directory unless split out under XDG
	std::filesystem::path config_directory;
	std::filesystem::path state_directory;
	WindowState window_state;
	bool sdl_initialised = false;
	bool hidden = false;
	bool portable = false;
	// The splash, kept until Python finishes loading so progress can redraw it
	bool loading = false;
	SDL_Texture* loading_splash = nullptr;
	// The splash rendered at the window's size, so a frame is one copy plus the bar
	SDL_Texture* loading_background = nullptr;
	int loading_background_w = 0;
	int loading_background_h = 0;
	std::uint32_t loading_seed = 0;
	std::uint64_t loading_drawn_at = 0;
#if defined(_WIN32)
	HANDLE instance_lock_handle = INVALID_HANDLE_VALUE;
#else
	int instance_lock_fd = -1;
#endif
};

NativeState* g_state = nullptr;

std::filesystem::path current_executable_path(const char* executable_argument) {
#if defined(_WIN32)
	std::vector<wchar_t> buffer(32768);
	const DWORD length = GetModuleFileNameW(nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
	if (length > 0 && length < buffer.size()) {
		return std::filesystem::weakly_canonical(std::filesystem::path(std::wstring(buffer.data(), length)));
	}
#elif defined(__APPLE__)
	uint32_t size = 0;
	_NSGetExecutablePath(nullptr, &size);
	std::vector<char> buffer(size + 1);
	if (_NSGetExecutablePath(buffer.data(), &size) == 0) {
		return std::filesystem::weakly_canonical(std::filesystem::path(buffer.data()));
	}
#else
	std::vector<char> buffer(4096);
	const ssize_t length = readlink("/proc/self/exe", buffer.data(), buffer.size() - 1);
	if (length > 0) {
		buffer[static_cast<std::size_t>(length)] = '\0';
		return std::filesystem::weakly_canonical(std::filesystem::path(buffer.data()));
	}
#endif
	std::error_code error;
	const std::filesystem::path fallback = std::filesystem::weakly_canonical(
		executable_argument != nullptr ? executable_argument : "tauon-native",
		error
	);
	return error ? std::filesystem::absolute(executable_argument != nullptr ? executable_argument : "tauon-native") : fallback;
}

std::filesystem::path bundled_python_directory(const std::filesystem::path& executable) {
#if defined(__APPLE__)
	return executable.parent_path().parent_path() / "Resources" / "python";
#else
	return executable.parent_path() / "_internal" / "python";
#endif
}

std::filesystem::path bundled_library_directory(const std::filesystem::path& executable) {
#if defined(__APPLE__)
	return executable.parent_path().parent_path() / "Frameworks";
#elif defined(_WIN32)
	// DLLs live beside the executable so Windows' loader finds them first
	return executable.parent_path();
#else
	return executable.parent_path() / "_internal" / "lib";
#endif
}

std::filesystem::path bundled_resource_directory(const std::filesystem::path& executable) {
#if defined(__APPLE__)
	return executable.parent_path().parent_path() / "Resources";
#else
	return executable.parent_path() / "_internal";
#endif
}

bool is_bundled_install(const std::filesystem::path& executable) {
	const std::filesystem::path python_directory = bundled_python_directory(executable);
	return std::filesystem::is_directory(python_directory / "stdlib")
		&& std::filesystem::is_directory(python_directory / "site-packages");
}

void set_environment_variable(const char* name, const std::string& value) {
#if defined(_WIN32)
	_putenv_s(name, value.c_str());
#else
	setenv(name, value.c_str(), 1);
#endif
}

// Narrow getenv on Windows uses the ANSI code page, which can't hold every path
std::optional<std::filesystem::path> environment_path(const char* name) {
#if defined(_WIN32)
	const std::wstring wide_name(name, name + std::strlen(name));
	const DWORD size = GetEnvironmentVariableW(wide_name.c_str(), nullptr, 0);
	if (size == 0) {
		return std::nullopt;
	}
	std::wstring value(size, L'\0');
	const DWORD length = GetEnvironmentVariableW(wide_name.c_str(), value.data(), size);
	if (length == 0 || length >= size) {
		return std::nullopt;
	}
	value.resize(length);
	return std::filesystem::path(value);
#else
	if (const char* value = std::getenv(name)) {
		return std::filesystem::path(value);
	}
	return std::nullopt;
#endif
}

void prepend_environment_path(const char* name, const std::filesystem::path& directory) {
	if (directory.empty() || !std::filesystem::exists(directory)) {
		return;
	}
	const char separator =
#if defined(_WIN32)
		';';
#else
		':';
#endif
	std::string value = directory.string();
	if (const char* existing = std::getenv(name); existing != nullptr && existing[0] != '\0') {
		value.push_back(separator);
		value.append(existing);
	}
	set_environment_variable(name, value);
}

void configure_bundled_environment(const std::filesystem::path& executable) {
	if (!is_bundled_install(executable)) {
		return;
	}
	const std::filesystem::path library_directory = bundled_library_directory(executable);
	const std::filesystem::path resource_directory = bundled_resource_directory(executable);
	prepend_environment_path("PATH", library_directory);
	prepend_environment_path("GI_TYPELIB_PATH", resource_directory / "lib" / "girepository-1.0");
	prepend_environment_path("XDG_DATA_DIRS", resource_directory / "share");
	const std::filesystem::path fontconfig_directory = resource_directory / "etc" / "fonts";
	if (std::filesystem::is_directory(fontconfig_directory)) {
		set_environment_variable("FONTCONFIG_PATH", fontconfig_directory.string());
	}
}

std::filesystem::path linked_sdl_library_path() {
#if defined(_WIN32)
	HMODULE module = nullptr;
	if (!GetModuleHandleExW(
			GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
			reinterpret_cast<LPCWSTR>(&SDL_Init),
			&module)) {
		return {};
	}
	std::vector<wchar_t> buffer(32768);
	const DWORD length = GetModuleFileNameW(module, buffer.data(), static_cast<DWORD>(buffer.size()));
	if (length == 0 || length >= buffer.size()) {
		return {};
	}
	return std::filesystem::path(std::wstring(buffer.data(), length));
#else
	Dl_info info{};
	if (dladdr(reinterpret_cast<void*>(reinterpret_cast<uintptr_t>(&SDL_Init)), &info) == 0 || info.dli_fname == nullptr) {
		return {};
	}
	std::filesystem::path library_path(info.dli_fname);
	const std::string path_text = library_path.string();
	const std::size_t cellar = path_text.find("/Cellar/");
	if (cellar != std::string::npos) {
		const std::filesystem::path homebrew_lib = std::filesystem::path(path_text.substr(0, cellar)) / "lib";
		const std::filesystem::path shared_link = homebrew_lib / library_path.filename();
		if (std::filesystem::exists(shared_link)) {
			// Homebrew keeps SDL satellite libraries (notably SDL3_image) in
			// this shared prefix rather than SDL3's versioned Cellar directory.
			return shared_link;
		}
	}
	return std::filesystem::absolute(library_path);
#endif
}

bool has_argument(int argc, char** argv, std::string_view wanted) {
	for (int index = 1; index < argc; ++index) {
		if (argv[index] != nullptr && wanted == argv[index]) {
			return true;
		}
	}
	return false;
}

bool is_open_argument(std::string_view argument) {
	if (argument.empty() || argument.front() == '-') {
		return false;
	}
	if (argument.rfind("file://", 0) == 0) {
		return true;
	}
	std::error_code error;
	return std::filesystem::exists(std::filesystem::path(argument), error) && !error;
}

// Remote control commands, matching tauon.__main__. Leading dashes are optional
// and hyphens within a command are ignored, so --play-pause, --playpause and
// playpause are equivalent. An existing file is never treated as a command.
std::optional<std::string_view> controller_endpoint(std::string_view argument) {
	if (is_open_argument(argument)) {
		return std::nullopt;
	}
	if (argument.rfind("--", 0) == 0) {
		argument.remove_prefix(2);
	}
	std::string command;
	for (const char character : argument) {
		if (character != '-') {
			command.push_back(character);
		}
	}
	constexpr std::pair<std::string_view, std::string_view> commands[] = {
		{"play", "play"},
		{"pause", "pause"},
		{"playpause", "playpause"},
		{"stop", "stop"},
		{"next", "next"},
		{"advance", "next"},
		{"previous", "previous"},
		{"prev", "previous"},
		{"back", "previous"},
		{"raise", "raise"},
		{"shuffle", "shuffle"},
		{"randomalbum", "randomalbum"},
		{"togglerandomalbums", "togglerandomalbums"},
		{"repeat", "repeat"},
		{"reloadtheme", "reloadtheme"},
	};
	for (const auto& [name, endpoint] : commands) {
		if (command == name) {
			return endpoint;
		}
	}
	return std::nullopt;
}

bool has_controller_argument(int argc, char** argv) {
	for (int index = 1; index < argc; ++index) {
		if (argv[index] != nullptr && controller_endpoint(argv[index])) {
			return true;
		}
	}
	return false;
}

void print_usage(const char* executable) {
	const std::filesystem::path executable_path(executable != nullptr ? executable : "tauon-native");
	std::cout
		<< "Usage: " << executable_path.filename().string() << " [options] [file-or-URI ...]\n\n"
		<< "Commands (forwarded to a running Tauon instance):\n"
		<< "  --play           Start playback\n"
		<< "  --pause          Pause playback\n"
		<< "  --playpause      Toggle play/pause\n"
		<< "  --stop           Stop playback\n"
		<< "  --next           Skip to the next track\n"
		<< "  --previous       Return to the previous track\n"
		<< "  --raise          Bring the Tauon window to the front\n"
		<< "  --reloadtheme    Reload the active UI theme\n"
		<< "  --shuffle        Toggle shuffle mode\n"
		<< "  --random-album   Jump to a random album in the playing playlist\n"
		<< "  --toggle-random-albums\n"
		<< "                   Toggle random albums shuffle mode\n"
		<< "  --repeat         Toggle repeat mode\n\n"
		<< "The leading dashes are optional and hyphens within a command are ignored,\n"
		<< "so --playpause, --play-pause and playpause are equivalent. prev and back are\n"
		<< "aliases for --previous, and advance for --next. An argument naming an\n"
		<< "existing file is always opened, never treated as a command.\n\n"
		<< "Options:\n"
		<< "  -h, --help       Show this help\n"
		<< "  --tray           Start Tauon hidden in the tray\n"
		<< "  --no-start       Forward arguments without starting Tauon\n";
}

// Sends commands and paths to the instance owning user_data_directory. The
// arguments exclude the program name.
int forward_arguments(const std::filesystem::path& user_data_directory, const std::vector<std::string>& arguments) {
	std::vector<std::pair<std::string_view, std::string_view>> requests;
	for (const std::string& argument : arguments) {
		if (const std::optional<std::string_view> command = controller_endpoint(argument)) {
			requests.emplace_back(*command, std::string_view{});
		} else if (is_open_argument(argument)) {
			requests.emplace_back("open", argument);
		}
	}
	if (arguments.empty()) {
		requests.emplace_back("raise", std::string_view{});
	}

	for (const auto& [command, argument] : requests) {
		if (!ipc_send(user_data_directory, command, argument)) {
			return 1;
		}
	}
	return 0;
}

std::vector<std::string> arguments_after_program(int argc, char** argv) {
	std::vector<std::string> arguments;
	for (int index = 1; index < argc; ++index) {
		if (argv[index] != nullptr) {
			arguments.emplace_back(argv[index]);
		}
	}
	return arguments;
}

#if !defined(_WIN32) && !defined(__APPLE__)
bool owned_by_current_user(const std::filesystem::path& path) {
	struct stat info {};
	return stat(path.c_str(), &info) == 0 && info.st_uid == geteuid();
}

std::filesystem::path source_checkout_root(const std::filesystem::path& executable) {
	std::error_code error;
	for (std::filesystem::path directory = executable.parent_path(); !directory.empty(); directory = directory.parent_path()) {
		// Someone else's directory, such as /tmp, could plant a fake checkout
		// and so choose where our user data (and its pickles) is read from
		if (owned_by_current_user(directory)
			&& owned_by_current_user(directory / "pyproject.toml")
			&& std::filesystem::is_regular_file(directory / "pyproject.toml", error)
			&& std::filesystem::is_regular_file(directory / "src" / "tauon" / "__main__.py", error)) {
			return directory;
		}
		if (directory == directory.parent_path()) {
			break;
		}
	}
	return {};
}
#endif

// PyInstaller builds kept the portable marker and user data in _internal
std::filesystem::path legacy_portable_directory(const std::filesystem::path& executable) {
	return executable.parent_path() / "_internal";
}

// Locations where user data can't live beside the executable
bool is_system_install(const std::filesystem::path& executable) {
#if defined(_WIN32) || defined(__APPLE__)
	(void)executable;
	return false;
#else
	const std::string path = executable.string();
	for (const char* prefix : {"/usr/", "/bin/", "/app/", "/snap/", "/nix/store/", "/gnu/store/"}) {
		if (path.rfind(prefix, 0) == 0) {
			return true;
		}
	}
	// Usually root's too, but a portable build may have been given to the user
	if (path.rfind("/opt/", 0) == 0) {
		const std::filesystem::path directory = executable.parent_path();
		return access(directory.c_str(), W_OK) != 0 && access((directory / "user-data").c_str(), W_OK) != 0;
	}
	return false;
#endif
}

bool has_portable_marker(const std::filesystem::path& executable) {
	// An unrelated program can be called "portable", such as /usr/bin/portable (#2507)
	if (is_system_install(executable)) {
		return false;
	}
	std::error_code error;
	return std::filesystem::exists(executable.parent_path() / "portable", error)
		|| std::filesystem::exists(legacy_portable_directory(executable) / "portable", error);
}

std::filesystem::path portable_user_data_directory(const std::filesystem::path& executable) {
	return executable.parent_path() / "user-data";
}

// A release extracted over a PyInstaller portable build would otherwise start
// with an empty library while the old data stays in _internal/user-data
void migrate_legacy_portable_user_data(const std::filesystem::path& executable) {
	const std::filesystem::path legacy = legacy_portable_directory(executable) / "user-data";
	const std::filesystem::path current = portable_user_data_directory(executable);
	std::error_code error;
	if (!std::filesystem::is_directory(legacy, error)) {
		return;
	}
	if (std::filesystem::exists(current, error)) {
		std::cerr << "Tauon: leaving old portable user data in " << legacy.string()
			<< " because " << current.string() << " already exists\n";
		return;
	}
	std::filesystem::rename(legacy, current, error);
	if (error) {
		std::cerr << "Tauon: unable to move old portable user data from " << legacy.string()
			<< " to " << current.string() << ": " << error.message() << '\n';
		return;
	}
	std::cerr << "Tauon: moved old portable user data to " << current.string() << '\n';
}

struct UserDirectories {
	std::filesystem::path data;
	std::filesystem::path config;
	std::filesystem::path state;
	// Config and state live in their own XDG base directories
	bool split = false;
};

UserDirectories single_user_directory(const std::filesystem::path& directory) {
	return {directory, directory, directory, false};
}

#if !defined(_WIN32) && !defined(__APPLE__)
// The spec says to ignore empty or relative values
std::filesystem::path xdg_base_directory(const char* variable, const std::filesystem::path& default_under_home) {
	if (const auto value = environment_path(variable); value && value->is_absolute()) {
		return *value;
	}
	if (const auto home = environment_path("HOME"); home && !home->empty()) {
		return *home / default_under_home;
	}
	return {};
}
#endif

// Override, portable and source checkout profiles keep everything in one
// folder. Installed Linux builds split config and state out under XDG.
UserDirectories user_directories(const char* executable_argument) {
	if (const auto override_path = environment_path("TAUON_USER_DATA_DIR")) {
		return single_user_directory(*override_path);
	}

	const std::filesystem::path executable = current_executable_path(executable_argument);
	if (has_portable_marker(executable)) {
		return single_user_directory(portable_user_data_directory(executable));
	}

#if defined(_WIN32)
	if (const auto local_app_data = environment_path("LOCALAPPDATA")) {
		return single_user_directory(*local_app_data / "TauonMusicBox");
	}
	if (const auto app_data = environment_path("APPDATA")) {
		return single_user_directory(*app_data / "TauonMusicBox");
	}
#elif !defined(__APPLE__)
	// A launcher inside a source checkout (its build tree or virtual
	// environment) keeps user data in that checkout. Installed builds use the
	// XDG location below.
	if (!is_bundled_install(executable)) {
		const std::filesystem::path project_root = source_checkout_root(executable);
		if (!project_root.empty()) {
			return single_user_directory(project_root / "user-data");
		}
	}
#endif

	std::filesystem::path data;
	if (const auto xdg_data_home = environment_path("XDG_DATA_HOME")) {
		data = *xdg_data_home / "TauonMusicBox";
	} else if (const auto home = environment_path("HOME")) {
		data = *home / ".local" / "share" / "TauonMusicBox";
	} else {
		return single_user_directory(std::filesystem::current_path() / "user-data");
	}

#if !defined(_WIN32) && !defined(__APPLE__)
	const std::filesystem::path config_home = xdg_base_directory("XDG_CONFIG_HOME", ".config");
	const std::filesystem::path state_home = xdg_base_directory("XDG_STATE_HOME", std::filesystem::path(".local") / "state");
	if (!config_home.empty() && !state_home.empty()) {
		return {data, config_home / "TauonMusicBox", state_home / "TauonMusicBox", true};
	}
#endif
	return single_user_directory(data);
}

std::filesystem::path user_data_directory(const char* executable_argument) {
	return user_directories(executable_argument).data;
}

// Moves what older versions kept in the data directory to the config and state
// directories. Each launch only moves what is still in the old place, and an
// existing file at the new place is never replaced.
void migrate_to_split_directories(const UserDirectories& directories) {
	if (!directories.split) {
		return;
	}
	const std::pair<const char*, const std::filesystem::path*> items[] = {
		{"tauon.conf", &directories.config},
		{"input.txt", &directories.config},
		{"x11", &directories.config},
		{"software", &directories.config},
		{"debug", &directories.config},
		{"window-state.json", &directories.state},
		{"aqua-splash.bmp", &directories.state},
		{"aqua-splash.json", &directories.state},
		{"lyrics-editor", &directories.state},
		{"tauon.log", &directories.state},
		{"tauon-crash.log", &directories.state},
		{"tauon-sigpipe.log", &directories.state},
		{"milkdrop-preset-load.log", &directories.state},
	};
	for (const auto& [name, target_directory] : items) {
		const std::filesystem::path source = directories.data / name;
		std::error_code error;
		// symlink_status, so a link the user made is moved rather than followed
		if (!std::filesystem::exists(std::filesystem::symlink_status(source, error))) {
			continue;
		}
		const std::filesystem::path target = *target_directory / name;
		if (std::filesystem::exists(std::filesystem::symlink_status(target, error))) {
			std::cerr << "Tauon: leaving " << source.string() << " because " << target.string() << " already exists\n";
			continue;
		}
		std::filesystem::create_directories(*target_directory, error);
		if (error) {
			std::cerr << "Tauon: unable to create " << target_directory->string() << ": " << error.message() << '\n';
			return;
		}
		std::filesystem::rename(source, target, error);
		if (error == std::errc::cross_device_link) {
			error.clear();
			std::filesystem::copy(
				source, target,
				std::filesystem::copy_options::recursive | std::filesystem::copy_options::copy_symlinks,
				error
			);
			if (!error) {
				std::filesystem::remove_all(source, error);
			}
		}
		if (error) {
			std::cerr << "Tauon: unable to move " << source.string() << " to " << target.string() << ": "
				<< error.message() << '\n';
			continue;
		}
		std::cerr << "Tauon: moved " << source.string() << " to " << target.string() << '\n';
	}
}

enum class InstanceLockResult {
	Acquired,
	AlreadyRunning,
	Unavailable,
};

InstanceLockResult acquire_instance_lock(NativeState& state, const char* executable_argument) {
#if defined(_WIN32)
	state.user_data_directory = user_data_directory(executable_argument);
	std::error_code error;
	std::filesystem::create_directories(state.user_data_directory, error);
	if (error) {
		std::cerr << "Tauon: unable to create user data directory for instance lock: " << error.message() << '\n';
		return InstanceLockResult::Unavailable;
	}

	const std::filesystem::path lock_path = state.user_data_directory / "program.pid";
	state.instance_lock_handle = CreateFileW(
		lock_path.c_str(),
		GENERIC_READ | GENERIC_WRITE,
		FILE_SHARE_READ,
		nullptr,
		OPEN_ALWAYS,
		FILE_ATTRIBUTE_NORMAL,
		nullptr
	);
	if (state.instance_lock_handle == INVALID_HANDLE_VALUE) {
		const DWORD lock_error = GetLastError();
		if (lock_error == ERROR_SHARING_VIOLATION || lock_error == ERROR_LOCK_VIOLATION) {
			return InstanceLockResult::AlreadyRunning;
		}
		std::cerr << "Tauon: unable to acquire instance lock " << lock_path.string() << '\n';
		return InstanceLockResult::Unavailable;
	}
	SetFilePointer(state.instance_lock_handle, 0, nullptr, FILE_BEGIN);
	SetEndOfFile(state.instance_lock_handle);
	const std::string pid = std::to_string(GetCurrentProcessId()) + "\n";
	DWORD bytes_written = 0;
	WriteFile(state.instance_lock_handle, pid.data(), static_cast<DWORD>(pid.size()), &bytes_written, nullptr);
	return InstanceLockResult::Acquired;
#else
	state.user_data_directory = user_data_directory(executable_argument);
	std::error_code error;
	std::filesystem::create_directories(state.user_data_directory, error);
	if (error) {
		std::cerr << "Tauon: unable to create user data directory for instance lock: " << error.message() << '\n';
		return InstanceLockResult::Unavailable;
	}

	const std::filesystem::path lock_path = state.user_data_directory / "program.pid";
	state.instance_lock_fd = open(lock_path.c_str(), O_WRONLY | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0600);
	if (state.instance_lock_fd == -1) {
		std::cerr << "Tauon: unable to open instance lock " << lock_path << ": " << std::strerror(errno) << '\n';
		return InstanceLockResult::Unavailable;
	}

	struct flock lock {};
	lock.l_type = F_WRLCK;
	lock.l_whence = SEEK_SET;
	if (fcntl(state.instance_lock_fd, F_SETLK, &lock) == -1) {
		const int lock_error = errno;
		close(state.instance_lock_fd);
		state.instance_lock_fd = -1;
		if (lock_error == EACCES || lock_error == EAGAIN) {
			return InstanceLockResult::AlreadyRunning;
		}
		std::cerr << "Tauon: unable to acquire instance lock " << lock_path << ": " << std::strerror(lock_error) << '\n';
		return InstanceLockResult::Unavailable;
	}

	ftruncate(state.instance_lock_fd, 0);
	const std::string pid = std::to_string(getpid()) + '\n';
	write(state.instance_lock_fd, pid.data(), pid.size());
	return InstanceLockResult::Acquired;
#endif
}

std::optional<std::size_t> json_value_position(const std::string& document, std::string_view key) {
	const std::string quoted_key = "\"" + std::string(key) + "\"";
	std::size_t position = document.find(quoted_key);
	if (position == std::string::npos) {
		return std::nullopt;
	}
	position = document.find(':', position + quoted_key.size());
	if (position == std::string::npos) {
		return std::nullopt;
	}
	++position;
	while (position < document.size() && std::isspace(static_cast<unsigned char>(document[position])) != 0) {
		++position;
	}
	return position;
}

bool parse_json_int(const std::string& document, std::string_view key, int& value, bool required = false) {
	const std::optional<std::size_t> position = json_value_position(document, key);
	if (!position) {
		return !required;
	}
	const char* begin = document.data() + *position;
	const char* end = document.data() + document.size();
	const std::from_chars_result result = std::from_chars(begin, end, value);
	return result.ec == std::errc{} && result.ptr != begin;
}

bool parse_json_number(const std::string& document, std::string_view key, double& value) {
	const std::optional<std::size_t> position = json_value_position(document, key);
	if (!position) {
		return true;
	}
	errno = 0;
	char* end = nullptr;
	value = std::strtod(document.c_str() + *position, &end);
	return errno == 0 && end != document.c_str() + *position && std::isfinite(value);
}

bool parse_json_bool(const std::string& document, std::string_view key, bool& value) {
	const std::optional<std::size_t> position = json_value_position(document, key);
	if (!position) {
		return true;
	}
	const std::string_view remaining(document.data() + *position, document.size() - *position);
	if (remaining.substr(0, 4) == "true") {
		value = true;
		return true;
	}
	if (remaining.substr(0, 5) == "false") {
		value = false;
		return true;
	}
	return false;
}

bool parse_json_position(const std::string& document, std::optional<std::pair<int, int>>& value) {
	const std::optional<std::size_t> position = json_value_position(document, "position");
	if (!position) {
		return true;
	}
	std::size_t cursor = *position;
	if (document.compare(cursor, 4, "null") == 0) {
		value.reset();
		return true;
	}
	if (cursor >= document.size() || document[cursor] != '[') {
		return false;
	}
	++cursor;
	while (cursor < document.size() && std::isspace(static_cast<unsigned char>(document[cursor])) != 0) {
		++cursor;
	}
	int x = 0;
	auto first = std::from_chars(document.data() + cursor, document.data() + document.size(), x);
	if (first.ec != std::errc{}) {
		return false;
	}
	cursor = static_cast<std::size_t>(first.ptr - document.data());
	while (cursor < document.size() && std::isspace(static_cast<unsigned char>(document[cursor])) != 0) {
		++cursor;
	}
	if (cursor >= document.size() || document[cursor] != ',') {
		return false;
	}
	++cursor;
	while (cursor < document.size() && std::isspace(static_cast<unsigned char>(document[cursor])) != 0) {
		++cursor;
	}
	int y = 0;
	auto second = std::from_chars(document.data() + cursor, document.data() + document.size(), y);
	if (second.ec != std::errc{}) {
		return false;
	}
	cursor = static_cast<std::size_t>(second.ptr - document.data());
	while (cursor < document.size() && std::isspace(static_cast<unsigned char>(document[cursor])) != 0) {
		++cursor;
	}
	if (cursor >= document.size() || document[cursor] != ']') {
		return false;
	}
	value = std::pair{x, y};
	return true;
}

// A flat array of numbers; false if the key is present but malformed
bool parse_json_number_array(const std::string& document, std::string_view key, std::vector<double>& values) {
	values.clear();
	const std::optional<std::size_t> position = json_value_position(document, key);
	if (!position) {
		return true;
	}
	std::size_t cursor = *position;
	if (cursor >= document.size() || document[cursor] != '[') {
		return false;
	}
	++cursor;
	const auto skip_space = [&]() {
		while (cursor < document.size() && std::isspace(static_cast<unsigned char>(document[cursor])) != 0) {
			++cursor;
		}
	};
	skip_space();
	if (cursor < document.size() && document[cursor] == ']') {
		return true;
	}
	while (cursor < document.size()) {
		errno = 0;
		char* end = nullptr;
		const double value = std::strtod(document.c_str() + cursor, &end);
		if (errno != 0 || end == document.c_str() + cursor || !std::isfinite(value)) {
			values.clear();
			return false;
		}
		values.push_back(value);
		cursor = static_cast<std::size_t>(end - document.c_str());
		skip_space();
		if (cursor < document.size() && document[cursor] == ']') {
			return true;
		}
		if (cursor >= document.size() || document[cursor] != ',') {
			break;
		}
		++cursor;
		skip_space();
	}
	values.clear();
	return false;
}

// Pairs running from (0, 0) to (1, total) with neither coordinate going backwards
std::vector<std::pair<float, float>> valid_startup_timings(const std::vector<double>& flat) {
	std::vector<std::pair<float, float>> timings;
	if (flat.size() < 4 || flat.size() % 2 != 0 || flat.size() > 2048) {
		return timings;
	}
	for (std::size_t index = 0; index < flat.size(); index += 2) {
		const auto progress = static_cast<float>(flat[index]);
		const auto ms = static_cast<float>(flat[index + 1]);
		if (progress < 0.0f || progress > 1.0f || ms < 0.0f ||
			(!timings.empty() && (progress < timings.back().first || ms < timings.back().second))) {
			return {};
		}
		timings.emplace_back(progress, ms);
	}
	if (timings.front().first != 0.0f || timings.back().first != 1.0f || timings.back().second < 50.0f ||
		timings.back().second > 600000.0f) {
		return {};
	}
	return timings;
}

WindowState load_window_state(const std::filesystem::path& path) {
	WindowState state;
	std::ifstream file(path);
	if (!file) {
		return state;
	}
	const std::string document{
		std::istreambuf_iterator<char>(file),
		std::istreambuf_iterator<char>()
	};
	int version = 0;
	const bool valid =
		parse_json_int(document, "version", version, true) && version == 1 &&
		parse_json_int(document, "width", state.width) &&
		parse_json_int(document, "height", state.height) &&
		parse_json_number(document, "scale", state.scale) &&
		parse_json_number(document, "opacity", state.opacity) &&
		parse_json_bool(document, "borderless", state.borderless) &&
		parse_json_bool(document, "maximized", state.maximized) &&
		parse_json_position(document, state.position) &&
		parse_json_bool(document, "aqua_splash", state.aqua_splash) &&
		parse_json_bool(document, "software_renderer", state.software_renderer) &&
		state.width > 100 && state.width < 10000 &&
		state.height > 100 && state.height < 5000 &&
		state.scale >= 0.5 && state.scale <= 4.0 &&
		state.opacity >= 0.3 && state.opacity <= 1.0;
	if (!valid) {
		std::cerr << "Tauon: ignoring invalid window state file: " << path << '\n';
		return WindowState{};
	}
	// Timings only shape the loading bar, so bad ones are dropped rather than failing the file
	std::vector<double> timings;
	if (parse_json_number_array(document, "startup_timings", timings)) {
		state.startup_timings = valid_startup_timings(timings);
	}
	state.from_file = true;
	return state;
}

// With no saved state, size the window and splash for the display's scale.
// Windows and X11 use pixels for window units, so the default size is scaled
// by the OS setting there; elsewhere the units already follow it.
void apply_default_window_scale(SDL_Window* window, WindowState& window_state) {
	const float display_scale = SDL_GetWindowDisplayScale(window);
	if (display_scale <= 0.0f) {
		return;
	}
	window_state.scale = display_scale;
	const char* driver = SDL_GetCurrentVideoDriver();
	if (driver == nullptr) {
		return;
	}
	const std::string_view name(driver);
	if (name != "windows" && name != "x11") {
		return;
	}
	const float density = SDL_GetWindowPixelDensity(window);
	const float content_scale = density > 0.0f ? display_scale / density : display_scale;
	if (content_scale < 1.05f) {
		return;
	}
	int width = static_cast<int>(kDefaultWidth * content_scale + 0.5f);
	int height = static_cast<int>(kDefaultHeight * content_scale + 0.5f);
	const SDL_DisplayID display = SDL_GetDisplayForWindow(window);
	SDL_Rect usable{};
	if (display != 0 && SDL_GetDisplayUsableBounds(display, &usable)) {
		width = std::min(width, usable.w * 9 / 10);
		height = std::min(height, usable.h * 9 / 10);
	}
	SDL_SetWindowSize(window, width, height);
	if (display != 0) {
		SDL_SetWindowPosition(window, SDL_WINDOWPOS_CENTERED_DISPLAY(display), SDL_WINDOWPOS_CENTERED_DISPLAY(display));
	}
	window_state.width = width;
	window_state.height = height;
}

void set_environment(const char* name, const std::string& value) {
#if defined(_WIN32)
	_putenv_s(name, value.c_str());
#else
	setenv(name, value.c_str(), 1);
#endif
}

void configure_sdl_metadata() {
#if defined(__APPLE__)
	constexpr const char* app_identifier = "com.github.taiko2k.tauonmb";
#else
	const char* app_identifier = std::getenv("FLATPAK_ID") != nullptr
		? "com.github.taiko2k.tauonmb"
		: "tauonmb";
#endif
	SDL_SetAppMetadata("Tauon", TAUON_VERSION, app_identifier);
	SDL_SetAppMetadataProperty(SDL_PROP_APP_METADATA_CREATOR_STRING, "Taiko2k");
	SDL_SetAppMetadataProperty(SDL_PROP_APP_METADATA_COPYRIGHT_STRING, "Copyright 2015-2026 Taiko2k");
	SDL_SetAppMetadataProperty(SDL_PROP_APP_METADATA_URL_STRING, "https://tauonmusicbox.rocks/");
	SDL_SetAppMetadataProperty(SDL_PROP_APP_METADATA_TYPE_STRING, "mediaplayer");

	SDL_SetHint(SDL_HINT_MOUSE_FOCUS_CLICKTHROUGH, "1");
	SDL_SetHint(SDL_HINT_VIDEO_X11_NET_WM_BYPASS_COMPOSITOR, "0");
	SDL_SetHint(SDL_HINT_VIDEO_ALLOW_SCREENSAVER, "1");
#if defined(__APPLE__)
	// SDL 3.4 lets apps stay in the background by default on recent macOS
	// versions. Tauon opens a normal application window, so activate it.
#if defined(SDL_HINT_MAC_BACKGROUND_APP)
	SDL_SetHint(SDL_HINT_MAC_BACKGROUND_APP, "0");
#endif
	SDL_SetHint(SDL_HINT_MAC_SCROLL_MOMENTUM, "1");
#endif
}

void configure_video_environment(const std::filesystem::path& config_directory) {
	set_environment("SDL_VIDEO_WAYLAND_ALLOW_LIBDECOR", "0");  // emergency crash workaround
	if (std::getenv("SDL_VIDEODRIVER") != nullptr) {
		return;
	}
	std::error_code error;
	if (std::filesystem::exists(config_directory / "x11", error)) {
		// No DISPLAY means no X11, e.g. Flatpak without the x11 socket (#1034)
		const char* display = std::getenv("DISPLAY");
		if (display != nullptr && display[0] != '\0') {
			std::cerr << "Tauon: forcing X11 due to user preference\n";
			set_environment("SDL_VIDEODRIVER", "x11");
			return;
		}
		std::cerr << "Tauon: ignoring X11 preference, DISPLAY is not set\n";
	}
	// Force Wayland, as SDL3 otherwise requires the compositor to support
	// specific protocols and defaults to X11 - https://github.com/libsdl-org/SDL/pull/9383
	const char* desktop = std::getenv("XDG_CURRENT_DESKTOP");
	const char* session = std::getenv("XDG_SESSION_TYPE");
	if ((desktop != nullptr && std::string_view(desktop) == "GNOME:Phosh") ||
		(session != nullptr && std::string_view(session) == "wayland")) {
		set_environment("SDL_VIDEODRIVER", "wayland");
	}
}

void show_startup_error(const std::string& message) {
	std::cerr << "Tauon: " << message << '\n';
	SDL_ShowSimpleMessageBox(SDL_MESSAGEBOX_ERROR, "Tauon Music Box failed to start :(", message.c_str(), nullptr);
}

// Loading screen: a star field crossed by a faint Milky Way, laid out from a
// seed picked once per startup so every present shows the same sky
class StarField {
public:
	StarField(SDL_Renderer* renderer, float width, float height, float scale, std::uint32_t seed)
		: renderer_(renderer), width_(width), height_(height), scale_(scale),
		  size_(scale), half_(scale / 2.0f), random_(seed) {
		for (int segment = 0; segment < kSegments; ++segment) {
			const double angle = 2.0 * SDL_PI_D * segment / kSegments;
			circle_[segment] = {static_cast<float>(std::cos(angle)), static_cast<float>(std::sin(angle))};
		}
	}

	void draw() {
		SDL_SetRenderDrawColor(renderer_, 11, 11, 11, 255);
		SDL_RenderFillRect(renderer_, nullptr);

		// Background field: mostly faint stars with the odd bright one
		const int field_count = static_cast<int>(width_ * height_ / (1100.0f * scale_ * scale_));
		for (int index = 0; index < field_count; ++index) {
			star(rand() * width_, rand() * height_, std::pow(rand(), 3.5));
		}
		draw_band();

		for (int level = 0; level < kLevels; ++level) {
			const std::vector<SDL_FRect>& batch = batches_[level];
			if (!batch.empty()) {
				SDL_SetRenderDrawColorFloat(
					renderer_, kGrey, kGrey, kGrey,
					static_cast<float>(0.08 + 0.3 * (level + 0.5) / kLevels)
				);
				SDL_RenderFillRects(renderer_, batch.data(), static_cast<int>(batch.size()));
			}
		}
		if (!vertices_.empty()) {
			SDL_RenderGeometry(
				renderer_, nullptr, vertices_.data(), static_cast<int>(vertices_.size()),
				indices_.data(), static_cast<int>(indices_.size())
			);
		}
	}

private:
	static constexpr int kLevels = 5;
	static constexpr int kSegments = 8;
	static constexpr float kGrey = 134.0f / 255.0f;

	double rand() {
		return unit_(random_);
	}

	double uniform(double low, double high) {
		return low + (high - low) * rand();
	}

	// Faint stars are pixel sized squares, batched by brightness level
	void faint(double x, double y, int level) {
		batches_[level].push_back({
			static_cast<float>(x) - half_, static_cast<float>(y) - half_, size_, size_
		});
	}

	// Brighter stars are soft round dots
	void bright(double x, double y, double radius, double alpha) {
		const int base = static_cast<int>(vertices_.size());
		auto vertex = [this](double vx, double vy, double va) {
			vertices_.push_back({
				{static_cast<float>(vx), static_cast<float>(vy)},
				{kGrey, kGrey, kGrey, static_cast<float>(va)},
				{0.0f, 0.0f},
			});
		};
		vertex(x, y, alpha);
		for (const auto& [ring_radius, ring_alpha] : {std::pair{radius, alpha}, std::pair{radius + scale_, 0.0}}) {
			for (const SDL_FPoint& point : circle_) {
				vertex(x + point.x * ring_radius, y + point.y * ring_radius, ring_alpha);
			}
		}
		const int inner = base + 1;
		const int outer = base + 1 + kSegments;
		for (int segment = 0; segment < kSegments; ++segment) {
			const int next = (segment + 1) % kSegments;
			for (const int index : {
				base, inner + segment, inner + next,
				inner + segment, outer + segment, outer + next,
				inner + segment, outer + next, inner + next,
			}) {
				indices_.push_back(index);
			}
		}
	}

	// One brightness scale for every star, from 0 to 1
	void star(double x, double y, double brightness) {
		if (brightness < 0.35) {
			faint(x, y, static_cast<int>(brightness / 0.35 * kLevels));
		} else {
			bright(x, y, (0.3 + 0.7 * brightness) * scale_, 0.1 + 0.45 * brightness);
		}
	}

	void draw_band() {
		// The band runs diagonally through a point near the middle of the window
		const double degrees = SDL_PI_D / 180.0;
		const double angle = uniform(15.0 * degrees, 55.0 * degrees) * (rand() < 0.5 ? -1.0 : 1.0);
		const double ux = std::cos(angle);
		const double uy = std::sin(angle);
		const double nx = -uy;
		const double ny = ux;
		const double centre_x = width_ * uniform(0.3, 0.7);
		const double centre_y = height_ * uniform(0.3, 0.7);
		const double sigma = std::min(width_, height_) * uniform(0.1, 0.15);
		const double length = std::hypot(width_, height_) + 4.0 * sigma;

		// Profiles along the band: clumps of brighter haze, a gentle meander,
		// and a soft, patchy dust lane that thins out and returns along its length
		const double step = 8.0 * scale_;
		const int bins = static_cast<int>(length / step) + 1;
		std::vector<std::pair<double, double>> clumps;
		for (int index = 0; index < 10; ++index) {
			const double centre = uniform(-0.5, 0.5) * length;
			clumps.emplace_back(centre, uniform(0.6, 1.6) * sigma);
		}
		const double meander_phase = uniform(0.0, 2.0 * SDL_PI_D);
		const double lane_phase = uniform(0.0, 2.0 * SDL_PI_D);
		std::vector<std::pair<double, double>> patches;
		for (int index = 0; index < 3; ++index) {
			const double wavelength = uniform(1.5, 4.0) * sigma;
			patches.emplace_back(wavelength, uniform(0.0, 2.0 * SDL_PI_D));
		}
		std::vector<double> clump(bins);
		std::vector<double> meander(bins);
		std::vector<double> lane(bins);
		std::vector<double> lane_depth(bins);
		for (int bin = 0; bin < bins; ++bin) {
			const double along = bin * step - length / 2.0;
			double haze = 0.0;
			for (const auto& [centre, radius] : clumps) {
				const double distance = (along - centre) / radius;
				haze += std::exp(-distance * distance);
			}
			clump[bin] = 0.35 + 0.65 * std::min(1.0, haze);
			meander[bin] = sigma * 0.25 * std::sin(along / (length * 0.3) + meander_phase);
			lane[bin] = sigma * (0.08 + 0.13 * std::sin(along / (1.9 * sigma) + lane_phase));
			double patchiness = 0.0;
			for (const auto& [wavelength, phase] : patches) {
				patchiness += std::sin(along / wavelength + phase);
			}
			lane_depth[bin] = 0.45 * std::max(0.0, 0.5 + patchiness / 3.0);
		}
		const double lane_width = sigma * 0.26;

		// Band stars, slice by slice: uniform along each slice and roughly
		// Gaussian across it, mixing a core, a halo and a wide skirt so the band
		// eases into the field. Offsets across the band come from a precomputed
		// table (sums of three uniforms), and slices wholly outside the window
		// are skipped.
		const double spread = sigma * std::sqrt(2.0);
		const double halo = spread * 2.2;
		const double skirt = spread * 4.5;
		constexpr int kTableSize = 2048;
		std::vector<double> offsets(kTableSize);
		for (double& offset : offsets) {
			const double mix = rand();
			const double width = mix < 0.6 ? spread : mix < 0.9 ? halo : skirt;
			offset = (rand() + rand() + rand() - 1.5) * width;
		}
		const double reach = 1.5 * skirt + sigma * 0.25 + step;
		const double per_slice = step * sigma * 0.2 / (scale_ * scale_);
		for (int bin = 0; bin < bins; ++bin) {
			const double start = bin * step - length / 2.0;
			const double mid_x = centre_x + ux * (start + step / 2.0);
			const double mid_y = centre_y + uy * (start + step / 2.0);
			if (mid_x < -reach || mid_x > width_ + reach || mid_y < -reach || mid_y > height_ + reach) {
				continue;
			}
			const double base_x = centre_x + nx * meander[bin];
			const double base_y = centre_y + ny * meander[bin];
			const int count = static_cast<int>(per_slice * clump[bin] + rand());
			for (int index = 0; index < count; ++index) {
				const double offset = offsets[static_cast<std::size_t>(rand() * kTableSize)];
				const double along = start + rand() * step;
				const double x = base_x + ux * along + nx * offset;
				const double y = base_y + uy * along + ny * offset;
				if (x < 0.0 || x >= width_ || y < 0.0 || y >= height_) {
					continue;
				}
				const double gap = (offset - lane[bin]) / lane_width;
				if (gap > -3.0 && gap < 3.0 && rand() < lane_depth[bin] * std::exp(-gap * gap)) {
					continue;
				}
				const double brightness = rand();
				if (brightness < 0.012) {
					star(x, y, 0.35 + 0.5 * std::pow(rand(), 2.0));
				} else {
					faint(x, y, static_cast<int>(brightness * brightness * brightness * kLevels));
				}
			}
		}

		// A few small star clusters along the band
		const int clusters = 2 + static_cast<int>(rand() * 3.0);
		std::normal_distribution<double> cluster_offset(0.0, sigma * 0.5);
		for (int cluster = 0; cluster < clusters; ++cluster) {
			const double along = uniform(-0.3, 0.3) * length;
			const int bin = std::clamp(static_cast<int>((along + length / 2.0) / step), 0, bins - 1);
			const double offset = cluster_offset(random_) + meander[bin];
			const double cluster_x = centre_x + ux * along + nx * offset;
			const double cluster_y = centre_y + uy * along + ny * offset;
			const double radius = uniform(6.0, 16.0) * scale_ * 2.0;
			const int members = 30 + static_cast<int>(rand() * 51.0);
			for (int member = 0; member < members; ++member) {
				star(
					cluster_x + (rand() + rand() + rand() - 1.5) * radius,
					cluster_y + (rand() + rand() + rand() - 1.5) * radius,
					std::pow(rand(), 3.0) * 0.7
				);
			}
		}
	}

	SDL_Renderer* renderer_;
	float width_;
	float height_;
	float scale_;
	float size_;
	float half_;
	std::mt19937 random_;
	std::uniform_real_distribution<double> unit_{0.0, 1.0};
	std::array<SDL_FPoint, kSegments> circle_{};
	std::array<std::vector<SDL_FRect>, kLevels> batches_;
	std::vector<SDL_Vertex> vertices_;
	std::vector<int> indices_;
};

// The Candy Factory skin's loading screen, painted by Python (t_aqua_splash) on an
// earlier run and saved beside window-state.json
SDL_Texture* load_aqua_splash(SDL_Renderer* renderer, const std::filesystem::path& path) {
	std::error_code error;
	if (!std::filesystem::is_regular_file(path, error)) {
		return nullptr;
	}
	const auto utf8 = path.u8string();
	const std::string name(utf8.begin(), utf8.end());
	SDL_Surface* surface = SDL_LoadBMP(name.c_str());
	if (surface == nullptr) {
		std::cerr << "Tauon: could not load the Candy Factory splash: " << SDL_GetError() << '\n';
		return nullptr;
	}
	SDL_Texture* texture = SDL_CreateTextureFromSurface(renderer, surface);
	SDL_DestroySurface(surface);
	if (texture != nullptr) {
		SDL_SetTextureScaleMode(texture, SDL_SCALEMODE_LINEAR);
	}
	return texture;
}

// A thin bar near the bottom edge; progress below 0 draws none
void draw_loading_bar(SDL_Renderer* renderer, float width, float height, float scale, float progress, bool painted) {
	if (progress < 0.0f) {
		return;
	}
	progress = std::min(progress, 1.0f);
	const float bar_w = std::round(std::min(width * 0.4f, 220.0f * scale));
	const float bar_h = std::max(1.0f, std::round(2.0f * scale));
	const SDL_FRect track{std::round((width - bar_w) / 2.0f), std::round(height - 44.0f * scale), bar_w, bar_h};
	if (painted) {
		SDL_SetRenderDrawColorFloat(renderer, 0.0f, 0.0f, 0.0f, 0.22f);
	} else {
		SDL_SetRenderDrawColorFloat(renderer, 1.0f, 1.0f, 1.0f, 0.08f);
	}
	SDL_RenderFillRect(renderer, &track);
	// Whole pixels, then the leading pixel at partial strength so the edge moves smoothly
	const float alpha = painted ? 0.7f : 0.5f;
	const float filled = bar_w * progress;
	const float whole = std::floor(filled);
	const SDL_FRect fill{track.x, track.y, whole, bar_h};
	SDL_SetRenderDrawColorFloat(renderer, 1.0f, 1.0f, 1.0f, alpha);
	SDL_RenderFillRect(renderer, &fill);
	if (filled > whole && whole < bar_w) {
		const SDL_FRect edge{track.x + whole, track.y, 1.0f, bar_h};
		SDL_SetRenderDrawColorFloat(renderer, 1.0f, 1.0f, 1.0f, alpha * (filled - whole));
		SDL_RenderFillRect(renderer, &edge);
	}
}

// Paint the splash itself: the Candy Factory image cropped to fill, or the star field
bool paint_splash(NativeState& state, int width, int height) {
	SDL_Renderer* renderer = state.renderer.get();
	SDL_Texture* splash = state.loading_splash;
	float splash_w = 0.0f;
	float splash_h = 0.0f;
	const bool painted = splash != nullptr && width > 0 && height > 0 &&
		SDL_GetTextureSize(splash, &splash_w, &splash_h) && splash_w > 0.0f && splash_h > 0.0f;
	if (painted) {
		// Fill the window, cropping the painted splash's overflow evenly
		const float fit = std::max(width / splash_w, height / splash_h);
		const float crop_w = width / fit;
		const float crop_h = height / fit;
		const SDL_FRect source{(splash_w - crop_w) / 2.0f, (splash_h - crop_h) / 2.0f, crop_w, crop_h};
		SDL_RenderTexture(renderer, splash, &source, nullptr);
	} else {
		StarField(
			renderer, static_cast<float>(width), static_cast<float>(height),
			static_cast<float>(state.window_state.scale), state.loading_seed
		).draw();
	}
	return painted;
}

// Render the splash once per window size; expects the window as the render target
bool ensure_loading_background(NativeState& state, int width, int height) {
	SDL_Renderer* renderer = state.renderer.get();
	if (state.loading_background != nullptr && state.loading_background_w == width &&
		state.loading_background_h == height) {
		return true;
	}
	if (state.loading_background != nullptr) {
		SDL_DestroyTexture(state.loading_background);
		state.loading_background = nullptr;
	}
	if (width <= 0 || height <= 0) {
		return false;
	}
	SDL_Texture* background =
		SDL_CreateTexture(renderer, SDL_PIXELFORMAT_ARGB8888, SDL_TEXTUREACCESS_TARGET, width, height);
	if (background == nullptr) {
		return false;
	}
	SDL_SetTextureBlendMode(background, SDL_BLENDMODE_NONE);
	SDL_SetRenderTarget(renderer, background);
	paint_splash(state, width, height);
	SDL_SetRenderTarget(renderer, nullptr);
	state.loading_background = background;
	state.loading_background_w = width;
	state.loading_background_h = height;
	return true;
}

// One splash frame with the bar at progress (below 0 for none); expects the window as the target
void draw_loading_frame(NativeState& state, float progress = -1.0f) {
	SDL_Renderer* renderer = state.renderer.get();
	int width = 0;
	int height = 0;
	SDL_GetWindowSizeInPixels(state.window.get(), &width, &height);
	if (ensure_loading_background(state, width, height)) {
		SDL_RenderTexture(renderer, state.loading_background, nullptr, nullptr);
	} else {
		paint_splash(state, width, height);
	}
	draw_loading_bar(
		renderer, static_cast<float>(width), static_cast<float>(height),
		static_cast<float>(state.window_state.scale), progress, state.loading_splash != nullptr
	);
	SDL_RenderPresent(renderer);
}

// Startup progress reported by Python, timed against earlier launches so the bar
// can show an estimate of elapsed loading time instead of the raw stage values
struct LoadingTimeline {
	std::mutex mutex;
	std::uint64_t start_ns = 0;
	// (progress, ms) from earlier launches, then this launch's marks
	std::vector<std::pair<float, float>> previous;
	std::vector<std::pair<float, float>> marks;
	// What the next launch should use; filled when loading finishes
	std::vector<std::pair<float, float>> merged;
	float shown = 0.0f;
	// The bar's speed, in progress per second
	float speed = 0.0f;
	std::uint64_t shown_at_ns = 0;
};

LoadingTimeline g_timeline;

// A call into the bridge from Python's loading thread, run on the main thread
struct MainCall {
	PyObject* callable = nullptr;
	PyObject* const* args = nullptr;
	std::size_t nargs = 0;
	PyObject* kwnames = nullptr;
	PyObject* result = nullptr;
	PyObject* error = nullptr;
	bool done = false;
};

// While Python loads on its own thread the main thread keeps the window alive,
// running the SDL work other threads ask for between splash frames. Nobody
// waits for the GIL while holding this mutex.
struct LoadingThread {
	std::mutex mutex;
	std::condition_variable wake;
	std::condition_variable finished;
	std::deque<MainCall*> calls;
	bool active = false;
	bool step_done = false;
	std::thread::id main_thread;
};

LoadingThread g_loading;
std::atomic<bool> g_marshal_calls{false};

bool on_main_thread() {
	return std::this_thread::get_id() == g_loading.main_thread;
}

float timeline_ms(std::uint64_t now_ns) {
	return now_ns > g_timeline.start_ns ? static_cast<float>(now_ns - g_timeline.start_ns) / 1e6f : 0.0f;
}

void start_timeline(const std::vector<std::pair<float, float>>& previous) {
	std::lock_guard lock(g_timeline.mutex);
	g_timeline.start_ns = SDL_GetTicksNS();
	g_timeline.previous = previous;
}

void record_progress(float progress) {
	const std::uint64_t now = SDL_GetTicksNS();
	std::lock_guard lock(g_timeline.mutex);
	if (g_timeline.start_ns == 0 || !g_timeline.merged.empty() ||
		(!g_timeline.marks.empty() && progress <= g_timeline.marks.back().first)) {
		return;
	}
	g_timeline.marks.emplace_back(progress, timeline_ms(now));
}

// When an earlier launch reached progress, interpolated between its marks
float profile_ms(const std::vector<std::pair<float, float>>& profile, float progress) {
	const auto next = std::lower_bound(
		profile.begin(), profile.end(), progress,
		[](const std::pair<float, float>& mark, float value) { return mark.first < value; }
	);
	if (next == profile.begin()) {
		return next->second;
	}
	if (next == profile.end()) {
		return profile.back().second;
	}
	const auto& [progress_after, ms_after] = *next;
	const auto& [progress_before, ms_before] = *(next - 1);
	return ms_before + (ms_after - ms_before) * (progress - progress_before) / (progress_after - progress_before);
}

struct LoadingEstimate {
	// Fraction of the expected loading time that has passed
	float progress = 0.0f;
	// Time still to go at this launch's pace; below 0 with no earlier timings
	float remaining_ms = -1.0f;
};

// Where loading should be by now; the caller holds the mutex. Between marks it runs
// on at this launch's pace, easing to a stop short of the next mark the earlier
// launch saw, so it never has to step back.
LoadingEstimate estimate_progress(float now_ms) {
	const float current = g_timeline.marks.empty() ? 0.0f : g_timeline.marks.back().first;
	const float reached_ms = g_timeline.marks.empty() ? 0.0f : g_timeline.marks.back().second;
	const std::vector<std::pair<float, float>>& profile = g_timeline.previous;
	if (profile.size() < 2) {
		return {current, -1.0f};
	}
	const float total = profile.back().second;
	const float expected = profile_ms(profile, current);
	const auto next = std::upper_bound(
		profile.begin(), profile.end(), current + 1e-5f,
		[](float value, const std::pair<float, float>& mark) { return value < mark.first; }
	);
	if (next == profile.end()) {
		const float progress = std::min(1.0f, expected / total);
		return {progress, (1.0f - progress) * total};
	}
	// This launch against the earlier one, damped while there's little to go on
	const float pace = std::clamp((reached_ms + 300.0f) / (expected + 300.0f), 0.4f, 3.0f);
	const float segment = std::max(1.0f, next->second - expected);
	const float elapsed = std::max(0.0f, now_ms - reached_ms) / pace;
	const float knee = 0.8f * segment;
	float advance = elapsed;
	if (elapsed > knee) {
		const float tail = segment - knee;
		advance = knee + tail * (1.0f - std::exp(-(elapsed - knee) / tail));
	}
	const float progress = std::min(1.0f, (expected + advance) / total);
	return {progress, (1.0f - progress) * total * pace};
}

// The bar's position for a frame drawn now, never moving backwards. With earlier
// timings it sets a speed that would fill the bar a little before the estimated
// finish, and changes that speed gradually (dropping it more slowly than raising it),
// so early or late marks bend its speed instead of jolting it. It slows only as it
// nears 15% past the estimate, and may then sit full until loading ends: a steady
// speed matters more than filling exactly on time. Without earlier timings it eases
// toward the reported progress.
float displayed_progress() {
	constexpr float kRiseSeconds = 0.3f;
	constexpr float kFallSeconds = 1.0f;
	constexpr float kLead = 0.15f;
	// Aim to fill when this share of the estimated remaining time has passed
	constexpr float kFinishEarly = 0.92f;
	const std::uint64_t now = SDL_GetTicksNS();
	std::lock_guard lock(g_timeline.mutex);
	const LoadingEstimate estimate = estimate_progress(timeline_ms(now));
	const bool first = g_timeline.shown_at_ns == 0;
	const float seconds = first ? 0.0f : static_cast<float>(now - g_timeline.shown_at_ns) / 1e9f;
	g_timeline.shown_at_ns = now;
	float& shown = g_timeline.shown;
	if (estimate.remaining_ms < 0.0f) {
		if (estimate.progress > shown) {
			shown += (estimate.progress - shown) * (1.0f - std::exp(-seconds / 0.05f));
		}
		return shown;
	}
	const float want = (1.0f - shown) / std::max(0.05f, estimate.remaining_ms * kFinishEarly / 1000.0f);
	float& speed = g_timeline.speed;
	if (first) {
		speed = want;
	} else {
		const float settle = want > speed ? kRiseSeconds : kFallSeconds;
		speed += (want - speed) * (1.0f - std::exp(-seconds / settle));
	}
	const float limit = estimate.progress + kLead;
	const float room = limit >= 1.0f ? 1.0f : std::clamp((limit - shown) / kLead, 0.0f, 1.0f);
	shown = std::min(1.0f, shown + std::max(0.0f, speed) * room * seconds);
	return shown;
}

// Blend this launch into the earlier timings, thinned to marks at least 0.4% apart
void finish_timeline() {
	const std::uint64_t now = SDL_GetTicksNS();
	std::lock_guard lock(g_timeline.mutex);
	if (g_timeline.start_ns == 0 || g_timeline.marks.empty() || !g_timeline.merged.empty()) {
		return;
	}
	std::vector<std::pair<float, float>> timings{{0.0f, 0.0f}};
	for (const auto& mark : g_timeline.marks) {
		if (mark.first < 1.0f && mark.first - timings.back().first >= 0.004f) {
			timings.push_back(mark);
		}
	}
	timings.emplace_back(1.0f, timeline_ms(now));
	if (g_timeline.previous.size() >= 2) {
		for (auto& [progress, ms] : timings) {
			ms = 0.6f * ms + 0.4f * profile_ms(g_timeline.previous, progress);
		}
	}
	for (std::size_t index = 1; index < timings.size(); ++index) {
		timings[index].second = std::max(timings[index].second, timings[index - 1].second);
	}
	g_timeline.merged = std::move(timings);
}

bool initialise_native_app(NativeState& state, int argc, char** argv) {
	// Under the instance lock, so no running instance has these files open
	const UserDirectories directories = user_directories(argv[0]);
	migrate_to_split_directories(directories);
	state.user_data_directory = directories.data;
	state.config_directory = directories.config;
	state.state_directory = directories.state;
	// Fall back to the data directory when a sandbox can't write the XDG one
	for (std::filesystem::path* directory : {&state.config_directory, &state.state_directory}) {
		std::error_code directory_error;
		std::filesystem::create_directories(*directory, directory_error);
		if (directory_error) {
			std::cerr << "Tauon: unable to create " << directory->string() << ", using "
				<< state.user_data_directory.string() << ": " << directory_error.message() << '\n';
			*directory = state.user_data_directory;
		}
	}
	state.window_state = load_window_state(state.state_directory / "window-state.json");
	configure_video_environment(state.config_directory);
	configure_sdl_metadata();
	if (!SDL_Init(SDL_INIT_VIDEO | SDL_INIT_EVENTS)) {
		const std::string error = SDL_GetError();
		std::string message = "SDL initialisation failed: " + error;
		if (error.find("GLX") != std::string::npos) {
			message += "\nIf you're using Flatpak, try running `flatpak update`.";
		}
		show_startup_error(message);
		return false;
	}
	state.sdl_initialised = true;
	state.sdl_library_path = linked_sdl_library_path();
	state.hidden = has_argument(argc, argv, "--tray");

	// Create hidden even for a normal launch so the compositor never exposes an
	// empty window between creation and the first rendered splash.
	SDL_WindowFlags flags = SDL_WINDOW_RESIZABLE | SDL_WINDOW_TRANSPARENT | SDL_WINDOW_HIGH_PIXEL_DENSITY |
		SDL_WINDOW_HIDDEN;
	if (state.window_state.borderless) {
		flags |= SDL_WINDOW_BORDERLESS;
	}
	if (std::getenv("GAMESCOPE_WAYLAND_DISPLAY") != nullptr) {
		flags |= SDL_WINDOW_FULLSCREEN;
	}

	const SDL_PropertiesID window_properties = SDL_CreateProperties();
	if (window_properties == 0) {
		std::cerr << "Tauon: window property creation failed: " << SDL_GetError() << '\n';
		return false;
	}
	SDL_SetStringProperty(window_properties, SDL_PROP_WINDOW_CREATE_TITLE_STRING, "Tauon");
	SDL_SetNumberProperty(window_properties, SDL_PROP_WINDOW_CREATE_WIDTH_NUMBER, state.window_state.width);
	SDL_SetNumberProperty(window_properties, SDL_PROP_WINDOW_CREATE_HEIGHT_NUMBER, state.window_state.height);
	SDL_SetNumberProperty(window_properties, SDL_PROP_WINDOW_CREATE_FLAGS_NUMBER, flags);
	if (state.window_state.position && (flags & SDL_WINDOW_FULLSCREEN) == 0) {
		SDL_SetNumberProperty(
			window_properties,
			SDL_PROP_WINDOW_CREATE_X_NUMBER,
			state.window_state.position->first
		);
		SDL_SetNumberProperty(
			window_properties,
			SDL_PROP_WINDOW_CREATE_Y_NUMBER,
			state.window_state.position->second
		);
	}
	state.window.reset(SDL_CreateWindowWithProperties(window_properties));
	SDL_DestroyProperties(window_properties);
	if (!state.window) {
		const std::string error = SDL_GetError();
		const std::filesystem::path x11_preference = state.config_directory / "x11";
		std::error_code remove_error;
		if (error == "x11 not available" && std::filesystem::remove(x11_preference, remove_error)) {
			// Known issue on Flatpak - https://github.com/Taiko2k/Tauon/issues/1034
			show_startup_error("X11 is not available, so the Xwayland preference was disabled. Please restart Tauon.");
		} else {
			show_startup_error("Window creation failed: " + error);
		}
		return false;
	}
	if (!state.window_state.from_file && (flags & SDL_WINDOW_FULLSCREEN) == 0) {
		apply_default_window_scale(state.window.get(), state.window_state);
	}
	SDL_SetWindowOpacity(state.window.get(), static_cast<float>(state.window_state.opacity));
	if (state.window_state.maximized && (flags & SDL_WINDOW_FULLSCREEN) == 0) {
		SDL_MaximizeWindow(state.window.get());
	}

	std::error_code software_error;
	const bool software = state.window_state.software_renderer ||
		std::filesystem::exists(state.config_directory / "software", software_error);
	const char* preferred_driver = nullptr;
	if (software) {
		std::cerr << "Tauon: using the software renderer\n";
		preferred_driver = "software";
		// Popup and tooltip windows ask SDL for its default renderer
		SDL_SetHint(SDL_HINT_RENDER_DRIVER, "software");
	}
	// SDL_RENDER_DRIVER only applies when no driver is named
	for (int index = 0; preferred_driver == nullptr && std::getenv("SDL_RENDER_DRIVER") == nullptr; ++index) {
		const char* driver = SDL_GetRenderDriver(index);
		if (driver == nullptr) {
			break;
		}
		if (std::string_view(driver) == "opengl") {
			preferred_driver = "opengl";
			break;
		}
	}

	state.renderer.reset(SDL_CreateRenderer(state.window.get(), preferred_driver));
	if (!state.renderer && preferred_driver != nullptr) {
		SDL_ClearError();
		state.renderer.reset(SDL_CreateRenderer(state.window.get(), nullptr));
	}
	if (!state.renderer) {
		show_startup_error(std::string("Renderer creation failed: ") + SDL_GetError());
		return false;
	}

	set_launcher_owned(state.window.get(), state.renderer.get());
	prepare_system_cursors();
	SDL_SetRenderDrawBlendMode(state.renderer.get(), SDL_BLENDMODE_BLEND);
	SDL_SetRenderVSync(state.renderer.get(), 1);
	g_loading.main_thread = std::this_thread::get_id();
	start_timeline(state.window_state.startup_timings);
	if (!state.hidden) {
		// Prime the renderer while hidden, then synchronously map the native
		// window. SDL window operations are asynchronous on several backends
		// (including Cocoa), so without SDL_SyncWindow() it might not become
		// visible until Python begins polling events.
		state.loading_seed = std::random_device{}();
		state.loading_splash = state.window_state.aqua_splash
			? load_aqua_splash(state.renderer.get(), state.state_directory / "aqua-splash.bmp")
			: nullptr;
		state.loading = true;
		draw_loading_frame(state, 0.0f);
		if (!SDL_ShowWindow(state.window.get())) {
			std::cerr << "Tauon: failed to show the startup window: " << SDL_GetError() << '\n';
			return false;
		}
		// A window created hidden is not treated like a newly created visible
		// application window by every backend. Explicitly request focus now that
		// the splash is mapped, matching the legacy Python startup path.
		if (!SDL_RaiseWindow(state.window.get())) {
			std::cerr << "Tauon: startup window focus request was declined: " << SDL_GetError() << '\n';
		}
		if (!SDL_SyncWindow(state.window.get())) {
			std::cerr << "Tauon: failed to synchronize the startup window: " << SDL_GetError() << '\n';
			return false;
		}
		SDL_PumpEvents();
		// Present once more after mapping in case the video backend discarded the
		// hidden window's drawable contents.
		draw_loading_frame(state, 0.0f);
		SDL_PumpEvents();
	}
	return true;
}

void release_loading_textures(NativeState& state) {
	state.loading = false;
	if (state.loading_splash != nullptr) {
		SDL_DestroyTexture(state.loading_splash);
		state.loading_splash = nullptr;
	}
	if (state.loading_background != nullptr) {
		SDL_DestroyTexture(state.loading_background);
		state.loading_background = nullptr;
	}
}

void finish_loading(NativeState& state) {
	finish_timeline();
	release_loading_textures(state);
}

void shutdown_native_sdl(NativeState& state) {
	release_loading_textures(state);
	set_launcher_owned(nullptr, nullptr);
#if defined(_WIN32)
	// SDL and GTK can have background DLL callbacks still in flight while the
	// process is shutting down. Destroying the SDL objects here can race those
	// callbacks and cause an access violation. The process exits immediately
	// after this cleanup path, so let Windows reclaim these resources.
	(void)state.renderer.release();
	(void)state.window.release();
	state.sdl_initialised = false;
#else
	state.renderer.reset();
	state.window.reset();
	if (state.sdl_initialised) {
		SDL_Quit();
		state.sdl_initialised = false;
	}
#endif
}

void shutdown_native_app(NativeState& state) {
	shutdown_native_sdl(state);
#if defined(_WIN32)
	if (state.instance_lock_handle != INVALID_HANDLE_VALUE) {
		CloseHandle(state.instance_lock_handle);
		state.instance_lock_handle = INVALID_HANDLE_VALUE;
	}
#else
	if (state.instance_lock_fd != -1) {
		close(state.instance_lock_fd);
		state.instance_lock_fd = -1;
	}
#endif
}

PyObject* bridge_is_active(PyObject*, PyObject*) {
	return PyBool_FromLong(g_state != nullptr ? 1 : 0);
}

PyObject* bridge_window_address(PyObject*, PyObject*) {
	if (g_state == nullptr || !g_state->window) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's native window is unavailable");
		return nullptr;
	}
	return native_window_handle(g_state->window.get());
}

PyObject* bridge_renderer_address(PyObject*, PyObject*) {
	if (g_state == nullptr || !g_state->renderer) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's native renderer is unavailable");
		return nullptr;
	}
	return native_renderer_handle(g_state->renderer.get());
}

PyObject* bridge_window_size(PyObject*, PyObject*) {
	if (g_state == nullptr || !g_state->window) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's native window is unavailable");
		return nullptr;
	}
	int width = 0;
	int height = 0;
	if (!SDL_GetWindowSize(g_state->window.get(), &width, &height)) {
		PyErr_SetString(PyExc_RuntimeError, SDL_GetError());
		return nullptr;
	}
	return Py_BuildValue("(ii)", width, height);
}

PyObject* bridge_renderer_name(PyObject*, PyObject*) {
	if (g_state == nullptr || !g_state->renderer) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's native renderer is unavailable");
		return nullptr;
	}
	const char* name = SDL_GetRendererName(g_state->renderer.get());
	if (name == nullptr) {
		PyErr_SetString(PyExc_RuntimeError, SDL_GetError());
		return nullptr;
	}
	return PyUnicode_FromString(name);
}

// path::string() on Windows is the ANSI code page, but Python expects UTF-8
PyObject* python_path(const std::filesystem::path& path) {
#if defined(_WIN32)
	const std::wstring& text = path.native();
	return PyUnicode_FromWideChar(text.c_str(), static_cast<Py_ssize_t>(text.size()));
#else
	return PyUnicode_DecodeFSDefault(path.c_str());
#endif
}

PyObject* bridge_sdl_library_path(PyObject*, PyObject*) {
	if (g_state == nullptr || g_state->sdl_library_path.empty()) {
		Py_RETURN_NONE;
	}
	return python_path(g_state->sdl_library_path);
}

PyObject* bridge_user_data_directory(PyObject*, PyObject*) {
	if (g_state == nullptr || g_state->user_data_directory.empty()) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's user data directory is unavailable");
		return nullptr;
	}
	return python_path(g_state->user_data_directory);
}

PyObject* bridge_config_directory(PyObject*, PyObject*) {
	if (g_state == nullptr || g_state->config_directory.empty()) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's config directory is unavailable");
		return nullptr;
	}
	return python_path(g_state->config_directory);
}

PyObject* bridge_state_directory(PyObject*, PyObject*) {
	if (g_state == nullptr || g_state->state_directory.empty()) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's state directory is unavailable");
		return nullptr;
	}
	return python_path(g_state->state_directory);
}

PyObject* bridge_executable_directory(PyObject*, PyObject*) {
	if (g_state == nullptr || g_state->executable_path.empty()) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's executable directory is unavailable");
		return nullptr;
	}
	return python_path(g_state->executable_path.parent_path());
}

PyObject* bridge_bundled_library_directory(PyObject*, PyObject*) {
	if (g_state == nullptr || !is_bundled_install(g_state->executable_path)) {
		Py_RETURN_NONE;
	}
	return python_path(bundled_library_directory(g_state->executable_path));
}

PyObject* bridge_portable_mode(PyObject*, PyObject*) {
	return PyBool_FromLong(g_state != nullptr && g_state->portable ? 1 : 0);
}

PyObject* bridge_owns_instance_lock(PyObject*, PyObject*) {
	if (g_state == nullptr) {
		Py_RETURN_FALSE;
	}
#if defined(_WIN32)
	return PyBool_FromLong(g_state->instance_lock_handle != INVALID_HANDLE_VALUE ? 1 : 0);
#else
	return PyBool_FromLong(g_state->instance_lock_fd != -1 ? 1 : 0);
#endif
}

bool dict_set_owned(PyObject* dictionary, const char* key, PyObject* value) {
	if (value == nullptr) {
		return false;
	}
	const int result = PyDict_SetItemString(dictionary, key, value);
	Py_DECREF(value);
	return result == 0;
}

bool dict_set_long(PyObject* dictionary, const char* key, long long value) {
	return dict_set_owned(dictionary, key, PyLong_FromLongLong(value));
}

bool dict_set_unsigned(PyObject* dictionary, const char* key, unsigned long long value) {
	return dict_set_owned(dictionary, key, PyLong_FromUnsignedLongLong(value));
}

bool dict_set_float(PyObject* dictionary, const char* key, double value) {
	return dict_set_owned(dictionary, key, PyFloat_FromDouble(value));
}

bool dict_set_bytes(PyObject* dictionary, const char* key, const char* value) {
	return dict_set_owned(dictionary, key, PyBytes_FromString(value != nullptr ? value : ""));
}

PyObject* event_to_dictionary(const SDL_Event& event) {
	PyObject* result = PyDict_New();
	if (result == nullptr || !dict_set_unsigned(result, "type", event.type)) {
		Py_XDECREF(result);
		return nullptr;
	}

	bool valid = true;
	switch (event.type) {
	case SDL_EVENT_GAMEPAD_ADDED:
		valid = dict_set_unsigned(result, "which", event.gdevice.which);
		break;
	case SDL_EVENT_GAMEPAD_AXIS_MOTION:
		valid = dict_set_unsigned(result, "axis", event.gaxis.axis) &&
			dict_set_long(result, "value", event.gaxis.value);
		break;
	case SDL_EVENT_GAMEPAD_BUTTON_DOWN:
	case SDL_EVENT_GAMEPAD_BUTTON_UP:
		valid = dict_set_unsigned(result, "button", event.gbutton.button);
		break;
	case SDL_EVENT_DROP_TEXT:
	case SDL_EVENT_DROP_FILE:
		valid = dict_set_bytes(result, "data", event.drop.data) &&
			dict_set_float(result, "x", event.drop.x) &&
			dict_set_float(result, "y", event.drop.y);
		break;
	case SDL_EVENT_DROP_BEGIN:
	case SDL_EVENT_DROP_POSITION:
	case SDL_EVENT_DROP_COMPLETE:
		valid = dict_set_float(result, "x", event.drop.x) &&
			dict_set_float(result, "y", event.drop.y);
		break;
	case SDL_EVENT_TEXT_EDITING:
		valid = dict_set_bytes(result, "text", event.edit.text);
		break;
	case SDL_EVENT_TEXT_INPUT:
		valid = dict_set_bytes(result, "text", event.text.text);
		break;
	case SDL_EVENT_MOUSE_MOTION:
		valid = dict_set_unsigned(result, "window_id", event.motion.windowID) &&
			dict_set_float(result, "x", event.motion.x) &&
			dict_set_float(result, "y", event.motion.y);
		break;
	case SDL_EVENT_MOUSE_BUTTON_DOWN:
	case SDL_EVENT_MOUSE_BUTTON_UP:
		valid = dict_set_unsigned(result, "window_id", event.button.windowID) &&
			dict_set_unsigned(result, "button", event.button.button) &&
			dict_set_float(result, "x", event.button.x) &&
			dict_set_float(result, "y", event.button.y);
		break;
	case SDL_EVENT_KEY_DOWN:
	case SDL_EVENT_KEY_UP:
		// text_key: the key's character on the current layout with this event's modifiers.
		// key gives Latin letters on non-Latin layouts (SDL_HINT_KEYCODE_OPTIONS).
		valid = dict_set_unsigned(result, "key", event.key.key) &&
			dict_set_unsigned(result, "scancode", event.key.scancode) &&
			dict_set_unsigned(result, "text_key", SDL_GetKeyFromScancode(event.key.scancode, event.key.mod, false));
		break;
	case SDL_EVENT_MOUSE_WHEEL:
		valid = dict_set_float(result, "y", event.wheel.y) &&
			dict_set_long(result, "integer_y", event.wheel.integer_y);
		break;
	case SDL_EVENT_FINGER_DOWN:
	case SDL_EVENT_FINGER_UP:
	case SDL_EVENT_FINGER_MOTION:
	case SDL_EVENT_FINGER_CANCELED:
		valid = dict_set_unsigned(result, "finger_id", event.tfinger.fingerID) &&
			dict_set_float(result, "x", event.tfinger.x) &&
			dict_set_float(result, "y", event.tfinger.y) &&
			dict_set_float(result, "dx", event.tfinger.dx) &&
			dict_set_float(result, "dy", event.tfinger.dy);
		break;
	default:
		if (event.type >= SDL_EVENT_WINDOW_FIRST && event.type <= SDL_EVENT_WINDOW_LAST) {
			valid = dict_set_unsigned(result, "window_id", event.window.windowID) &&
				dict_set_long(result, "data1", event.window.data1) &&
				dict_set_long(result, "data2", event.window.data2);
		}
		break;
	}

	if (!valid) {
		Py_DECREF(result);
		return nullptr;
	}
	return result;
}

PyObject* bridge_poll_events(PyObject*, PyObject*) {
	PyObject* events = PyList_New(0);
	if (events == nullptr) {
		return nullptr;
	}

	SDL_Event event;
	while (true) {
		bool received = false;
		TAUON_WITHOUT_GIL(received = SDL_PollEvent(&event));
		if (!received) {
			break;
		}
		PyObject* dictionary = event_to_dictionary(event);
		if (dictionary == nullptr || PyList_Append(events, dictionary) != 0) {
			Py_XDECREF(dictionary);
			Py_DECREF(events);
			return nullptr;
		}
		Py_DECREF(dictionary);
	}
	return events;
}

PyObject* bridge_wait_for_event(PyObject*, PyObject* argument) {
	const long timeout = PyLong_AsLong(argument);
	if (timeout == -1 && PyErr_Occurred()) {
		return nullptr;
	}
	if (timeout < 0 || timeout > 60000) {
		PyErr_SetString(PyExc_ValueError, "event wait timeout must be between 0 and 60000 milliseconds");
		return nullptr;
	}
	bool received = false;
	Py_BEGIN_ALLOW_THREADS
	received = SDL_WaitEventTimeout(nullptr, static_cast<Sint32>(timeout));
	Py_END_ALLOW_THREADS
	return PyBool_FromLong(received ? 1 : 0);
}

PyObject* bridge_wake_event_loop(PyObject*, PyObject*) {
	SDL_Event event{};
	event.type = SDL_EVENT_USER;
	return PyBool_FromLong(SDL_PushEvent(&event) ? 1 : 0);
}

PyObject* bridge_key_from_name(PyObject*, PyObject* argument) {
	const char* name = PyUnicode_AsUTF8(argument);
	if (name == nullptr) return nullptr;
	return PyLong_FromUnsignedLong(SDL_GetKeyFromName(name));
}

PyObject* bridge_scancode_from_name(PyObject*, PyObject* argument) {
	const char* name = PyUnicode_AsUTF8(argument);
	if (name == nullptr) return nullptr;
	return PyLong_FromLong(SDL_GetScancodeFromName(name));
}

PyObject* bridge_init_subsystem(PyObject*, PyObject* argument) {
	const unsigned long flags = PyLong_AsUnsignedLong(argument);
	if (PyErr_Occurred()) return nullptr;
	return PyBool_FromLong(SDL_InitSubSystem(static_cast<SDL_InitFlags>(flags)) ? 1 : 0);
}

PyObject* bridge_pump_events(PyObject*, PyObject*) {
	TAUON_WITHOUT_GIL(SDL_PumpEvents());
	Py_RETURN_NONE;
}

// Redraw the splash with the bar at progress, keeping Python's render state
void redraw_loading_screen(NativeState& state, float progress) {
	SDL_Renderer* renderer = state.renderer.get();
	SDL_Window* window = state.window.get();
	if ((SDL_GetWindowFlags(window) & (SDL_WINDOW_HIDDEN | SDL_WINDOW_MINIMIZED)) != 0) {
		return;
	}
	SDL_Texture* target = SDL_GetRenderTarget(renderer);
	float r = 0.0f;
	float g = 0.0f;
	float b = 0.0f;
	float a = 0.0f;
	SDL_GetRenderDrawColorFloat(renderer, &r, &g, &b, &a);
	SDL_BlendMode blend = SDL_BLENDMODE_BLEND;
	SDL_GetRenderDrawBlendMode(renderer, &blend);
	SDL_SetRenderTarget(renderer, nullptr);
	const bool clipped = SDL_RenderClipEnabled(renderer);
	SDL_Rect clip{};
	if (clipped) {
		SDL_GetRenderClipRect(renderer, &clip);
		SDL_SetRenderClipRect(renderer, nullptr);
	}
	SDL_SetRenderDrawBlendMode(renderer, SDL_BLENDMODE_BLEND);
	draw_loading_frame(state, progress);
	if (clipped) {
		SDL_SetRenderClipRect(renderer, &clip);
	}
	SDL_SetRenderTarget(renderer, target);
	SDL_SetRenderDrawBlendMode(renderer, blend);
	SDL_SetRenderDrawColorFloat(renderer, r, g, b, a);
}

void draw_progress_frame(NativeState& state) {
	if (state.loading && state.window && state.renderer) {
		redraw_loading_screen(state, displayed_progress());
	}
}

PyObject* bridge_loading_progress(PyObject*, PyObject* argument) {
	const double progress = PyFloat_AsDouble(argument);
	if (PyErr_Occurred()) return nullptr;
	record_progress(static_cast<float>(std::clamp(progress, 0.0, 1.0)));
	// The loading loop draws while Python loads on its own thread
	if (g_marshal_calls.load() || !on_main_thread() || g_state == nullptr) {
		Py_RETURN_NONE;
	}
	Py_BEGIN_ALLOW_THREADS
	SDL_PumpEvents();
	// Each present waits for vsync, so draw at most every 30 ms
	const std::uint64_t now = SDL_GetTicks();
	if (now - g_state->loading_drawn_at >= 30) {
		draw_progress_frame(*g_state);
		g_state->loading_drawn_at = now;
	}
	Py_END_ALLOW_THREADS
	Py_RETURN_NONE;
}

PyObject* bridge_finish_loading(PyObject*, PyObject*) {
	if (g_state != nullptr) {
		finish_loading(*g_state);
	}
	Py_RETURN_NONE;
}

// Run a bridge call on the main thread while the loading loop is running;
// called with the GIL held, and runs the call here once loading has ended
PyObject* call_on_main_thread(PyObject* callable, PyObject* const* args, std::size_t nargsf, PyObject* kwnames) {
	MainCall call;
	call.callable = callable;
	call.args = args;
	call.nargs = PyVectorcall_NARGS(nargsf);
	call.kwnames = kwnames;
	bool queued = false;
	{
		std::lock_guard lock(g_loading.mutex);
		if (g_loading.active) {
			g_loading.calls.push_back(&call);
			queued = true;
		}
	}
	if (!queued) {
		return PyObject_Vectorcall(callable, args, call.nargs, kwnames);
	}
	g_loading.wake.notify_one();
	Py_BEGIN_ALLOW_THREADS
	{
		std::unique_lock lock(g_loading.mutex);
		g_loading.finished.wait(lock, [&call] { return call.done; });
	}
	Py_END_ALLOW_THREADS
	if (call.result == nullptr) {
		PyErr_SetRaisedException(call.error);
		return nullptr;
	}
	return call.result;
}

// Run queued calls; the main thread enters without the GIL and leaves without it
void run_main_calls(PyThreadState*& thread_state) {
	for (;;) {
		MainCall* call = nullptr;
		{
			std::lock_guard lock(g_loading.mutex);
			if (g_loading.calls.empty()) {
				return;
			}
			call = g_loading.calls.front();
			g_loading.calls.pop_front();
		}
		PyEval_RestoreThread(thread_state);
		call->result = PyObject_Vectorcall(call->callable, call->args, call->nargs, call->kwnames);
		if (call->result == nullptr) {
			call->error = PyErr_GetRaisedException();
		}
		thread_state = PyEval_SaveThread();
		{
			std::lock_guard lock(g_loading.mutex);
			call->done = true;
		}
		g_loading.finished.notify_all();
	}
}

double display_refresh_rate(SDL_Window* window) {
	const SDL_DisplayMode* mode = SDL_GetCurrentDisplayMode(SDL_GetDisplayForWindow(window));
	if (mode != nullptr && mode->refresh_rate >= 20.0f && mode->refresh_rate <= 500.0f) {
		return mode->refresh_rate;
	}
	return 60.0;
}

// Start Python's loading thread with start(), then keep the window alive, draw the
// splash every refresh and run the loader's SDL calls until loading_step_done()
PyObject* bridge_run_loading(PyObject*, PyObject* start) {
	if (g_state == nullptr || !g_state->renderer || !on_main_thread()) {
		PyErr_SetString(PyExc_RuntimeError, "run_loading needs the launcher's main thread");
		return nullptr;
	}
	{
		std::lock_guard lock(g_loading.mutex);
		g_loading.active = true;
		g_loading.step_done = false;
	}
	g_marshal_calls.store(true);
	PyObject* started = PyObject_CallNoArgs(start);
	if (started == nullptr) {
		{
			std::lock_guard lock(g_loading.mutex);
			g_loading.active = false;
		}
		g_marshal_calls.store(false);
		return nullptr;
	}
	Py_DECREF(started);

	NativeState& state = *g_state;
	SDL_Renderer* renderer = state.renderer.get();
	PyThreadState* thread_state = PyEval_SaveThread();
	// Pace frames here instead, so queued calls never wait behind a vsync
	SDL_SetRenderVSync(renderer, 0);
	// One frame per refresh: drawing more often kept the main thread from the loader's calls
	const auto frame = std::chrono::nanoseconds(
		static_cast<std::int64_t>(1e9 / display_refresh_rate(state.window.get()))
	);
	auto next_frame = std::chrono::steady_clock::now();
	for (;;) {
		run_main_calls(thread_state);
		{
			std::lock_guard lock(g_loading.mutex);
			if (g_loading.step_done && g_loading.calls.empty()) {
				// Calls from here on run on their own threads, as before loading
				g_loading.active = false;
				g_marshal_calls.store(false);
				break;
			}
		}
		const auto now = std::chrono::steady_clock::now();
		if (now >= next_frame) {
			SDL_PumpEvents();
			draw_progress_frame(state);
			next_frame = now + frame;
		}
		std::unique_lock lock(g_loading.mutex);
		g_loading.wake.wait_until(lock, next_frame, [] {
			return !g_loading.calls.empty() || g_loading.step_done;
		});
	}
	SDL_SetRenderVSync(renderer, 1);
	PyEval_RestoreThread(thread_state);
	Py_RETURN_NONE;
}

PyObject* bridge_loading_step_done(PyObject*, PyObject*) {
	{
		std::lock_guard lock(g_loading.mutex);
		g_loading.step_done = true;
	}
	g_loading.wake.notify_all();
	Py_RETURN_NONE;
}

// This launch's timings blended with earlier ones once loading has finished, else the earlier ones
PyObject* bridge_loading_timings(PyObject*, PyObject*) {
	std::vector<std::pair<float, float>> timings;
	{
		std::lock_guard lock(g_timeline.mutex);
		timings = g_timeline.merged.empty() ? g_timeline.previous : g_timeline.merged;
	}
	PyObject* list = PyList_New(static_cast<Py_ssize_t>(timings.size() * 2));
	if (list == nullptr) return nullptr;
	for (std::size_t index = 0; index < timings.size(); ++index) {
		PyObject* progress = PyFloat_FromDouble(std::round(timings[index].first * 10000.0) / 10000.0);
		PyObject* ms = PyFloat_FromDouble(std::round(timings[index].second * 10.0) / 10.0);
		if (progress == nullptr || ms == nullptr) {
			Py_XDECREF(progress);
			Py_XDECREF(ms);
			Py_DECREF(list);
			return nullptr;
		}
		PyList_SET_ITEM(list, static_cast<Py_ssize_t>(index * 2), progress);
		PyList_SET_ITEM(list, static_cast<Py_ssize_t>(index * 2 + 1), ms);
	}
	return list;
}

// call_on_main(callable, *args): wrapped like every bridge function, so it runs
// on the main thread while Python loads elsewhere
PyObject* bridge_call_on_main(PyObject*, PyObject* args) {
	const Py_ssize_t count = PyTuple_GET_SIZE(args);
	if (count < 1) {
		PyErr_SetString(PyExc_TypeError, "call_on_main needs a callable");
		return nullptr;
	}
	PyObject* rest = PyTuple_GetSlice(args, 1, count);
	if (rest == nullptr) return nullptr;
	PyObject* result = PyObject_Call(PyTuple_GET_ITEM(args, 0), rest, nullptr);
	Py_DECREF(rest);
	return result;
}

PyObject* bridge_is_gamepad(PyObject*, PyObject* argument) {
	const unsigned long identifier = PyLong_AsUnsignedLong(argument);
	if (PyErr_Occurred()) return nullptr;
	return PyBool_FromLong(SDL_IsGamepad(static_cast<SDL_JoystickID>(identifier)) ? 1 : 0);
}

PyObject* bridge_open_gamepad(PyObject*, PyObject* argument) {
	const unsigned long identifier = PyLong_AsUnsignedLong(argument);
	if (PyErr_Occurred()) return nullptr;
	SDL_Gamepad* gamepad = SDL_OpenGamepad(static_cast<SDL_JoystickID>(identifier));
	if (gamepad == nullptr) {
		Py_RETURN_NONE;
	}
	return PyLong_FromVoidPtr(gamepad);
}

PyObject* bridge_gamepad_name(PyObject*, PyObject* argument) {
	const unsigned long identifier = PyLong_AsUnsignedLong(argument);
	if (PyErr_Occurred()) return nullptr;
	const char* name = SDL_GetGamepadNameForID(static_cast<SDL_JoystickID>(identifier));
	if (name == nullptr) Py_RETURN_NONE;
	return PyUnicode_FromString(name);
}

PyObject* bridge_sdl_version(PyObject*, PyObject*) {
	return PyLong_FromLong(SDL_GetVersion());
}

PyObject* bridge_set_clipboard_text(PyObject*, PyObject* argument) {
	if (!PyUnicode_Check(argument)) {
		PyErr_SetString(PyExc_TypeError, "clipboard text must be a string");
		return nullptr;
	}

	PyObject* encoded = PyUnicode_AsEncodedString(argument, "utf-8", "surrogateescape");
	if (encoded == nullptr) {
		return nullptr;
	}
	const char* text = PyBytes_AS_STRING(encoded);
	bool success = false;
	TAUON_WITHOUT_GIL(success = SDL_SetClipboardText(text));
	Py_DECREF(encoded);
	return PyBool_FromLong(success ? 1 : 0);
}

PyObject* bridge_get_clipboard_text(PyObject*, PyObject*) {
	char* text = nullptr;
	TAUON_WITHOUT_GIL(text = SDL_GetClipboardText());
	if (text == nullptr) {
		return PyUnicode_FromString("");
	}
	PyObject* result = PyUnicode_DecodeUTF8(text, static_cast<Py_ssize_t>(SDL_strlen(text)), "surrogateescape");
	SDL_free(text);
	return result;
}

PyObject* bridge_has_clipboard_text(PyObject*, PyObject*) {
	bool has_text = false;
	TAUON_WITHOUT_GIL(has_text = SDL_HasClipboardText());
	return PyBool_FromLong(has_text ? 1 : 0);
}

PyObject* bridge_show_error_message(PyObject*, PyObject* args) {
	const char* title = nullptr;
	const char* message = nullptr;
	PyObject* labels = nullptr;
	if (!PyArg_ParseTuple(args, "ss|O", &title, &message, &labels)) return nullptr;

	// The buttons are offered in order; the last one is the Escape default
	std::vector<SDL_MessageBoxButtonData> buttons;
	PyObject* sequence = nullptr;
	if (labels != nullptr && labels != Py_None) {
		// A tuple, so the label strings outlive the dialog even if another
		// thread changes the caller's list while the GIL is released
		sequence = PySequence_Tuple(labels);
		if (sequence == nullptr) return nullptr;
		const Py_ssize_t count = PyTuple_GET_SIZE(sequence);
		for (Py_ssize_t index = 0; index < count; ++index) {
			const char* text = PyUnicode_AsUTF8(PyTuple_GET_ITEM(sequence, index));
			if (text == nullptr) {
				Py_DECREF(sequence);
				return nullptr;
			}
			const SDL_MessageBoxButtonFlags flags = index == count - 1 ? SDL_MESSAGEBOX_BUTTON_ESCAPEKEY_DEFAULT : 0;
			buttons.push_back({flags, static_cast<int>(index), text});
		}
	}
	if (buttons.empty()) {
		buttons.push_back({SDL_MESSAGEBOX_BUTTON_RETURNKEY_DEFAULT | SDL_MESSAGEBOX_BUTTON_ESCAPEKEY_DEFAULT, 0, "OK"});
	}
	const SDL_MessageBoxData data{
		SDL_MESSAGEBOX_ERROR,
		g_state != nullptr ? g_state->window.get() : nullptr,
		title,
		message,
		static_cast<int>(buttons.size()),
		buttons.data(),
		nullptr,
	};
	int choice = -1;
	bool shown = false;
	TAUON_WITHOUT_GIL(shown = SDL_ShowMessageBox(&data, &choice));
	Py_XDECREF(sequence);
	if (!shown) {
		PyErr_SetString(PyExc_RuntimeError, SDL_GetError());
		return nullptr;
	}
	return PyLong_FromLong(choice);
}

// Folder dialog outcomes. SDL may run the callback on any thread, so it only
// queues the result and wakes the event loop; Python drains the queue.
struct FolderDialogResult {
	std::vector<std::string> paths;  // Empty when cancelled
	std::string error;
};

std::mutex folder_dialog_mutex;
std::vector<FolderDialogResult> folder_dialog_results;

void SDLCALL folder_dialog_done(void*, const char* const* filelist, int) {
	FolderDialogResult result;
	if (filelist == nullptr) {
		result.error = SDL_GetError();
		if (result.error.empty()) result.error = "Folder dialog failed";
	} else {
		for (const char* const* entry = filelist; *entry != nullptr; ++entry) {
			result.paths.emplace_back(*entry);
		}
	}
	{
		const std::lock_guard<std::mutex> lock(folder_dialog_mutex);
		folder_dialog_results.push_back(std::move(result));
	}
	SDL_Event event{};
	event.type = SDL_EVENT_USER;
	SDL_PushEvent(&event);
}

PyObject* bridge_show_open_folder_dialog(PyObject*, PyObject* args) {
	const char* location = nullptr;
	int many = 0;
	const char* title = nullptr;
	const char* accept = nullptr;
	if (!PyArg_ParseTuple(args, "|zpzz", &location, &many, &title, &accept)) return nullptr;

	const SDL_PropertiesID props = SDL_CreateProperties();
	if (props == 0) {
		PyErr_SetString(PyExc_RuntimeError, SDL_GetError());
		return nullptr;
	}
	if (g_state != nullptr) SDL_SetPointerProperty(props, SDL_PROP_FILE_DIALOG_WINDOW_POINTER, g_state->window.get());
	if (location != nullptr) SDL_SetStringProperty(props, SDL_PROP_FILE_DIALOG_LOCATION_STRING, location);
	SDL_SetBooleanProperty(props, SDL_PROP_FILE_DIALOG_MANY_BOOLEAN, many != 0);
	if (title != nullptr) SDL_SetStringProperty(props, SDL_PROP_FILE_DIALOG_TITLE_STRING, title);
	if (accept != nullptr) SDL_SetStringProperty(props, SDL_PROP_FILE_DIALOG_ACCEPT_STRING, accept);
	// SDL copies what it needs before returning
	TAUON_WITHOUT_GIL(SDL_ShowFileDialogWithProperties(SDL_FILEDIALOG_OPENFOLDER, folder_dialog_done, nullptr, props));
	SDL_DestroyProperties(props);
	Py_RETURN_NONE;
}

PyObject* bridge_take_folder_dialog_results(PyObject*, PyObject*) {
	std::vector<FolderDialogResult> results;
	{
		const std::lock_guard<std::mutex> lock(folder_dialog_mutex);
		results.swap(folder_dialog_results);
	}
	PyObject* list = PyList_New(0);
	if (list == nullptr) return nullptr;
	for (const FolderDialogResult& result : results) {
		PyObject* paths = PyList_New(0);
		if (paths == nullptr) {
			Py_DECREF(list);
			return nullptr;
		}
		for (const std::string& path : result.paths) {
			PyObject* text = PyUnicode_DecodeUTF8(path.data(), static_cast<Py_ssize_t>(path.size()), "surrogateescape");
			if (text == nullptr || PyList_Append(paths, text) != 0) {
				Py_XDECREF(text);
				Py_DECREF(paths);
				Py_DECREF(list);
				return nullptr;
			}
			Py_DECREF(text);
		}
		PyObject* item = Py_BuildValue("(Ns)", paths, result.error.c_str());
		if (item == nullptr || PyList_Append(list, item) != 0) {
			Py_XDECREF(item);
			Py_DECREF(list);
			return nullptr;
		}
		Py_DECREF(item);
	}
	return list;
}

PyObject* bridge_start_ipc_server(PyObject*, PyObject* handler) {
	if (g_state == nullptr || g_state->user_data_directory.empty()) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's user data directory is unavailable");
		return nullptr;
	}
	if (!PyCallable_Check(handler)) {
		PyErr_SetString(PyExc_TypeError, "command handler must be callable");
		return nullptr;
	}
	if (!ipc_start_server(g_state->user_data_directory, handler)) {
		return nullptr;
	}
	Py_RETURN_NONE;
}

PyObject* bridge_forward_arguments(PyObject*, PyObject* argv) {
	if (g_state == nullptr || g_state->user_data_directory.empty()) {
		PyErr_SetString(PyExc_RuntimeError, "Tauon's user data directory is unavailable");
		return nullptr;
	}
	PyObject* sequence = PySequence_Fast(argv, "arguments must be a sequence of strings");
	if (sequence == nullptr) return nullptr;
	std::vector<std::string> arguments;
	const Py_ssize_t count = PySequence_Fast_GET_SIZE(sequence);
	for (Py_ssize_t index = 1; index < count; ++index) {
		PyObject* encoded = PyUnicode_EncodeFSDefault(PySequence_Fast_GET_ITEM(sequence, index));
		if (encoded == nullptr) {
			Py_DECREF(sequence);
			return nullptr;
		}
		arguments.emplace_back(PyBytes_AS_STRING(encoded), static_cast<std::size_t>(PyBytes_GET_SIZE(encoded)));
		Py_DECREF(encoded);
	}
	Py_DECREF(sequence);
	int exit_code = 0;
	TAUON_WITHOUT_GIL(exit_code = forward_arguments(g_state->user_data_directory, arguments));
	return PyLong_FromLong(exit_code);
}

PyMethodDef bridge_methods[] = {
	{"is_active", bridge_is_active, METH_NOARGS, "Return whether Tauon is running under the native bootstrap."},
	{"window_address", bridge_window_address, METH_NOARGS, "Return the transitional native SDL_Window address."},
	{"renderer_address", bridge_renderer_address, METH_NOARGS, "Return the transitional native SDL_Renderer address."},
	{"window_size", bridge_window_size, METH_NOARGS, "Return the main window size in logical points."},
	{"renderer_name", bridge_renderer_name, METH_NOARGS, "Return the main renderer name."},
	{"sdl_library_path", bridge_sdl_library_path, METH_NOARGS, "Return the SDL library used by the native executable."},
	{"user_data_directory", bridge_user_data_directory, METH_NOARGS, "Return Tauon's native-resolved user data directory."},
	{"config_directory", bridge_config_directory, METH_NOARGS, "Return the directory holding tauon.conf and input.txt."},
	{"state_directory", bridge_state_directory, METH_NOARGS, "Return the directory holding logs, window state and other disposable state."},
	{"executable_directory", bridge_executable_directory, METH_NOARGS, "Return the directory containing the native executable."},
	{"bundled_library_directory", bridge_bundled_library_directory, METH_NOARGS, "Return the bundle's shared library directory, or None outside a bundle."},
	{"portable_mode", bridge_portable_mode, METH_NOARGS, "Return whether a portable marker was found beside the executable."},
	{"owns_instance_lock", bridge_owns_instance_lock, METH_NOARGS, "Return whether the native launcher owns Tauon's instance lock."},
	{"poll_events", bridge_poll_events, METH_NOARGS, "Poll pending SDL events into Python-owned dictionaries."},
	{"wait_for_event", bridge_wait_for_event, METH_O, "Wait for SDL activity without removing the pending event."},
	{"wake_event_loop", bridge_wake_event_loop, METH_NOARGS, "Wake the native SDL event loop."},
	{"key_from_name", bridge_key_from_name, METH_O, "Return an SDL keycode by name."},
	{"scancode_from_name", bridge_scancode_from_name, METH_O, "Return an SDL scancode by name."},
	{"init_subsystem", bridge_init_subsystem, METH_O, "Initialize an SDL subsystem."},
	{"pump_events", bridge_pump_events, METH_NOARGS, "Pump SDL events."},
	{"loading_progress", bridge_loading_progress, METH_O, "Pump SDL events and show startup progress (0 to 1) on the splash."},
	{"finish_loading", bridge_finish_loading, METH_NOARGS, "Release the splash once the first frame is ready."},
	{"run_loading", bridge_run_loading, METH_O, "Call start(), then keep the splash drawn and run the loading thread's SDL calls until loading_step_done()."},
	{"loading_step_done", bridge_loading_step_done, METH_NOARGS, "Tell run_loading that the loading thread is done."},
	{"loading_timings", bridge_loading_timings, METH_NOARGS, "Startup timings to save for the next launch, as a flat progress/ms list."},
	{"call_on_main", bridge_call_on_main, METH_VARARGS, "Call callable(*args) on the main thread."},
	{"is_gamepad", bridge_is_gamepad, METH_O, "Return whether a joystick is a gamepad."},
	{"open_gamepad", bridge_open_gamepad, METH_O, "Open a gamepad."},
	{"gamepad_name", bridge_gamepad_name, METH_O, "Return a gamepad name."},
	{"sdl_version", bridge_sdl_version, METH_NOARGS, "Return the linked SDL version."},
	{"set_clipboard_text", bridge_set_clipboard_text, METH_O, "Set UTF-8 text on the system clipboard."},
	{"get_clipboard_text", bridge_get_clipboard_text, METH_NOARGS, "Get UTF-8 text from the system clipboard."},
	{"has_clipboard_text", bridge_has_clipboard_text, METH_NOARGS, "Return whether the clipboard contains text."},
	{"show_error_message", bridge_show_error_message, METH_VARARGS, "Show a native error message box and return the index of the chosen button, or -1."},
	{"show_open_folder_dialog", bridge_show_open_folder_dialog, METH_VARARGS, "Open the system folder picker; the outcome arrives via take_folder_dialog_results."},
	{"take_folder_dialog_results", bridge_take_folder_dialog_results, METH_NOARGS, "Return and clear finished folder dialogs as (paths, error) tuples."},
	{"start_ipc_server", bridge_start_ipc_server, METH_O, "Serve launcher commands, calling handler(command, argument) on a background thread."},
	{"forward_arguments", bridge_forward_arguments, METH_O, "Send sys.argv style arguments to the running instance and return an exit code."},
	{nullptr, nullptr, 0, nullptr},
};

PyModuleDef bridge_module = {
	PyModuleDef_HEAD_INIT,
	"tauon_native",
	"Bridge to Tauon's native SDL bootstrap.",
	-1,
	bridge_methods,
	nullptr,
	nullptr,
	nullptr,
	nullptr,
};

// Wraps a bridge function so a call from another thread runs on the main thread
// while Python loads on its own thread; otherwise it calls straight through
struct MainThreadFunction {
	PyObject_HEAD
	PyObject* function;
	vectorcallfunc vectorcall;
};

PyObject* main_thread_function_call(PyObject* self, PyObject* const* args, std::size_t nargsf, PyObject* kwnames) {
	PyObject* function = reinterpret_cast<MainThreadFunction*>(self)->function;
	if (!g_marshal_calls.load(std::memory_order_relaxed) || on_main_thread()) {
		return PyObject_Vectorcall(function, args, nargsf, kwnames);
	}
	return call_on_main_thread(function, args, nargsf, kwnames);
}

void main_thread_function_dealloc(PyObject* self) {
	PyTypeObject* type = Py_TYPE(self);
	Py_XDECREF(reinterpret_cast<MainThreadFunction*>(self)->function);
	PyObject_Free(self);
	Py_DECREF(type);
}

// __name__, __doc__ and the rest come from the wrapped function
PyObject* main_thread_function_getattro(PyObject* self, PyObject* name) {
	return PyObject_GetAttr(reinterpret_cast<MainThreadFunction*>(self)->function, name);
}

PyObject* main_thread_function_repr(PyObject* self) {
	return PyObject_Repr(reinterpret_cast<MainThreadFunction*>(self)->function);
}

PyTypeObject* main_thread_function_type = nullptr;

bool ready_main_thread_function_type() {
	static PyMemberDef members[] = {
		{"__vectorcalloffset__", Py_T_PYSSIZET, offsetof(MainThreadFunction, vectorcall), Py_READONLY, nullptr},
		{nullptr, 0, 0, 0, nullptr},
	};
	static PyType_Slot slots[] = {
		{Py_tp_call, reinterpret_cast<void*>(PyVectorcall_Call)},
		{Py_tp_dealloc, reinterpret_cast<void*>(main_thread_function_dealloc)},
		{Py_tp_getattro, reinterpret_cast<void*>(main_thread_function_getattro)},
		{Py_tp_repr, reinterpret_cast<void*>(main_thread_function_repr)},
		{Py_tp_members, members},
		{0, nullptr},
	};
	static PyType_Spec spec = {
		"tauon_native.main_thread_function",
		sizeof(MainThreadFunction),
		0,
		Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_VECTORCALL,
		slots,
	};
	if (main_thread_function_type == nullptr) {
		main_thread_function_type = reinterpret_cast<PyTypeObject*>(PyType_FromSpec(&spec));
	}
	return main_thread_function_type != nullptr;
}

// The loading machinery itself is thread safe and must not wait on the main thread
bool runs_on_any_thread(std::string_view name) {
	return name == "loading_progress" || name == "loading_step_done" || name == "run_loading" ||
		name == "loading_timings";
}

bool wrap_module_functions(PyObject* module) {
	PyObject* dict = PyModule_GetDict(module);
	PyObject* items = PyDict_Items(dict);
	if (items == nullptr) return false;
	bool ok = true;
	for (Py_ssize_t index = 0; ok && index < PyList_GET_SIZE(items); ++index) {
		PyObject* item = PyList_GET_ITEM(items, index);
		PyObject* name = PyTuple_GET_ITEM(item, 0);
		PyObject* value = PyTuple_GET_ITEM(item, 1);
		const char* text = PyUnicode_AsUTF8(name);
		if (text == nullptr) {
			ok = false;
			break;
		}
		if (!PyCFunction_Check(value) || runs_on_any_thread(text)) {
			continue;
		}
		auto* wrapper = PyObject_New(MainThreadFunction, main_thread_function_type);
		if (wrapper == nullptr) {
			ok = false;
			break;
		}
		Py_INCREF(value);
		wrapper->function = value;
		wrapper->vectorcall = main_thread_function_call;
		ok = PyDict_SetItem(dict, name, reinterpret_cast<PyObject*>(wrapper)) == 0;
		Py_DECREF(wrapper);
	}
	Py_DECREF(items);
	return ok;
}

PyMODINIT_FUNC PyInit_tauon_native() {
	PyObject* module = PyModule_Create(&bridge_module);
	if (module == nullptr || add_native_render_methods(module) != 0 || add_native_scan_methods(module) != 0
			|| add_native_sky_methods(module) != 0
#if defined(__APPLE__)
			|| add_native_macos_drag_methods(module) != 0
#endif
#if defined(_WIN32)
			|| add_native_windows_drag_methods(module) != 0
#endif
			|| !ready_main_thread_function_type() || !wrap_module_functions(module)
			) {
		Py_XDECREF(module);
		return nullptr;
	}
	return module;
}

std::filesystem::path source_directory() {
	if (const char* override_path = std::getenv("TAUON_PYTHONPATH")) {
		return std::filesystem::path(override_path);
	}
	return {};
}

std::filesystem::path python_site_packages_directory() {
	if (const char* override_path = std::getenv("TAUON_PYTHON_SITE_PACKAGES")) {
		return std::filesystem::path(override_path);
	}
	return {};
}

bool prepend_python_path(const std::filesystem::path& directory) {
	if (directory.empty()) {
		return true;
	}
	PyObject* sys_path = PySys_GetObject("path");
	PyObject* path = python_path(directory);
	if (sys_path == nullptr || path == nullptr) {
		Py_XDECREF(path);
		return false;
	}
	const int result = PyList_Insert(sys_path, 0, path);
	Py_DECREF(path);
	return result == 0;
}

PyStatus set_config_path(PyConfig& config, wchar_t** target, const std::filesystem::path& path) {
#if defined(_WIN32)
	return PyConfig_SetString(&config, target, path.c_str());
#else
	wchar_t* decoded = Py_DecodeLocale(path.string().c_str(), nullptr);
	if (decoded == nullptr) {
		return PyStatus_Error("unable to decode a bundled Python path");
	}
	const PyStatus status = PyConfig_SetString(&config, target, decoded);
	PyMem_RawFree(decoded);
	return status;
#endif
}

PyStatus append_config_path(PyConfig& config, const std::filesystem::path& path) {
#if defined(_WIN32)
	return PyWideStringList_Append(&config.module_search_paths, path.c_str());
#else
	wchar_t* decoded = Py_DecodeLocale(path.string().c_str(), nullptr);
	if (decoded == nullptr) {
		return PyStatus_Error("unable to decode a bundled Python search path");
	}
	const PyStatus status = PyWideStringList_Append(&config.module_search_paths, decoded);
	PyMem_RawFree(decoded);
	return status;
#endif
}

int run_python(NativeState& state, int argc, char** argv) {
	if (PyImport_AppendInittab("tauon_native", &PyInit_tauon_native) == -1) {
		std::cerr << "Tauon: failed to register the native Python bridge\n";
		return 1;
	}

	const bool bundled = is_bundled_install(state.executable_path);
	const std::filesystem::path python_directory = bundled_python_directory(state.executable_path);
	PyConfig config;
	if (bundled) {
		PyConfig_InitIsolatedConfig(&config);
		config.module_search_paths_set = 1;
		config.site_import = 0;
		config.user_site_directory = 0;
		config.write_bytecode = 0;
	} else {
		// CPython derives the environment from config.executable: a launcher
		// installed in a virtual environment's scripts directory finds its
		// pyvenv.cfg, and one installed in a system prefix finds that prefix
		PyConfig_InitPythonConfig(&config);
	}
	config.parse_argv = 0;
	PyStatus status = set_config_path(config, &config.program_name, state.executable_path);
	if (!PyStatus_Exception(status)) {
		status = set_config_path(config, &config.executable, state.executable_path);
	}
	if (bundled && !PyStatus_Exception(status)) {
		status = set_config_path(config, &config.home, python_directory);
	}
	if (bundled && !PyStatus_Exception(status)) {
		status = append_config_path(config, python_directory / "stdlib");
	}
	if (bundled && !PyStatus_Exception(status)) {
		status = append_config_path(config, python_directory / "stdlib" / "lib-dynload");
	}
	if (bundled && !PyStatus_Exception(status)) {
		status = append_config_path(config, python_directory / "site-packages");
	}
	if (!PyStatus_Exception(status)) {
		status = PyConfig_SetBytesArgv(&config, argc, argv);
	}
#if !defined(_WIN32)
	// The isolated config skips Python's signal setup, so SIGPIPE would kill
	// the process silently, e.g. when a firewall drops a socket (#2472)
	signal(SIGPIPE, SIG_IGN);
#endif
	if (!PyStatus_Exception(status)) {
		status = Py_InitializeFromConfig(&config);
	}
	PyConfig_Clear(&config);
	if (PyStatus_Exception(status)) {
		std::cerr << "Tauon: Python initialisation failed: "
			<< (status.err_msg != nullptr ? status.err_msg : "unknown error") << '\n';
		return 1;
	}

	// A bundle runs only its own runtime, so the path overrides apply to
	// development launchers alone
	int exit_code = 0;
	if (!bundled
		&& (!prepend_python_path(python_site_packages_directory()) || !prepend_python_path(source_directory()))) {
		PyErr_Print();
		exit_code = 1;
	} else if (has_argument(argc, argv, "--native-smoke-test")) {
		const char* smoke_test =
			"import faulthandler\n"
			"faulthandler.enable()\n"
			"print('Tauon smoke: started', flush=True)\n"
			"import json\n"
			"import os\n"
			"from pathlib import Path\n"
			"import cairo\n"
			"import gi\n"
			"gi.require_version('Pango', '1.0')\n"
			"gi.require_version('PangoCairo', '1.0')\n"
			"gi.require_version('Rsvg', '2.0')\n"
			"from gi.repository import GLib, PangoCairo, Rsvg\n"
			"from PIL import Image\n"
			"import tauon\n"
			"import tauon_native\n"
			"from tauon.t_modules import t_native\n"
			"print('Tauon smoke: imports passed', flush=True)\n"
			"surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 16, 16)\n"
			"context = cairo.Context(surface)\n"
			"layout = PangoCairo.create_layout(context)\n"
			"layout.set_text('Tauon smoke test', -1)\n"
			"PangoCairo.show_layout(context, layout)\n"
			"surface.flush()\n"
			"surface.finish()\n"
			"print('Tauon smoke: Cairo and Pango passed', flush=True)\n"
			"assert tauon_native.owns_instance_lock()\n"
			"window = tauon_native.window_address()\n"
			"renderer = tauon_native.renderer_address()\n"
			"assert type(window).__name__ == 'PyCapsule'\n"
			"assert type(renderer).__name__ == 'PyCapsule'\n"
			"try:\n"
			"    tauon_native.render_clear(window)\n"
			"except ValueError:\n"
			"    pass\n"
			"else:\n"
			"    raise AssertionError('native handles are not type checked')\n"
			"assert tauon_native.renderer_name()\n"
			"t_native.render_fill_rect(renderer, t_native.FRect(0, 0, 1, 1))\n"
			"assert t_native.get_render_clip_rect(renderer) is None\n"
			"t_native.set_render_clip_rect(renderer, t_native.Rect(0, 0, 4, 4))\n"
			"assert t_native.get_render_clip_rect(renderer) == t_native.Rect(0, 0, 4, 4)\n"
			"t_native.set_render_clip_rect(renderer, None)\n"
			"assert t_native.get_display_usable_bounds(window) is not None\n"
			"event = t_native.Event({'type': 768, 'key': 97, 'window_id': 3})\n"
			"assert event.key.key == 97 and event.window.windowID == 3\n"
			"texture = tauon_native.create_texture(renderer, 372645892, 1, 2, 2)\n"
			"tauon_native.update_texture(texture, None, bytes(16), 8)\n"
			"tauon_native.destroy_texture(texture)\n"
			"try:\n"
			"    tauon_native.destroy_texture(texture)\n"
			"except ValueError:\n"
			"    pass\n"
			"else:\n"
			"    raise AssertionError('destroyed handles remain usable')\n"
			"print('Tauon smoke: primary renderer passed', flush=True)\n"
			"test_window = tauon_native.create_window('Tauon native smoke test', 8, 8, 0x8)\n"
			"test_renderer = tauon_native.create_renderer(test_window, None)\n"
			"tauon_native.set_render_draw_color(test_renderer, 1, 2, 3, 255)\n"
			"tauon_native.render_clear(test_renderer)\n"
			"tauon_native.render_present(test_renderer)\n"
			"tauon_native.destroy_renderer(test_renderer)\n"
			"tauon_native.destroy_window(test_window)\n"
			"print('Tauon smoke: secondary renderer passed', flush=True)\n"
			"assert isinstance(tauon_native.poll_events(), list)\n"
			"print('Tauon smoke: event polling passed', flush=True)\n"
			"state_path = Path(tauon_native.state_directory()) / 'window-state.json'\n"
			"if state_path.is_file():\n"
			"    state = json.loads(state_path.read_text(encoding='utf-8'))\n"
			"    if not state.get('maximized', False):\n"
			"        assert tauon_native.window_size() == (state['width'], state['height'])\n"
			"    borderless = bool(tauon_native.get_window_flags(window) & 0x10)\n"
			"    assert borderless == state.get('borderless', True)\n";
		if (PyRun_SimpleString(smoke_test) != 0) {
			PyErr_Print();
			exit_code = 1;
		}
	} else {
		const char* launch_tauon =
			"import runpy\n"
			"runpy.run_module('tauon.__main__', run_name='__main__')\n";
		if (PyRun_SimpleString(launch_tauon) != 0) {
			PyErr_Print();
			exit_code = 1;
		}
	}
	ipc_stop_server();
	// Destroy SDL resources while Python callbacks are still valid.
	shutdown_native_sdl(state);
	g_state = nullptr;
#if defined(_WIN32)
	// PyGObject and GTK can crash while their DLL state is torn down by
	// Py_FinalizeEx(). The process exits immediately after this function, so
	// let Windows reclaim the embedded interpreter instead.
#else
	if (Py_FinalizeEx() < 0 && exit_code == 0) {
		exit_code = 120;
	}
#endif
	return exit_code;
}

}  // namespace

int tauon_main(int argc, char** argv) {
	if (has_argument(argc, argv, "-h") || has_argument(argc, argv, "--help")) {
		print_usage(argc > 0 ? argv[0] : "tauon-native");
		return 0;
	}
	// Controller commands never start a new player
	if (has_controller_argument(argc, argv)) {
		return forward_arguments(user_data_directory(argc > 0 ? argv[0] : nullptr), arguments_after_program(argc, argv));
	}

	NativeState state;
	state.executable_path = current_executable_path(argc > 0 ? argv[0] : "tauon-native");
	state.portable = has_portable_marker(state.executable_path);
	// Before the instance lock, which lives in the user data directory
	if (state.portable
		&& user_data_directory(argv[0]) == portable_user_data_directory(state.executable_path)) {
		migrate_legacy_portable_user_data(state.executable_path);
	}
	configure_bundled_environment(state.executable_path);
	g_state = &state;
	const InstanceLockResult instance_lock = acquire_instance_lock(state, argv[0]);
	const char* forward_only = std::getenv("TAUON_FORWARD_ARGS_ONLY");
	if (instance_lock == InstanceLockResult::AlreadyRunning || has_argument(argc, argv, "--no-start")
		|| (forward_only != nullptr && std::string_view(forward_only) == "1")) {
		const int exit_code = forward_arguments(state.user_data_directory, arguments_after_program(argc, argv));
		shutdown_native_app(state);
		g_state = nullptr;
		return exit_code;
	}
	if (!initialise_native_app(state, argc, argv)) {
		shutdown_native_app(state);
		g_state = nullptr;
		return 1;
	}

	const int exit_code = run_python(state, argc, argv);
	shutdown_native_app(state);
	g_state = nullptr;
	return exit_code;
}

#if defined(_WIN32)
std::string utf8_from_wide(const wchar_t* value) {
	if (value == nullptr) {
		return {};
	}
	const int size = WideCharToMultiByte(CP_UTF8, 0, value, -1, nullptr, 0, nullptr, nullptr);
	if (size <= 1) {
		return {};
	}
	std::string result(static_cast<std::size_t>(size), '\0');
	WideCharToMultiByte(CP_UTF8, 0, value, -1, result.data(), size, nullptr, nullptr);
	result.resize(static_cast<std::size_t>(size - 1));
	return result;
}

int WINAPI WinMain(HINSTANCE, HINSTANCE, LPSTR, int) {
	// Drop the working directory from the DLL search order. Opening a file
	// from Explorer starts us in its folder, which may hold planted DLLs.
	SetDllDirectoryW(L"");
	int argc = 0;
	LPWSTR* wide_argv = CommandLineToArgvW(GetCommandLineW(), &argc);
	if (wide_argv == nullptr) {
		return 1;
	}
	std::vector<std::string> arguments;
	arguments.reserve(static_cast<std::size_t>(argc));
	for (int index = 0; index < argc; ++index) {
		arguments.push_back(utf8_from_wide(wide_argv[index]));
	}
	LocalFree(wide_argv);
	std::vector<char*> argv;
	argv.reserve(arguments.size());
	for (std::string& argument : arguments) {
		argv.push_back(argument.data());
	}
	const int exit_code = tauon_main(argc, argv.data());
	std::cout.flush();
	std::cerr.flush();
	// Returning from WinMain invokes ExitProcess, which runs DLL detach handlers.
	// GTK/PyGObject's MinGW DLL graph can still have background callbacks active
	// at this point and intermittently crashes during that teardown. Tauon has
	// already performed its application cleanup, so terminate the current
	// process without running third-party DLL detach code.
	TerminateProcess(GetCurrentProcess(), static_cast<UINT>(exit_code));
	return exit_code;
}
#else
int main(int argc, char** argv) {
	return tauon_main(argc, argv);
}
#endif
