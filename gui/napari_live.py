"""
napari live view for any Trappy-Scopes camera.

Uses only the cameras' frame-level calls (snap, frames, stop) and read(), so
it works for every driver that implements _grab() and needs nothing
camera-specific. The camera streams in a worker thread; the screen is
refreshed at most `max_fps` times a second (frames in between are skipped,
not queued, so the view never lags behind the camera).

From the CLI or a script:

    from gui.napari_live import show
    show(scope.cam)              # maximized; blocks until the window is closed (or Ctrl-C)
    show(scope.cam, tsec=20)     # closes itself after 20 s

From a shell (test tool; the camera comes from trappyconfig.yaml's devices.cam):

    python -m gui.napari_live
    python -m gui.napari_live --tsec 20 --screenshot live.png
    python -m gui.napari_live --kind detectors.cameras.opencv_webcam.Camera --kwargs '{"source": 0}'
"""
import os
import time

## On a Pi the venv also sees apt's PyQt5 (picamera2's own preview uses it),
## and qtpy would pick it first. napari 0.10 needs Qt6.
os.environ.setdefault("QT_API", "pyqt6")
## One maths thread, for `python -m gui.napari_live`; see launcher/__init__.py.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import numpy as np

## Pi OS's screen reader (Orca) gets every key press first, and each letter then
## takes over a second in this window. An address without a server keeps Qt from
## talking to it, here only. The other line hides Qt's warnings about its queries.
os.environ.setdefault("AT_SPI_BUS_ADDRESS", "unix:path=/nonexistent")
os.environ.setdefault("QT_LOGGING_RULES", "qt.accessibility.*=false")

## Extra panels: functions called with each new LiveView. Start-up scripts add
## theirs here before the view opens (see scripts/external/cell_size_startup.py).
PANELS = []


class LiveView:
	"""A live image layer in a napari viewer, fed by cam.frames() in a worker thread."""

	def __init__(self, cam, viewer, max_fps=15, name="live"):
		self.cam, self.viewer, self.max_fps = cam, viewer, max_fps
		first = cam.snap()
		self.layer = viewer.add_image(first, name=name, rgb=first.ndim == 3,
									  contrast_limits=(0, 255) if first.dtype.name == "uint8" else None)
		viewer.reset_view()
		self.stats = {"cam_n": 0, "shown_n": 0, "t0": time.monotonic()}
		self.dock = _controls(self)
		viewer.window.add_dock_widget(self.dock, area="right", name="camera")
		self._on_close = _OnClose(self.close)    ## napari has no close signal: catch Qt's Close event
		viewer.window._qt_window.installEventFilter(self._on_close)
		self.worker = None
		self.closed = False
		self.start()

	def start(self):
		from napari.qt.threading import thread_worker

		## Kept so it can be closed: napari abandons a stopped worker's generator,
		## and closing it is what runs frames()' cleanup (the camera stops).
		self._frames = self.cam.frames()

		@thread_worker
		def stream():
			sent, due = self.stats["shown_n"], 0.0
			for frame, meta in self._frames:
				self.stats["cam_n"] += 1
				now = time.monotonic()
				## Skip frames above max_fps. And never let more than one wait to be drawn:
				## on a slow screen they would pile up and freeze the window.
				if now >= due and sent - self.stats["shown_n"] <= 1:
					due = max(due + 1.0 / self.max_fps, now)
					sent += 1
					yield frame

		self.worker = stream()
		self.worker.yielded.connect(self.show_frame)
		self.worker.start()

	def show_frame(self, frame):
		self.layer.data = frame
		self.stats["shown_n"] += 1

	def pause_for(self, fn):
		"""Stop the stream, run fn() once the camera is free, then resume.
		Needed because a driver's read() actions start and stop the camera."""
		def run_then_resume():
			self._frames.close()
			try:
				fn()
			finally:
				self.start()
		self.worker.finished.connect(run_then_resume)
		self.cam.stop()
		self.worker.quit()

	def capture(self, action, name, label, **settings):
		"""A camera action such as "img", with the live view off, into the open experiment.
		Without one nothing is recorded. The window stands still meanwhile."""
		from expframework.experiment import Experiment
		if Experiment.current is None:
			label.value = "NOT RECORDED: open an experiment first."
			warn_no_experiment()
			return

		def run():
			ok = self.cam.read(action, name, **settings)
			label.value = f"{name} ({'ok' if ok else 'failed'}, logged)"
			if ok and name.endswith(".mjpeg"):
				label.value = f"{name}\n{frame_rate(name)}"
		label.value = f"capturing {name} ..."
		self.pause_for(run)

	def fps(self):
		dt = time.monotonic() - self.stats["t0"]
		return self.stats["cam_n"] / dt, self.stats["shown_n"] / dt

	def close(self, *_):
		"""Stop the stream and wait for it to end, so the camera is free afterwards."""
		self.closed = True
		self.dock._timer.stop()
		self.cam.stop()
		if self.worker is not None:
			self.worker.quit()
			self.worker.await_workers(msecs=5000)
			self._frames.close()


def warn_no_experiment():
	from napari.utils.notifications import show_warning
	show_warning("No experiment is open, so nothing was saved. Open one first (New experiment).")


def frame_rate(video):
	"""Frames, real frame rate and dropped frames of a .mjpeg, from its .tpts file."""
	t = np.loadtxt(video.replace(".mjpeg", ".tpts"), comments="#")      # ms
	step = np.diff(t)
	dropped = int(np.sum(np.round(step / np.median(step)) - 1))
	return f"{len(t)} frames, {1000 / step.mean():.0f} fps, {dropped} dropped"


def _OnClose(fn):
	"""
	A Qt event filter that calls fn() when its window is closed.

	Clicking the window's X closes it at once. napari would first ask twice, once
	because of the live view's own thread, and Cancel would leave a stopped view.
	"""
	from qtpy.QtCore import QEvent, QObject, QTimer

	class OnClose(QObject):
		def eventFilter(self, window, event):
			if event.type() != QEvent.Type.Close:
				return False
			if event.spontaneous():                 # from the X: close from here instead
				event.ignore()
				QTimer.singleShot(0, window.close)
				return True
			fn()
			return False
	return OnClose()


def _controls(live):
	"""Frame-rate readout, Snap, and Record for cameras that can do a fast video."""
	from magicgui.widgets import ComboBox, Container, Label, PushButton, SpinBox
	from qtpy.QtCore import QTimer

	rate = Label(value="camera – fps | screen – fps")
	snapped = Label(value="")
	snap = PushButton(text="Snap")
	snap.changed.connect(lambda: live.capture("img", time.strftime("snap_%Y%m%d_%H%M%S.png"), snapped))
	video = []
	if hasattr(live.cam, "video_modes"):
		seconds = SpinBox(label="video (s)", value=3, min=1, max=60)
		mode = ComboBox(label="video size", choices=list(live.cam.video_modes))
		record = PushButton(text="Record video")
		record.changed.connect(lambda: live.capture("vid_fast", time.strftime("video_%Y%m%d_%H%M%S.mjpeg"), snapped,
													tsec=seconds.value, mode=mode.value))
		video = [seconds, mode, record]

	last = {"t": time.monotonic(), "cam": 0, "shown": 0}
	def tick():
		now, st = time.monotonic(), live.stats
		dt = now - last["t"]
		rate.value = (f"camera {(st['cam_n'] - last['cam']) / dt:4.1f} fps | "
					  f"screen {(st['shown_n'] - last['shown']) / dt:4.1f} fps")
		last.update(t=now, cam=st["cam_n"], shown=st["shown_n"])
	timer = QTimer()
	timer.timeout.connect(tick)
	timer.start(1000)

	box = Container(widgets=[rate, snap, *video, snapped])
	box._timer = timer   # keep it alive with the widget
	return box


def live(cam, viewer=None, max_fps=15):
	"""Non-blocking: add a live view to `viewer` (a new one if None). Needs a running Qt loop."""
	import napari
	## picamera2 switches Qt to X when imported; napari's OpenGL crashes with
	## that on a Wayland desktop (Pi OS), so switch back before opening a window.
	if os.environ.get("WAYLAND_DISPLAY"):
		os.environ["QT_QPA_PLATFORM"] = "wayland"
	viewer = viewer or napari.Viewer(title=f"Trappy-Scopes live: {cam!r}")
	view = LiveView(cam, viewer, max_fps=max_fps)
	view.panels = [add(view) for add in PANELS]    # kept, so they live as long as the view
	return viewer, view


def show(cam, tsec=0, max_fps=15, screenshot=None, maximized=True):
	"""Blocking live window. Closes after tsec seconds (0 = when closed by hand, or
	with Ctrl-C in the terminal), saving a screenshot first if `screenshot` is a
	filename. Returns (camera fps, screen fps)."""
	import napari
	from qtpy.QtCore import QTimer

	viewer, view = live(cam, max_fps=max_fps)
	result = {}
	if maximized:
		viewer.window._qt_window.showMaximized()
		QTimer.singleShot(1000, viewer.reset_view)   # fit the image once the window has grown

	def finish():
		result["fps"] = view.fps()
		if screenshot:
			viewer.screenshot(screenshot, canvas_only=False)
		viewer.close()
	if tsec:
		QTimer.singleShot(int(tsec * 1000), finish)
	try:
		napari.run()
	except KeyboardInterrupt:   # Ctrl-C only stops Qt's loop; the window must be closed too
		viewer.close()
		napari.qt.get_qapp().processEvents()
		print("Live view closed.")
	finally:
		view.close()
	return result.get("fps", view.fps())


def camera_from(kind=None, kwargs=None):
	"""Build a camera from a class path, or from devices.cam in trappyconfig.yaml."""
	from importlib import import_module
	args = []
	if kind is None:
		from core.permaconfig.config import TrappyConfig
		cam_cfg = TrappyConfig()["devices"]["cam"].get()
		kind, args, kwargs = cam_cfg["kind"], cam_cfg.get("args", []), {**cam_cfg.get("kwargs", {}), **(kwargs or {})}
	module, cls = kind.rsplit(".", 1)
	return getattr(import_module(module), cls)(*args, **(kwargs or {}))


if __name__ == "__main__":
	import argparse
	import json

	p = argparse.ArgumentParser(description="napari live view of a Trappy-Scopes camera")
	p.add_argument("--kind", help="camera class (default: devices.cam in trappyconfig.yaml)")
	p.add_argument("--kwargs", type=json.loads, help='camera kwargs as JSON, e.g. \'{"source": 0}\'')
	p.add_argument("--tsec", type=float, default=0, help="close after this many seconds (0: stay open)")
	p.add_argument("--screenshot", help="save a screenshot of the window here before closing (needs --tsec)")
	p.add_argument("--max-fps", type=float, default=15, help="screen refresh cap")
	a = p.parse_args()

	## Only here: in the CLI, scripts save libcamera's full log for crash analysis.
	os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "*:WARN")
	cam = camera_from(a.kind, a.kwargs)
	print(f"camera: {cam!r}")
	try:
		cam_fps, screen_fps = show(cam, tsec=a.tsec, max_fps=a.max_fps, screenshot=a.screenshot)
		print(f"RESULT camera {cam_fps:.1f} fps, screen {screen_fps:.1f} fps"
			  + (f", screenshot {os.path.abspath(a.screenshot)}" if a.screenshot else ""))
	finally:
		cam.close()
