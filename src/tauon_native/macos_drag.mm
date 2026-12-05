// Drag tracks out of Tauon into other apps on macOS (#562).
//
// SDL can take drops but can't start a drag. AppKit needs the real
// mouse-dragged event to start one, and SDL has consumed it by the time
// Python runs, so macos_drag_arm only marks a drag as pending. A local event
// monitor then starts it on the next drag event, inside AppKit's own dispatch.
//
// This is native rather than PyObjC because AppKit calls the drag source
// while the drag is running. With the source in Python each call waited on
// the GIL. Even native, the drag started seconds late until the run loop
// was kept turning for it (run_until_drag_ends).
// Nothing here touches Python outside the bridge functions.

#import <AppKit/AppKit.h>

#include "macos_drag.h"

#include <algorithm>
#include <atomic>

@interface TauonDragSource : NSObject <NSDraggingSource>
@end

namespace {

constexpr CGFloat icon_size = 48;
constexpr CGFloat icon_step = 6;
// AppKit shows the items as a stack; past this the offsets are just noise
constexpr NSUInteger max_fanned_icons = 8;

NSWindow* armed_window = nil;
NSArray<NSString*>* armed_paths = nil;
id event_monitor = nil;
TauonDragSource* drag_source = nil;

// The source callbacks may come from AppKit's drag machinery, so these are atomic
std::atomic<bool> dragging{false};
std::atomic<long> ended_count{0};
std::atomic<unsigned long> last_operation{0};
// When the last drag was handed to AppKit, and how long AppKit took to start it
std::atomic<double> begun_at{0};
std::atomic<double> start_delay{-1};

// Give up on a drag AppKit hasn't ended this long after the button came up,
// so Tauon can't hang in the loop below
constexpr CFTimeInterval release_grace = 3.0;

// AppKit starts and runs the drag from the main run loop, over several round
// trips with the window server. SDL only turns the run loop once per frame,
// so the drag showed up seconds late. Like Qt, keep the run loop turning
// until the drag ends; Tauon doesn't draw meanwhile, but the pointer is
// outside its window anyway.
void run_until_drag_ends() {
	CFTimeInterval released_at = 0;
	while (dragging) {
		@autoreleasepool {
			NSEvent* event = [NSApp nextEventMatchingMask:NSEventMaskAny
				untilDate:[NSDate dateWithTimeIntervalSinceNow:0.05]
				inMode:NSDefaultRunLoopMode
				dequeue:YES];
			if (event != nil) [NSApp sendEvent:event];
		}
		const CFTimeInterval now = CFAbsoluteTimeGetCurrent();
		if (NSEvent.pressedMouseButtons & 1) {
			released_at = 0;
		} else if (released_at == 0) {
			released_at = now;
		} else if (now - released_at > release_grace) {
			NSLog(@"Tauon: drag out never ended, no longer waiting for it");
			dragging = false;
		}
	}
}

void begin_drag(NSWindow* window, NSEvent* event, NSArray<NSString*>* paths) {
	NSView* view = window.contentView;
	if (view == nil) return;
	const NSPoint location = [view convertPoint:event.locationInWindow fromView:nil];
	NSWorkspace* workspace = NSWorkspace.sharedWorkspace;

	NSMutableArray<NSDraggingItem*>* items = [NSMutableArray arrayWithCapacity:paths.count];
	NSUInteger index = 0;
	for (NSString* path in paths) {
		NSURL* url = [NSURL fileURLWithPath:path];
		NSDraggingItem* item = [[NSDraggingItem alloc] initWithPasteboardWriter:url];
		const CGFloat shown = static_cast<CGFloat>(std::min(index, max_fanned_icons));
		const NSRect frame = NSMakeRect(
			location.x - icon_size / 2 + shown * icon_step,
			location.y - icon_size / 2 - shown * icon_step,
			icon_size, icon_size);
		[item setDraggingFrame:frame contents:index < max_fanned_icons ? [workspace iconForFile:path] : nil];
		[items addObject:item];
		++index;
	}

	NSDraggingSession* session = [view beginDraggingSessionWithItems:items event:event source:drag_source];
	if (session == nil) return;
	session.animatesToStartingPositionsOnCancelOrFail = YES;
	begun_at = CFAbsoluteTimeGetCurrent();
	start_delay = -1;
	dragging = true;
	run_until_drag_ends();
}

void install_monitor() {
	if (event_monitor != nil) return;
	drag_source = [[TauonDragSource alloc] init];
	event_monitor = [NSEvent
		addLocalMonitorForEventsMatchingMask:(NSEventMaskLeftMouseDragged | NSEventMaskLeftMouseUp)
		handler:^NSEvent*(NSEvent* event) {
			if (armed_paths == nil) return event;
			NSArray<NSString*>* paths = armed_paths;
			NSWindow* window = armed_window;
			armed_paths = nil;
			armed_window = nil;
			// A release, or a drag in another window, drops the pending drag
			if (event.type == NSEventTypeLeftMouseDragged && window != nil
					&& event.windowNumber == window.windowNumber) {
				begin_drag(window, event, paths);
			}
			return event;
		}];
}

PyObject* native_macos_drag_arm(PyObject*, PyObject* args) {
	unsigned long long window_pointer = 0;
	PyObject* path_list = nullptr;
	if (!PyArg_ParseTuple(args, "KO!", &window_pointer, &PyList_Type, &path_list)) return nullptr;
	if (window_pointer == 0) {
		PyErr_SetString(PyExc_ValueError, "window pointer is null");
		return nullptr;
	}
	if (dragging) Py_RETURN_FALSE;

	@autoreleasepool {
		const Py_ssize_t count = PyList_GET_SIZE(path_list);
		NSMutableArray<NSString*>* paths = [NSMutableArray arrayWithCapacity:static_cast<NSUInteger>(count)];
		for (Py_ssize_t i = 0; i < count; ++i) {
			const char* path = PyUnicode_AsUTF8(PyList_GET_ITEM(path_list, i));
			if (path == nullptr) return nullptr;
			NSString* text = [NSString stringWithUTF8String:path];
			if (text != nil) [paths addObject:text];
		}
		if (paths.count == 0) Py_RETURN_FALSE;

		install_monitor();
		armed_window = (__bridge NSWindow*)reinterpret_cast<void*>(window_pointer);
		armed_paths = [paths copy];
	}
	Py_RETURN_TRUE;
}

PyObject* native_macos_drag_cancel(PyObject*, PyObject*) {
	armed_paths = nil;
	armed_window = nil;
	Py_RETURN_NONE;
}

// (armed, dragging, ended_count, last_operation, start_delay seconds or -1)
PyObject* native_macos_drag_state(PyObject*, PyObject*) {
	return Py_BuildValue(
		"(OOlkd)",
		armed_paths != nil ? Py_True : Py_False,
		dragging.load() ? Py_True : Py_False,
		ended_count.load(),
		last_operation.load(),
		start_delay.load());
}

PyMethodDef native_macos_drag_methods[] = {
	{"macos_drag_arm", native_macos_drag_arm, METH_VARARGS, nullptr},
	{"macos_drag_cancel", native_macos_drag_cancel, METH_NOARGS, nullptr},
	{"macos_drag_state", native_macos_drag_state, METH_NOARGS, nullptr},
	{nullptr, nullptr, 0, nullptr},
};

}  // namespace

@implementation TauonDragSource

- (void)draggingSession:(NSDraggingSession*)session willBeginAtPoint:(NSPoint)screenPoint {
	(void)session;
	(void)screenPoint;
	start_delay = CFAbsoluteTimeGetCurrent() - begun_at;
}

- (NSDragOperation)draggingSession:(NSDraggingSession*)session
		sourceOperationMaskForDraggingContext:(NSDraggingContext)context {
	(void)session;
	// Refuse drops back on Tauon: SDL would import the files again
	return context == NSDraggingContextWithinApplication ? NSDragOperationNone : NSDragOperationCopy;
}

- (void)draggingSession:(NSDraggingSession*)session
		endedAtPoint:(NSPoint)screenPoint
		operation:(NSDragOperation)operation {
	(void)session;
	(void)screenPoint;
	last_operation = operation;
	dragging = false;
	++ended_count;
}

@end

int add_native_macos_drag_methods(PyObject* module) {
	return PyModule_AddFunctions(module, native_macos_drag_methods);
}
