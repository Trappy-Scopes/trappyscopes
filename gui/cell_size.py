"""
Cell size distribution from microscope images, as a napari panel.

After the protocol "Determine the size distribution of cells in a suspension"
(Nature Protocols; steps 28-35): image the cells, outline them, and look at the
distribution of their sizes. One narrow peak suggests a synchronised culture.

1. scale_from_grid(img)      um per pixel, from the lines of a Neubauer improved
                             hemocytometer (50 um and 250 um squares)
2. find_cells(img, um_px)    outlines the cells with Cellpose: a label image and areas
3. summary(areas)            mean radius, polydispersity, number of peaks

add_panel(live_view) puts all of it in a live view window; the start-up script
scripts/external/cell_size_startup.py switches it on.

The scale is kept as the width of the field of view of the live view. Recordings
of the Pi HQ camera are the middle square of it: their width is the live view's height.

AI Generated (Claude, Anthropic), 2026-12-27.
"""
import os
import subprocess
import sys
import tempfile
import threading

import numpy as np

FINE_UM, COARSE_UM = 50, 250                       # Neubauer improved line spacings
OBJECTIVES = (4, 5, 10, 20, 32, 40, 60, 63, 100)   # what the measured magnification is matched to


## ------------------------------- 1. scale -------------------------------

def _flat(img):
	"""The image minus its smooth background: cells are negative, bright lines positive."""
	from scipy.ndimage import gaussian_filter
	img = img.astype(np.float32)
	return img - gaussian_filter(img, min(img.shape) / 30)


def _tilt(flat):
	"""Rotation of the grid in degrees (-45 to 45). Edges of a grid point in four
	directions 90 degrees apart, so four times their angle is the same for all."""
	from scipy.ndimage import gaussian_filter, rotate
	gy, gx = np.gradient(gaussian_filter(flat, 1))
	edges = gx + 1j * gy
	coarse = np.degrees(np.angle(np.sum(edges**4 / (np.abs(edges)**2 + 1e-6)))) / 4
	## Refine: lines are sharpest in the projection when they are exactly upright.
	small = flat[::2, ::2]
	def sharpness(angle):
		r = rotate(small, angle, reshape=False, order=1)
		return r.mean(axis=0).var() + r.mean(axis=1).var()
	return max(coarse + np.arange(-1, 1.01, 0.1), key=sharpness)


def _line_positions(profile):
	"""Positions of the grid lines (bright or dark) in a projection of the image."""
	from scipy.signal import find_peaks
	if -profile.min() > profile.max():
		profile = -profile
	peaks, _ = find_peaks(profile, prominence=0.3 * profile.max())
	return peaks


def scale_from_grid(img):
	"""um per pixel from the hemocytometer lines in `img`. Raises ValueError with
	advice when the grid cannot be read with certainty."""
	from scipy.ndimage import rotate
	flat = _flat(img)
	upright = rotate(flat, _tilt(flat), reshape=False, order=1)
	axes = [_line_positions(upright.mean(axis=0)), _line_positions(upright.mean(axis=1))]
	gaps = np.sort(np.concatenate([np.diff(a) for a in axes]))
	if len(gaps) < 2:
		raise ValueError("No grid found: focus on the hemocytometer lines.")

	## Sort the gaps into groups of similar size. Within a triple line they are
	## ~5 um, then 50 um and 250 um: the ratios tell which group is which.
	groups = np.split(gaps, np.where(gaps[1:] / gaps[:-1] > 2)[0] + 1)
	size = [float(np.median(g)) for g in groups]
	fine = None                                    # pixels per 50 um
	for small, large in zip(size, size[1:]):
		ratio = large / small
		if 4 < ratio < 6.5:
			fine = small                           # 50 and 250 um
		elif 8 < ratio < 16 and fine is None:
			fine = large                           # triple line and 50 um
		elif 35 < ratio < 70 and fine is None:
			fine = large / 5                       # triple line and 250 um
	if fine is None:
		raise ValueError("Only one line spacing in view: move until a triple line, "
						 "or both small and large squares, are visible.")

	## Fit all lines to multiples of 50 um: more exact than a single gap.
	fits = []
	for lines in axes:
		if len(lines) < 2:
			continue
		lines = np.array([g.mean() for g in np.split(lines, np.where(np.diff(lines) > fine / 2)[0] + 1)])
		steps = np.concatenate([[0], np.cumsum(np.round(np.diff(lines) / fine))])
		if steps[-1] == 0:
			continue
		slope, start = np.polyfit(steps, lines, 1)
		if np.abs(start + slope * steps - lines).max() > 0.1 * fine:
			raise ValueError("The lines are not evenly spaced: is this a Neubauer improved grid, in focus?")
		fits.append((steps[-1], slope))
	return FINE_UM / max(fits)[1]                  # from the axis with the longest run of lines


def nearest_objective(magnification):
	return min(OBJECTIVES, key=lambda m: abs(np.log(m / magnification)))


## ------------------------------- 2. cells -------------------------------

def find_cells(img, um_px, most=100, cell_um=7.6):
	"""
	Outline the cells with Cellpose (model cyto3). Returns (labels, areas in um2).

	Cellpose is slow without a GPU, and most of an image is empty. So a quick search
	for dark spots says where cells may be, and Cellpose gets one small piece of the
	image around each: ~1.5 s per cell on a Raspberry Pi 4, whatever the field.

	most: at most this many spots are outlined, picked at random.
	cell_um: rough cell diameter. Cellpose was trained on cells 30 pixels wide, so
	the image is enlarged (or reduced) until the cells are.
	"""
	from scipy import ndimage as ndi
	from skimage import feature

	## Even out the background and cut off the bright grid lines.
	flat = _flat(img)
	noise = 1.48 * np.median(np.abs(flat - np.median(flat)))
	flat = np.minimum(flat, 4 * noise)

	zoom = 30 * um_px / cell_um
	spots = feature.peak_local_max(ndi.gaussian_filter(-flat, 6 / zoom), min_distance=max(1, round(12 / zoom)),
								   threshold_abs=5 * noise, exclude_border=False)
	spots = np.random.default_rng(0).permutation(spots)[:most]

	## One piece per spot: steps[i] is how far its row or column i is from the spot.
	steps = (np.arange(PIECE) - PIECE // 2) / zoom
	smooth = ndi.spline_filter(ndi.gaussian_filter(flat, 0.5 / zoom) if zoom < 1 else flat)
	pieces = [ndi.map_coordinates(smooth, np.meshgrid(y + steps, x + steps, indexing="ij"), prefilter=False, mode="reflect")
			  for y, x in spots]

	## Draw the cell in the middle of each piece in the image, which gets a frame of
	## -1 so that pieces can stick out over its edge.
	reach = int(steps[-1])
	labels = np.pad(np.zeros(img.shape, int), reach, constant_values=-1)
	to_piece = (np.arange(-reach, reach + 1) * zoom + PIECE // 2).round().astype(int)
	areas = []
	centre = slice(PIECE // 2 - 6, PIECE // 2 + 7)
	for (y, x), piece, found in zip(spots, pieces, _cellpose(pieces)):
		middle = found[centre, centre]
		if not middle.any():
			continue
		cell = found == np.bincount(middle[middle > 0]).argmax()
		window = labels[y:y + 2 * reach + 1, x:x + 2 * reach + 1]
		drawn = cell[np.ix_(to_piece, to_piece)]
		cut_off = (window[drawn] < 0).any()
		drawn_before = (window[drawn] > 0).mean() > 0.3 if drawn.any() else True
		empty = piece[cell].mean() > -3 * noise     # Cellpose outlines bits of background too
		if not (cut_off or drawn_before or empty):
			areas.append(cell.sum() * (um_px / zoom)**2)
			window[drawn] = len(areas)
	return labels[reach:-reach, reach:-reach], np.array(areas)


PIECE = 128          # pixels; a cell is ~30 wide in it
_running = []        # the Cellpose programs at work
_stop = threading.Event()      # set when the window closes


def _cellpose(pieces, workers=2):
	"""
	Labels for each piece. Cellpose runs as separate programs at low priority, which
	share the pieces: faster than one with more threads, and the live view stays smooth.
	"""
	with tempfile.TemporaryDirectory() as folder:
		shares = [pieces[i::workers] for i in range(workers)]
		for i, share in enumerate(shares):
			np.save(f"{folder}/{i}.npy", np.array(share, np.float32))
		_running[:] = [subprocess.Popen(["nice", "-n", "10", sys.executable, "-W", "ignore", __file__, f"{folder}/{i}.npy"],
										stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
					   for i, share in enumerate(shares) if share]
		if _stop.is_set():
			_stop_cellpose()
		errors = [p.communicate()[1] for p in _running]
		for program, error in zip(_running, errors):
			if _stop.is_set():
				return [np.zeros((PIECE, PIECE), int)] * len(pieces)
			if program.returncode:
				raise RuntimeError("Cellpose failed: " + error.strip().splitlines()[-1])
		labels = [None] * len(pieces)
		for i, share in enumerate(shares):
			if share:
				labels[i::workers] = np.load(f"{folder}/{i}.npy")
		return labels


def _stop_cellpose():
	_stop.set()
	for program in _running:
		if program.poll() is None:
			program.terminate()


def _outline_file(path):
	"""What each of those programs does: replace the pieces in the file by their labels."""
	import torch
	from cellpose import core, models
	torch.set_num_threads(1)
	pieces = np.load(path)
	low, high = np.percentile(pieces, [1, 99], axis=(1, 2), keepdims=True)
	model = models.CellposeModel(gpu=core.use_gpu(), model_type="cyto3")
	labels = model.eval(list((pieces - low) / (high - low)), diameter=30, channels=[0, 0], normalize=False)[0]
	np.save(path, np.array(labels, int))


## ------------------------------- 3. distribution -------------------------------

def radii(areas):
	"""Radius in um of a circle (the outline of a sphere) with each area."""
	return np.sqrt(np.asarray(areas) / np.pi)


def summary(areas):
	"""{n, mean_radius, sem, polydispersity, peaks} of the cell radii.

	polydispersity: sd / mean; the protocol calls < 15 % small.
	peaks: number of clear maxima of the smoothed distribution of log(area), those
	rising above 15 % of the highest; None below 50 cells, where it means nothing.
	"""
	from scipy.signal import find_peaks
	from scipy.stats import gaussian_kde
	r = radii(areas)
	out = {"n": len(r), "mean_radius": r.mean(), "sem": r.std(ddof=1) / np.sqrt(len(r)),
		   "polydispersity": r.std(ddof=1) / r.mean(), "peaks": None}
	if len(r) >= 50:
		x = np.log(areas)
		density = gaussian_kde(x)(np.linspace(x.min() - 0.5, x.max() + 0.5, 400))
		out["peaks"] = len(find_peaks(density, prominence=0.15 * density.max())[0])
	return out


## ------------------------------- napari panel -------------------------------

class CellSizePanel:
	"""Dock widget: read the scale, measure cells in one or more fields, show and
	save the distribution. The analysis runs in a thread, so the live view goes on."""

	def __init__(self, live):
		from magicgui.widgets import Container, FloatSpinBox, Label, PushButton, SpinBox, create_widget
		from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
		from matplotlib.figure import Figure
		from napari.layers import Image

		from gui.napari_live import _OnClose

		self.live, self.viewer = live, live.viewer
		_stop.clear()
		self.fields = []                       # one array of cell areas (um2) per measured image

		self.image = create_widget(annotation=Image, label="image")
		self.width = FloatSpinBox(label="field width (um)", value=0, min=0, max=100000, step=1)
		self.most = SpinBox(label="cells to measure", value=100, min=10, max=5000, step=50)
		self.text = Label(value="Focus on the hemocytometer grid, then 1.")
		self.buttons = {}
		for name, action in (("1. Read scale from grid", self.read_scale), ("2. Measure cells", self.measure),
							 ("Live", self.back_to_live), ("Clear", self.clear), ("Save", self.save)):
			self.buttons[name] = PushButton(text=name)
			self.buttons[name].changed.connect(action)

		read, measure, *small = self.buttons.values()
		row = Container(widgets=small, layout="horizontal", labels=False)
		self.box = Container(widgets=[self.image, self.width, read, self.most, measure, row, self.text])
		self.figure = Figure(figsize=(3, 2.5), layout="constrained")
		self.canvas = FigureCanvasQTAgg(self.figure)
		self.canvas.setMinimumHeight(260)
		self.box.native.layout().addWidget(self.canvas)
		self.viewer.window.add_dock_widget(self.box, area="right", name="cell size")
		self.image.reset_choices()
		self.image.value = live.layer
		self._on_close = _OnClose(_stop_cellpose)
		self.viewer.window._qt_window.installEventFilter(self._on_close)

	def _run(self, analyse, show, message):
		"""analyse() in a thread, then show(its result); errors go to the text line.
		Nothing is shown if the window was closed in the meantime."""
		from superqt.utils import thread_worker

		def done(result):
			if not self.live.closed:
				show(result)
		def finished():
			if self.live.closed:
				return
			for b in self.buttons.values():
				b.enabled = True
		def failed(error):
			if not self.live.closed:
				self.text.value = str(error)
		for b in self.buttons.values():
			b.enabled = False
		self.text.value = message
		self.worker = thread_worker(analyse)()
		self.worker.returned.connect(done)
		self.worker.errored.connect(failed)
		self.worker.finished.connect(finished)
		self.worker.start()

	def _frame(self):
		"""A grey copy of the chosen image as it is now."""
		frame = np.array(self.image.value.data)
		return frame[..., 0] if frame.ndim == 3 else frame

	def read_scale(self):
		frame = self._frame()

		def analyse():
			width = scale_from_grid(frame) * frame.shape[1]
			sensor = self.live.cam.sensor_width_um() if hasattr(self.live.cam, "sensor_width_um") else None
			return width, sensor

		def show(result):
			self.width.value, sensor = round(result[0], 1), result[1]
			self.text.value = f"{result[0] / frame.shape[1]:.2f} um per pixel"
			if sensor:
				self.text.value += f", {nearest_objective(sensor / result[0])}x objective ({sensor / result[0]:.1f}x)"
		self._run(analyse, show, "Reading the grid...")

	def measure(self):
		if not self.width.value:
			self.text.value = "Read the scale first, or type the field width."
			return
		frame = self._frame()
		um_px = self.width.value / frame.shape[1]

		def show(result):
			labels, areas = result
			for name in ("measured image", "cells"):
				if name in self.viewer.layers:
					self.viewer.layers.remove(name)
			self.viewer.add_image(frame, name="measured image", contrast_limits=(0, 255))
			self.viewer.add_labels(labels, name="cells").contour = 1
			self.fields.append(areas)
			self.show_distribution(um_px)
		self._run(lambda: find_cells(frame, um_px, self.most.value), show, "Cellpose is outlining the cells...")

	def show_distribution(self, um_px=None):
		areas = np.concatenate(self.fields) if self.fields else np.array([])
		self.figure.clear()
		if len(areas) < 2:
			self.text.value = f"{len(areas)} cells found."
			self.canvas.draw_idle()
			return
		s = summary(areas)
		peaks = "count 50+ for peaks" if s["peaks"] is None else f"{s['peaks']} peak{'s' * (s['peaks'] != 1)}"
		self.text.value = (f"{s['n']} cells, {peaks}\n"
						   f"radius {s['mean_radius']:.1f} um, spread {s['polydispersity']:.0%} (narrow: < 15 %)")
		if um_px and s["mean_radius"] / um_px < 4:
			self.text.value += "\nCells are only a few pixels wide: use a stronger objective."
		ax = self.figure.add_subplot()
		ax.hist(areas, bins="auto", color="#5ec9b3")
		ax.set_xlabel("cell area (um\u00b2)")
		ax.set_ylabel("cells")
		self.canvas.draw_idle()

	def back_to_live(self):
		for name in ("measured image", "cells"):
			if name in self.viewer.layers:
				self.viewer.layers[name].visible = False

	def clear(self):
		self.fields = []
		self.back_to_live()
		self.show_distribution()

	def save(self):
		"""Every cell to cell_sizes_<time>.csv and the plot to .png, in the current
		folder (the experiment's own, when one is open)."""
		import csv, os, time
		if not self.fields:
			self.text.value = "Nothing measured yet."
			return
		name = time.strftime("cell_sizes_%Y%m%d_%H%M%S")
		with open(name + ".csv", "w", newline="") as f:
			table = csv.writer(f)
			table.writerow(["image", "area_um2", "radius_um", "field_width_um"])
			for i, areas in enumerate(self.fields, 1):
				table.writerows([i, round(a, 3), round(r, 3), self.width.value] for a, r in zip(areas, radii(areas)))
		self.figure.savefig(name + ".png", dpi=150)
		self.text.value += f"\nsaved {os.path.abspath(name)}.csv"


def add_panel(live):
	return CellSizePanel(live)


if __name__ == "__main__":
	_outline_file(sys.argv[1])
