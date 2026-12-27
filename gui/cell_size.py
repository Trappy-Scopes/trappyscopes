"""
Cell size distribution from microscope images, as a napari panel.

After the protocol "Determine the size distribution of cells in a suspension"
(Nature Protocols; steps 28-35): image the cells, outline them, and look at the
distribution of their sizes. One narrow peak suggests a synchronised culture.

1. scale_from_grid(img)      um per pixel, from the lines of a Neubauer improved
                             hemocytometer (50 um and 250 um squares)
2. find_cells(img, um_px)    outlines dark cells: a label image and their areas
3. summary(areas)            mean radius, polydispersity, number of peaks

add_panel(live_view) puts all of it in a live view window; the start-up script
scripts/external/cell_size_startup.py switches it on.

The scale is kept as the width of the field of view, which is the same for the
live view and for full-resolution pictures taken with the same objective.

AI Generated (Claude, Anthropic), 2026-12-27.
"""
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

def find_cells(img, um_px, r_min=2.0, r_max=9.0):
	"""
	Outline the dark, in-focus cells. Returns (labels, areas in um2).

	r_min, r_max: accepted cell radius in um; dust and clumps fall outside.
	Blurred cells, and cells that touch the image edge, a grid line or each other
	without separating into round shapes, are left out rather than guessed.
	"""
	from scipy import ndimage as ndi
	from skimage import measure, morphology, segmentation

	## Enlarge coarse images to ~0.5 um per pixel, so outlines are not blocky.
	zoom = int(np.clip(round(um_px / 0.5), 1, 4))
	px = um_px / zoom
	dark = -ndi.zoom(_flat(img), zoom, order=3, grid_mode=True, mode="nearest")
	dark = ndi.gaussian_filter(dark, 0.3 / px)
	rim = morphology.disk(max(1, round(0.8 / px)))     # closes gaps in a cell's dark rim

	def solid(mask):
		return ndi.binary_fill_holes(ndi.binary_closing(mask, rim))

	## Everything clearly darker than the background, one label per cell or clump.
	noise = 1.48 * np.median(np.abs(dark - np.median(dark)))
	clumps = measure.label(solid(dark > 5 * noise))
	if clumps.max() == 0:
		return np.zeros(img.shape, int), np.array([])

	## Outline each one where it is half as dark as its own rim.
	depth = np.zeros(clumps.max() + 1)
	for c in measure.regionprops(clumps, intensity_image=dark):
		depth[c.label] = np.percentile(c.image_intensity[c.image], 85)
	mask = solid(dark > np.where(clumps > 0, depth[clumps] / 2, np.inf))

	## Split touching cells at their necks.
	distance = ndi.gaussian_filter(ndi.distance_transform_edt(mask), 0.3 / px)
	centres = measure.label(morphology.h_maxima(distance, 0.4 / px))
	labels = segmentation.clear_border(segmentation.watershed(-distance, centres, mask=mask))

	## Keep round cells of a plausible size, then drop pale or blurred ones: their
	## edge is much less steep than that of the typical cell.
	steepness = ndi.gaussian_gradient_magnitude(dark, 0.3 / px)
	round_cells = [c for c in measure.regionprops(labels, intensity_image=steepness)
				   if r_min <= np.sqrt(c.area / np.pi) * px <= r_max
				   and c.solidity > 0.87 and c.eccentricity < 0.8]
	if not round_cells:
		return np.zeros(img.shape, int), np.array([])
	edge = {c.label: np.percentile(c.image_intensity[c.image], 75) for c in round_cells}
	sharp = np.median(list(edge.values()))
	cells = [c for c in round_cells if edge[c.label] > 0.4 * sharp]

	## Cells are convex: a notch is an unclosed bit of rim, so fill it.
	outlined = np.zeros(mask.shape, int)
	for c in cells:
		outlined[c.slice][c.image_convex] = c.label
	return outlined[::zoom, ::zoom], np.array([c.area_convex * px**2 for c in cells])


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
		from magicgui.widgets import Container, FloatSpinBox, Label, PushButton, create_widget
		from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
		from matplotlib.figure import Figure
		from napari.layers import Image

		self.live, self.viewer = live, live.viewer
		self.fields = []                       # one array of cell areas (um2) per measured image

		self.image = create_widget(annotation=Image, label="image")
		self.width = FloatSpinBox(label="field width (um)", value=0, min=0, max=100000, step=1)
		self.r_min = FloatSpinBox(label="radius from (um)", value=2, min=0.5, max=50, step=0.5)
		self.r_max = FloatSpinBox(label="radius to (um)", value=9, min=1, max=100, step=0.5)
		self.text = Label(value="1. Focus on the hemocytometer grid\n   and read the scale.")
		self.buttons = {}
		for name, action in (("1. Read scale from grid", self.read_scale), ("2. Measure cells (adds up)", self.measure),
							 ("Back to live view", self.back_to_live), ("Clear cells", self.clear), ("Save", self.save)):
			self.buttons[name] = PushButton(text=name)
			self.buttons[name].changed.connect(action)

		read, measure, *rest = self.buttons.values()
		self.box = Container(widgets=[self.image, read, self.width, self.r_min, self.r_max, measure, *rest, self.text])
		self.figure = Figure(figsize=(3, 4), layout="constrained")
		self.canvas = FigureCanvasQTAgg(self.figure)
		self.canvas.setMinimumHeight(330)
		self.box.native.layout().addWidget(self.canvas)
		self.viewer.window.add_dock_widget(self.box, area="right", name="cell size")
		self.image.reset_choices()
		self.image.value = live.layer

	def _run(self, analyse, show, message):
		"""analyse() in a thread, then show(its result); errors go to the text line."""
		from superqt.utils import thread_worker

		def finished():
			for b in self.buttons.values():
				b.enabled = True
		def failed(error):
			self.text.value = str(error)
		for b in self.buttons.values():
			b.enabled = False
		self.text.value = message
		self.worker = thread_worker(analyse)()
		self.worker.returned.connect(show)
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
			self.text.value = f"{result[0] / frame.shape[1]:.3f} um per pixel"
			if sensor:
				magnification = sensor / result[0]
				self.text.value += f"\nmagnification {magnification:.1f}x: {nearest_objective(magnification)}x objective"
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
		self._run(lambda: find_cells(frame, um_px, self.r_min.value, self.r_max.value), show, "Finding cells...")

	def show_distribution(self, um_px=None):
		areas = np.concatenate(self.fields) if self.fields else np.array([])
		self.figure.clear()
		if len(areas) < 2:
			self.text.value = f"{len(areas)} cells found."
			self.canvas.draw_idle()
			return
		s = summary(areas)
		peaks = "50 cells needed to count peaks" if s["peaks"] is None else f"{s['peaks']} peak{'s' * (s['peaks'] != 1)} in the area distribution"
		self.text.value = (f"{s['n']} cells in {len(self.fields)} image{'s' * (len(self.fields) != 1)}\n"
						   f"radius {s['mean_radius']:.2f} \u00b1 {s['sem']:.2f} um (mean \u00b1 sem)\n"
						   f"polydispersity {s['polydispersity']:.0%} (small: < 15 %)\n{peaks}")
		if um_px and s["mean_radius"] / um_px < 4:
			self.text.value += "\nCells are < 4 pixels in radius:\nuse a stronger objective."
		for i, (values, label) in enumerate(((areas, "cell area (um\u00b2)"), (radii(areas), "cell radius (um)"))):
			ax = self.figure.add_subplot(2, 1, i + 1)
			ax.hist(values, bins="auto", color="#5ec9b3")
			ax.set_xlabel(label)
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
