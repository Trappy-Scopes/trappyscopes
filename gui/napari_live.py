"""
napari live view for any Trappy-Scopes camera.

Uses only the cameras' frame-level calls (snap, frames, stop), so it works
for every driver that implements them and needs nothing camera-specific.
The camera streams in a worker thread; the screen is refreshed at most
`max_fps` times a second (frames in between are skipped, not queued, so the
view never lags behind the camera).

    from gui.napari_live import show
    show(scope.cam)              # blocks until the window is closed
    show(scope.cam, tsec=20)     # closes itself after 20 s

    viewer, worker = live(scope.cam)   # non-blocking, inside a running Qt loop
"""
import os
import time


def live(cam, viewer=None, max_fps=15, name="live"):
	"""Add a live layer fed by cam.frames() to `viewer` (new one if None)."""
	import napari
	from napari.qt.threading import thread_worker

	if viewer is None:
		viewer = napari.Viewer(title=f"Trappy-Scopes live: {cam!r}")
	first = cam.snap()
	rgb = first.ndim == 3
	layer = viewer.add_image(first, name=name, rgb=rgb,
							 contrast_limits=(0, 255) if first.dtype.name == "uint8" else None)
	viewer.reset_view()
	stats = {"cam_n": 0, "shown_n": 0, "t0": time.monotonic()}

	@thread_worker
	def stream():
		gap = 1.0 / max_fps
		last = 0.0
		for frame, meta in cam.frames():
			stats["cam_n"] += 1
			now = time.monotonic()
			if now - last >= gap:
				last = now
				yield frame

	def show_frame(frame):
		layer.data = frame
		stats["shown_n"] += 1

	worker = stream()
	worker.yielded.connect(show_frame)
	worker.start()

	dock = _controls(cam, viewer, stats)
	viewer.window.add_dock_widget(dock, area="right", name="camera")

	def _stop(*_):
		dock._timer.stop()
		cam.stop()
		worker.quit()
	viewer.window._qt_window.destroyed.connect(_stop)
	viewer._trappy_stop = _stop
	viewer._trappy_stats = stats
	return viewer, worker


def _controls(cam, viewer, stats):
	"""Snap button and frame-rate readout. Snap goes through cam.read() when an
	experiment is open, so it is logged like a scripted capture."""
	from magicgui.widgets import Container, Label, PushButton
	from qtpy.QtCore import QTimer

	rate = Label(value="camera – fps | screen – fps")
	snapped = Label(value="")
	snap = PushButton(text="Snap")

	def on_snap():
		name = time.strftime("snap_%Y%m%d_%H%M%S.png")
		try:
			from expframework.experiment import Experiment
			exp = Experiment.current
		except Exception:
			exp = None
		if exp is not None:
			ok = cam.read("img", name)
			snapped.value = f"{name} ({'ok' if ok else 'failed'}, logged)"
		else:
			cam.actions["img"](name)
			snapped.value = f"{os.path.abspath(name)}"
	snap.changed.connect(on_snap)

	last = {"t": time.monotonic(), "cam": 0, "shown": 0}
	def tick():
		now = time.monotonic()
		dt = now - last["t"]
		rate.value = (f"camera {(stats['cam_n'] - last['cam']) / dt:4.1f} fps | "
					  f"screen {(stats['shown_n'] - last['shown']) / dt:4.1f} fps")
		last.update(t=now, cam=stats["cam_n"], shown=stats["shown_n"])
	timer = QTimer()
	timer.timeout.connect(tick)
	timer.start(1000)

	box = Container(widgets=[rate, snap, snapped])
	box._timer = timer   # keep it alive with the widget
	return box


def show(cam, tsec=0, max_fps=15):
	"""Blocking live window; closes after tsec seconds (0 = when closed by hand)."""
	import napari
	from qtpy.QtCore import QTimer

	viewer, worker = live(cam, max_fps=max_fps)
	if tsec:
		QTimer.singleShot(int(tsec * 1000), viewer.close)
	try:
		napari.run()
	finally:
		viewer._trappy_stop()
	return viewer
