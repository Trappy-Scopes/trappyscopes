"""
Cell size distribution from microscope images, as a napari panel.

After the protocol "Determine the size distribution of cells in a suspension"
(Nature Protocols; steps 28-35): image the cells, outline them, and look at the
distribution of their sizes. One narrow peak suggests a synchronised culture.

1. scale_from_grid(img)      um per pixel, from the lines of a Neubauer improved
                             hemocytometer (50 um and 250 um squares)
2. find_cells(img, um_px)    outlines the cells with Cellpose: a label image and areas;
                             outline_cells() does several images at once
3. summary(cells)            mean radius, polydispersity, number of peaks

or, much faster, only the number of cells:
   count_cells(views, um_px) without Cellpose, in the 1 mm square, and cells per mL

save_grid(), save_sizes() and save_count() put the data in the folder of the open
experiment, a figure of each step (gui/cell_plots.py) in its "analysis" folder, and the
results in its measurement streams "cell_size" and "cell_counts". Without an open
experiment nothing is saved. measure_files(files, field_um) and count_files(files,
field_um) do the same with saved pictures, from the CLI.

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
import time

import numpy as np

NO_EXPERIMENT = "NOT SAVED: no experiment is open. Press New experiment, then Save."

FINE_UM, COARSE_UM = 50, 250                       # Neubauer improved line spacings
SQUARE_UM = 1000                                   # the corner square: 4 x 4 coarse ones between triple lines
SIZES = 0.4, 2.0                                   # cells are this many times the typical diameter
OBJECTIVES = (4, 5, 10, 20, 32, 40, 60, 63, 100)   # what the measured magnification is matched to


## ------------------------------- 1. scale -------------------------------

def _flat(img):
	"""The image minus its smooth background: cells are negative, bright lines positive."""
	from scipy.ndimage import gaussian_filter
	from skimage.transform import resize
	img = img.astype(np.float32)
	small = gaussian_filter(img[::4, ::4], min(img.shape) / 30 / 4)     # so wide a blur needs only every 4th pixel
	return img - resize(small, img.shape, order=1)


def grey(pictures):
	"""Colour pictures as grey ones, for the analysis; grey ones stay as they are."""
	pictures = np.asarray(pictures)
	return pictures if pictures.shape[-1] != 3 else np.round(pictures @ [0.299, 0.587, 0.114]).astype(np.uint8)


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
	"""um per pixel from the hemocytometer lines in `img`; see read_grid()."""
	return read_grid(img)["um_px"]


def read_grid(img):
	"""
	Read the hemocytometer lines in `img`: {um_px, tilt, gaps, axes}, where axes holds
	the lines and their fit for the columns and the rows (see cell_plots.grid_figure).
	Raises ValueError with advice when the grid cannot be read with certainty.
	"""
	from scipy.ndimage import rotate
	flat = _flat(img)
	tilt = _tilt(flat)
	upright = rotate(flat, tilt, reshape=False, order=1)
	axes = [{"name": "columns", "profile": upright.mean(axis=0)}, {"name": "rows", "profile": upright.mean(axis=1)}]
	for axis in axes:
		axis["peaks"] = _line_positions(axis["profile"])
	gaps = np.sort(np.concatenate([np.diff(axis["peaks"]) for axis in axes]))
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
	fitted = []
	for axis in axes:
		lines = axis["peaks"]
		if len(lines) < 2:
			continue
		lines = np.array([g.mean() for g in np.split(lines, np.where(np.diff(lines) > fine / 2)[0] + 1)])
		steps = np.concatenate([[0], np.cumsum(np.round(np.diff(lines) / fine))])
		if steps[-1] == 0:
			continue
		slope, start = np.polyfit(steps, lines, 1)
		if np.abs(start + slope * steps - lines).max() > 0.1 * fine:
			raise ValueError("The lines are not evenly spaced: is this a Neubauer improved grid, in focus?")
		fitted.append({**axis, "lines": lines, "steps": steps, "slope": slope, "start": start})
	longest = max(fitted, key=lambda axis: axis["steps"][-1])
	return {"um_px": FINE_UM / longest["slope"], "tilt": tilt, "gaps": size, "axes": fitted}


def find_square(img, um_px):
	"""
	Where the 1 mm corner square of the hemocytometer is in `img`, as a mask, even if part
	of it is outside the picture. Its borders are triple lines, about three times as
	bright as the three single lines between them, one every 250 um.
	"""
	from scipy.ndimage import rotate
	flat = _flat(img)
	tilt = _tilt(flat)
	upright = rotate(flat, tilt, reshape=False, order=1)
	x, y = (_square_start(upright.mean(axis=axis), um_px) for axis in (0, 1))

	## The mask is made in the picture itself: turn its pixels upright, by the tilt.
	height, width = img.shape
	down, along = np.mgrid[:height, :width]
	down, along = down - (height - 1) / 2, along - (width - 1) / 2
	cos, sin = np.cos(np.radians(tilt)), np.sin(np.radians(tilt))
	column = (cos * along + sin * down + (width - 1) / 2) * um_px
	row = (cos * down - sin * along + (height - 1) / 2) * um_px
	return (column > x) & (column < x + SQUARE_UM) & (row > y) & (row < y + SQUARE_UM)


def _square_start(profile, um_px):
	"""Start of the corner square along one direction, in um; below 0 if it is cut off."""
	peaks = _line_positions(profile)
	groups = np.split(peaks, np.where(np.diff(peaks) * um_px > FINE_UM / 2)[0] + 1)
	lines = np.array([group.mean() for group in groups]) * um_px
	end, reach = len(profile) * um_px, 12                          # um; half the width of a triple line
	above = profile - np.median(profile)
	light = np.array([above[max(round((line - reach) / um_px), 0):round((line + reach) / um_px) + 1].sum() for line in lines])
	triple = light > 1.7 * np.median(light)

	def fits(start):
		"""Is every line where it should be, triple or single, and is there no other?"""
		for number in range(5):
			line = start + number * COARSE_UM
			if reach < line < end - reach:                         # in the picture
				off = np.abs(lines - line)
				if off.min() > 8 or triple[off.argmin()] != (number in (0, 4)):
					return False
		inside = lines[(lines > start + reach) & (lines < start + SQUARE_UM - reach)]
		return len(inside) >= 2 and np.abs((inside - start + 25) % COARSE_UM - 25).max() < 9

	starts = [start for start in np.subtract.outer(lines, COARSE_UM * np.arange(5)).ravel() if fits(start)]
	if not starts:
		raise ValueError("the 1 mm square of the grid was not found")
	return max(starts, key=lambda start: min(start + SQUARE_UM, end) - max(start, 0))


def nearest_objective(magnification):
	return min(OBJECTIVES, key=lambda m: abs(np.log(m / magnification)))


## ------------------------------- 2. cells -------------------------------

def find_cells(img, um_px, most=100, cell_um=11):
	"""Outline the cells in one image: (labels, areas in um2) of the good ones."""
	labels, cells = np.zeros((1, *img.shape), int), []
	for labels, cells, done, total in outline_cells([img], um_px, most, cell_um):
		pass
	good, _ = sort_out(cells, cell_um)
	return np.where(np.isin(labels[0], [c["label"] for c in good]), labels[0], 0), np.array([c["area"] for c in good])


def outline_cells(views, um_px, most=100, cell_um=11):
	"""
	Outline the cells in several images of the same size, with Cellpose (model cyto3).
	A generator: after each spot it yields (labels, cells, spots done, spots in all).
	labels is one stack for all views and cells a list of what measure_shape() returns,
	plus the view and the label; both keep growing. Some are not cells: see wrong().

	Cellpose is slow without a GPU, and most of an image is empty. So a quick search
	for dark spots says where cells may be, and Cellpose gets one small piece of the
	image around each: ~1 s per cell on a Raspberry Pi 4, whatever the field.

	most: at most this many spots are outlined, picked at random from all the views.
	cell_um: rough cell diameter. Cellpose was trained on cells 30 pixels wide, so
	the pieces are enlarged (or reduced) until the cells are. Too small a value makes
	it cut cells in half.
	"""
	zoom = 30 * um_px / cell_um
	spots = [(v, c["y"], c["x"]) for v, (sharp, _) in enumerate(_search(views, um_px, cell_um)) for c in sharp]
	views, noises = zip(*(_without_lines(view) for view in views))
	spots = np.random.default_rng(0).permutation(spots)[:most]

	pieces = _pieces(views, spots, zoom)

	## Draw the cell in the middle of each piece in its view, which gets a frame of
	## -1 so that pieces can stick out over its edge.
	reach = int((PIECE // 2 - 1) / zoom)
	framed = np.pad(np.zeros((len(views), *views[0].shape), np.int32), ((0, 0), (reach, reach), (reach, reach)), constant_values=-1)
	labels = framed[:, reach:-reach, reach:-reach]
	to_piece = (np.arange(-reach, reach + 1) * zoom + PIECE // 2).round().astype(int)
	centre = slice(PIECE // 2 - 6, PIECE // 2 + 7)
	cells = []
	for done, (number, found) in enumerate(_cellpose(pieces), 1):
		middle = found[centre, centre]
		if middle.any():
			cell = found == np.bincount(middle[middle > 0]).argmax()
			v, y, x = spots[number]
			window = framed[v, y:y + 2 * reach + 1, x:x + 2 * reach + 1]
			drawn = cell[np.ix_(to_piece, to_piece)]
			cut_off = (window[drawn] < 0).any()
			drawn_before = (window[drawn] > 0).mean() > 0.3 if drawn.any() else True
			empty = pieces[number][cell].mean() > -3 * noises[v]     # Cellpose outlines bits of background too
			if not (cut_off or drawn_before or empty):
				window[drawn] = len(cells) + 1
				cells.append({"view": int(v), "label": len(cells) + 1, "y": int(y), "x": int(x), **measure_shape(cell, pieces[number], um_px / zoom)})
		yield labels, cells, done, len(pieces)


def _pieces(views, spots, zoom):
	"""The PIECE x PIECE pixels around each spot (view, y, x), enlarged by zoom."""
	from scipy import ndimage as ndi
	steps = (np.arange(PIECE) - PIECE // 2) / zoom         # how far each row or column is from the spot
	smooth = [ndi.spline_filter(ndi.gaussian_filter(view, 0.5 / zoom) if zoom < 1 else view) for view in views]
	return [ndi.map_coordinates(smooth[v], np.meshgrid(y + steps, x + steps, indexing="ij"), prefilter=False, mode="reflect")
			for v, y, x in spots]


def measure_shape(cell, piece, um_px):
	"""Fit an ellipse to an outlined cell (scikit-image's regionprops: the ellipse with
	the same second moments). Sizes in um; the area is the ellipse's. outline (points) and
	centre are in um from the middle of the piece, turn is the angle of the long axis."""
	from scipy.ndimage import binary_dilation, binary_erosion, gaussian_gradient_magnitude
	from skimage.draw import ellipse
	from skimage.measure import find_contours, regionprops
	fit = regionprops(cell.astype(int))[0]
	middle = np.array(cell.shape) // 2
	long, short = fit.axis_major_length, fit.axis_minor_length
	oval = np.zeros_like(cell)
	oval[ellipse(*fit.centroid, long / 2, short / 2, shape=cell.shape, rotation=fit.orientation)] = True
	border = binary_dilation(cell, iterations=2) & ~binary_erosion(cell, iterations=2)
	return {"area": np.pi / 4 * long * short * um_px**2, "length": long * um_px, "width": short * um_px,
			"fit": (cell & oval).sum() / (cell | oval).sum(),                      # 1: a perfect ellipse
			"sharpness": gaussian_gradient_magnitude(piece, 1.5)[border].mean(),   # low: out of focus
			"outline": (max(find_contours(cell, 0.5), key=len) - middle) * um_px,
			"centre": (np.array(fit.centroid) - middle) * um_px, "turn": fit.orientation}


def size_filter(cell_um):
	"""The smallest and largest diameter in um that counts as a cell."""
	return SIZES[0] * cell_um, SIZES[1] * cell_um


def wrong(cell, cells, cell_um):
	"""Why an outline is not a good cell, or "" if it is one."""
	diameter = 2 * radii(cell["area"])
	sharp = np.percentile([c["sharpness"] for c in cells], 90)
	small, large = size_filter(cell_um)
	if not small < diameter < large:
		return "size"
	if cell["fit"] < 0.93:
		return "shape"
	if cell["sharpness"] < sharp / 2:
		return "out of focus"
	return ""


def sort_out(cells, cell_um):
	"""(the good cells, {label: what is wrong with it} of the others)"""
	reasons = {c["label"]: wrong(c, cells, cell_um) for c in cells}
	return [c for c in cells if not reasons[c["label"]]], {label: why for label, why in reasons.items() if why}


def same_place(a, b, shape):
	"""
	True if two views share cells. a, b: the cells of find_spots() in each, shape: of a view.

	If the stage did not move, the cells are at the same pixels. If it moved, one shift
	brings the cells of a onto those of b: the shift most pairs of cells agree on.
	Views of different places had at most 0.2 of their cells in common, of the same 0.85.
	"""
	from scipy.spatial import cKDTree
	from scipy.spatial.distance import cdist
	a, b = (np.array([(c["y"], c["x"]) for c in cells], float).reshape(-1, 2) for cells in (a, b))
	if not len(a) or not len(b):
		return False
	near = 8                                       # pixels
	apart = cdist(a, b)
	if (apart < near).any(axis=1).mean() > 0.8:
		return True
	dirt = apart < near / 2                        # dirt on the optics stays at the same pixel
	a, b = a[~dirt.any(axis=1)], b[~dirt.any(axis=0)]
	if not len(a) or not len(b):
		return False

	a = a[::len(a) // 200 + 1]                     # 200 cells are enough, and much faster
	shifts = (b[:, None] - a).reshape(-1, 2)
	agree = cKDTree(shifts).query_ball_point(shifts, near, return_length=True)
	chance = len(a) * len(b) * np.pi * near**2 / np.prod(shape) * np.prod(1 - np.abs(shifts) / shape, axis=1)
	beyond_chance = (agree - chance) / np.sqrt(chance + 1)
	best = np.argmax(beyond_chance)
	moved = a + shifts[best]
	in_both = ((moved >= 0) & (moved < shape)).all(axis=1).sum()
	return bool(beyond_chance[best] > 8 and agree[best] > 0.5 * in_both)


def _without_lines(img):
	"""(the image with an even background and no bright lines, its noise)"""
	without = img.astype(np.float32)
	for _ in range(3):                             # again without the lines: they brighten the background next to them
		flat = _flat(without)
		noise = 1.48 * np.median(np.abs(flat - np.median(flat)))
		without = without - np.maximum(flat - 4 * noise, 0)
	return np.minimum(flat, 4 * noise), noise


def find_spots(img, um_px, cell_um=11):
	"""
	Every dark spot in an image, as a dict with y, x, area, fit, sharpness and "why" it
	is not a cell ("" if it is one). Sharp cells are not dark spots but rings, or two dark
	arcs with bright tips, so small gaps are closed and rings filled first. Touching
	cells are split (watershed), but a round spot of the size of a cell is one cell.
	All steps are scikit-image's or scipy's own.
	"""
	from scipy import ndimage as ndi
	from skimage.feature import peak_local_max
	from skimage.measure import label, regionprops
	from skimage.morphology import disk
	from skimage.segmentation import watershed
	pixels = lambda um: max(round(um / um_px), 1)
	flat, _ = _without_lines(img)
	background = np.maximum(np.median(img), 1)
	darkness = -100 * flat / background                                   # % of the background
	closed = ndi.grey_closing(ndi.gaussian_filter(darkness, 0.6), footprint=disk(pixels(1.9)))
	dark = ndi.binary_opening(ndi.binary_fill_holes(closed > 15), disk(1))
	lumps = label(dark)
	smooth = ndi.gaussian_filter(closed, 1.9 / um_px)
	peaks = peak_local_max(smooth, min_distance=pixels(3.8), labels=lumps, exclude_border=False)
	seeds = np.zeros(img.shape, int)
	one_cell = [lump.label for lump in regionprops(lumps) if lump.solidity > 0.92
				and lump.axis_minor_length > 0.7 * lump.axis_major_length and 2 * radii(lump.area * um_px**2) < 1.5 * cell_um]
	lump = lumps[tuple(peaks.T)]
	seeds[tuple(peaks.T)] = np.where(np.isin(lump, one_cell), len(peaks) + lump, np.arange(1, len(peaks) + 1))
	edges = ndi.gaussian_gradient_magnitude(flat, 1.4 / um_px)

	small, large = size_filter(cell_um)
	lump_area = np.bincount(lumps.ravel()) * um_px**2
	spots = []
	for spot in regionprops(watershed(-smooth, seeds, mask=dark), intensity_image=np.dstack([darkness, edges])):
		area, (y, x) = spot.area * um_px**2, spot.centroid
		if area < 12:                                                    # um2: specks and noise
			continue
		values = spot.image_intensity[spot.image]
		if not small < 2 * radii(area) < large:
			why = "size"
		elif lump_area[lumps[tuple(spot.coords[0])]] > np.pi / 4 * large**2:
			why = "lump"                                                 # a piece of something much larger than a cell
		elif spot.solidity < 0.86 or spot.axis_minor_length < 0.4 * spot.axis_major_length:
			why = "shape"
		elif np.percentile(values[:, 0], 80) < 30:
			why = "faint"
		else:
			why = ""
		spots.append({"y": int(y), "x": int(x), "area": float(area), "fit": float(spot.solidity),
					  "sharpness": float(np.percentile(values[:, 1], 90)), "why": why})
	return spots


def split_blurred(cells):
	"""(the sharp ones, the blurred ones) of find_spots(). Sizes need sharp cells."""
	limit = 0.4 * np.percentile([c["sharpness"] for c in cells], 90) if cells else 0
	return [c for c in cells if c["sharpness"] > limit], [c for c in cells if c["sharpness"] <= limit]


def _search(views, um_px, cell_um):
	"""What Cellpose gets from each view, (sharp cells, blurred ones it is spared)."""
	return [split_blurred([c for c in find_spots(view, um_px, cell_um) if not c["why"]]) for view in views]


PIECE = 96           # pixels; a cell is ~30 wide in it. Smaller is faster, but 64 loses cells
_running = []        # the Cellpose programs at work
_stop = threading.Event()      # set when the window closes


def _cellpose(pieces, workers=2):
	"""
	Yields (number of the piece, its labels) as they get done. Cellpose runs as separate
	programs at low priority, which share the pieces: faster than one with more threads,
	and the live view stays smooth.
	"""
	if not len(pieces):
		return
	with tempfile.TemporaryDirectory() as folder:
		np.save(f"{folder}/pieces.npy", np.array(pieces, np.float32))
		read, write = os.pipe()                  # all programs report to this one pipe
		with open(f"{folder}/errors.txt", "w") as errors:
			_running[:] = [subprocess.Popen(["nice", "-n", "10", sys.executable, "-W", "ignore", __file__, folder, str(i), str(workers)],
											stdout=write, stderr=errors)
						   for i in range(workers)]
		os.close(write)
		if _stop.is_set():
			_stop_cellpose()
		with open(read) as reports:
			for line in reports:
				if line.startswith("done "):
					number = int(line.split()[1])
					yield number, np.load(f"{folder}/labels_{number}.npy")
		failed = [p for p in _running if p.wait() != 0]
		if failed and not _stop.is_set():
			raise RuntimeError("Cellpose failed: " + (open(f"{folder}/errors.txt").read().strip().splitlines() or ["?"])[-1])


def _stop_cellpose():
	_stop.set()
	for program in _running:
		if program.poll() is None:
			program.terminate()


def _outline_share(folder, first, every):
	"""What each of those programs does: outline pieces first, first + every, ..."""
	import torch
	from cellpose import core, models
	torch.set_num_threads(1)
	pieces = np.load(f"{folder}/pieces.npy")
	model = models.CellposeModel(gpu=core.use_gpu(), model_type="cyto3")
	for number in range(first, len(pieces), every):
		low, high = np.percentile(pieces[number], [1, 99])
		labels = model.eval((pieces[number] - low) / (high - low), diameter=30, channels=[0, 0], normalize=False,
							flow_threshold=0.1)[0]     # Cellpose's own check of each outline; its default, 0.4, lets debris in
		np.save(f"{folder}/labels_{number}.npy", labels.astype(int))
		print("done", number, flush=True)


## ------------------------------- fast count -------------------------------

SPECK = 0.6          # what is smaller than this many cell diameters is not counted as a cell


def on_optics(spots, pixels=6):
	"""
	Which spots are dirt on the camera or the lenses: those at the same pixel in three
	views or more. Cells move with the slide, dirt on the optics does not.
	"""
	from scipy.spatial.distance import cdist
	places, views = np.array([(s["y"], s["x"]) for s in spots]).reshape(-1, 2), np.array([s["view"] for s in spots])
	near = cdist(places, places) < pixels
	return sum(near[:, views == v].any(axis=1) for v in set(views)) >= 3


def count_cells(views, um_px, cell_um=11, df=1):
	"""
	Count the cells in the 1 mm corner square of the hemocytometer, without Cellpose.
	Unlike for the sizes, a cell may be out of focus: it is still in the volume.
	Not counted are specks, and dirt on the optics (which takes three views to recognise).

	A view rarely shows the whole square, but how much it shows is known from the grid:
	    count for the whole square = cells seen / visible part of its 1 mm2
	    cells per mL = mean count x 10000 x df        (chamber 0.1 mm deep, df: dilution)
	the formula of scripts/growthexps/cellcounting.py. Views without a readable square
	are left out. Returns a dict: counts (whole squares), seen, visible (mm2 per view),
	density, error, df, spots (of find_spots(), with their view) and squares (masks).
	"""
	squares, visible, spots = [], [], []
	for v, view in enumerate(views):
		try:
			square = find_square(view, um_px)
		except ValueError:
			square = np.zeros(view.shape, bool)
		squares.append(square)
		visible.append(float(square.sum() * um_px**2 / 1e6))
		for spot in find_spots(view, um_px, cell_um):
			if not square[spot["y"], spot["x"]]:
				spot["why"] = "outside"
			spots.append({"view": v, **spot})
	inside = [spot for spot in spots if spot["why"] != "outside"]
	for spot, dirt in zip(inside, on_optics(inside) if inside else []):
		if not spot["why"]:
			spot["why"] = "dirt" if dirt else "speck" if 2 * radii(spot["area"]) < SPECK * cell_um else ""
	seen = [sum(s["view"] == v and not s["why"] for s in spots) for v in range(len(views))]
	counts = np.array([n / area for n, area in zip(seen, visible) if area])
	if not len(counts):
		raise ValueError("No view shows the 1 mm square of the grid: put a corner square (4 x 4) in view, in focus.")

	## The error: from the number of cells, or from how much the views differ if that is more.
	error = 1 / np.sqrt(max(sum(seen), 1))
	if len(counts) > 1 and counts.any():
		error = max(error, counts.std(ddof=1) / np.sqrt(len(counts)) / counts.mean())
	return {"counts": [round(float(n), 1) for n in counts], "seen": seen, "visible": visible, "df": df,
			"density": float(counts.mean() * 1e4 * df), "error": float(error), "spots": spots, "squares": squares}


## ------------------------------- 3. distribution -------------------------------

def radii(areas):
	"""Radius in um of a circle (the outline of a sphere) with each area."""
	return np.sqrt(np.asarray(areas) / np.pi)


def summary(cells):
	"""{n, mean_radius, sem, polydispersity, peaks} of the cell radii: half the
	shorter axis of each cell's ellipse, in um.

	polydispersity: sd / mean; the protocol calls < 15 % small.
	peaks: number of clear maxima of the smoothed distribution of log(radius), those
	rising above 15 % of the highest; None below 50 cells, where it means nothing.
	"""
	from scipy.signal import find_peaks
	from scipy.stats import gaussian_kde
	r = np.array([c["width"] / 2 for c in cells])
	out = {"n": len(r), "mean_radius": r.mean(), "sem": r.std(ddof=1) / np.sqrt(len(r)),
		   "polydispersity": r.std(ddof=1) / r.mean(), "peaks": None}
	if len(r) >= 50:
		x = np.log(r)
		density = gaussian_kde(x)(np.linspace(x.min() - 0.25, x.max() + 0.25, 400))
		out["peaks"] = len(find_peaks(density, prominence=0.15 * density.max())[0])
	return out


def describe_count(result):
	unread = [str(v) for v, area in enumerate(result["visible"], 1) if not area]
	why = [s["why"] for s in result["spots"]]
	return (f"seen {' + '.join(map(str, result['seen']))} = {sum(result['seen'])} cells\n"
			f"in {sum(result['visible']):.2f} of {len(result['counts'])} squares: {np.mean(result['counts']):.0f} per square\n"
			f"{result['density']:.2e} cells/mL \u00b1 {result['error']:.0%}, dilution x{result['df']:g}\n"
			f"not counted: {why.count('speck')} specks, "
			+ (f"{why.count('dirt')} times dirt on the optics" if len(result["seen"]) > 2 else "dirt on the optics needs 3 views")
			+ (f"\nno grid square found in view {', '.join(unread)}: not used" if unread else ""))


def describe(cells, left_out):
	"""The result in words."""
	if len(cells) < 2:
		text = f"{len(cells)} cells found."
	else:
		s = summary(cells)
		peaks = "count 50+ for peaks" if s["peaks"] is None else f"{s['peaks']} peak{'s' * (s['peaks'] != 1)}"
		text = (f"{s['n']} cells, {peaks}\n"
				f"radius {s['mean_radius']:.1f} um, spread {s['polydispersity']:.0%} (narrow: < 15 %)")
	if left_out:
		reasons = list(left_out.values())
		text += "\nleft out (red): " + ", ".join(f"{reasons.count(r)} {r}" for r in ("size", "shape", "out of focus") if r in reasons)
	return text


## ------------------------------- 4. saving -------------------------------
## Only with an experiment open. Data (tables, pictures) go in its folder, the figures
## in its "analysis" folder, and the results in its measurement streams.

def _experiment():
	from expframework.experiment import Experiment
	if Experiment.current is None:
		raise RuntimeError(NO_EXPERIMENT)
	return Experiment.current


def _save_figure(name, draw, *args):
	"""Draw a figure of gui/cell_plots.py into analysis/<name>_<time>.png."""
	from matplotlib.figure import Figure
	figure = Figure(layout="constrained")
	draw(figure, *args)
	figure.savefig(_experiment().newfile(f"analysis/{name}_{time.strftime('%H%M%S')}.png", attribs={}, eid=False), dpi=110)


def _save_data(name, pictures, rows):
	"""The table (a list of dicts) as .csv and the pictures as .tif, one page each.
	Returns the csv's name."""
	import csv
	import tifffile
	exp, name = _experiment(), f"{name}_{time.strftime('%Y%m%d_%H%M%S')}"
	table_file = exp.newfile(name + ".csv", attribs={})
	with open(table_file, "w", newline="") as f:
		table = csv.DictWriter(f, list(rows[0]) if rows else ["view"])
		table.writeheader()
		table.writerows(rows)
	pictures = np.asarray(pictures)
	## Say what it is: tifffile would take 3 or 4 grey pictures for one in colour.
	tifffile.imwrite(exp.newfile(name + ".tif", attribs={}), pictures, photometric="rgb" if pictures.shape[-1] == 3 else "minisblack")
	return os.path.basename(table_file)


def _stream(name, measurements, monitors):
	exp = _experiment()
	if name not in exp.mstreams:
		exp.new_measurementstream(name, measurements=measurements, monitors=monitors)
	return exp.mstreams[name]


def save_grid(img, grid, sensor_um=None):
	"""Step 1: the figure, and the scale in the experiment's parameters."""
	from gui import cell_plots
	exp = _experiment()
	width = img.shape[1] * grid["um_px"]
	exp.params.update(um_per_pixel=float(grid["um_px"]), field_width_um=float(width))
	if sensor_um:
		exp.params["magnification"] = float(sensor_um / width)
	exp.__save__()
	_save_figure("1_scale_from_grid", cell_plots.grid_figure, img, grid, sensor_um)


def save_sizes(pictures, cells, field_um, cell_um, most, sample=""):
	"""Steps 2 and 3: cells is all that outline_cells() found."""
	from gui import cell_plots
	views = grey(pictures)
	good, left_out = sort_out(cells, cell_um)
	um_px = field_um / views[0].shape[1]
	zoom = 30 * um_px / cell_um
	file = _save_data("cell_sizes", pictures, [
		{"view": c["view"] + 1, "y": c["y"], "x": c["x"], "left_out": left_out.get(c["label"], ""), "area_um2": round(c["area"], 3),
		 "radius_um": round(c["width"] / 2, 3), "length_um": round(c["length"], 3), "width_um": round(c["width"], 3),
		 "field_width_um": field_um} for c in cells])
	_save_figure("2_spots_crops_cells", cell_plots.steps_figure, views, _search(views, um_px, cell_um),
				 cells, left_out, PIECE / zoom, most)
	if len(good) > 1:
		s = summary(good)
		_save_figure("3_cell_sizes", cell_plots.sizes_figure, good, size_filter(cell_um))
		_save_figure("4_measured_cells", cell_plots.cells_figure, pictures, good, um_px)
		stream = _stream("cell_size", ["cells", "radius_um", "radius_spread", "area_um2", "peaks"],
						 ["sample", "views", "left_out", "field_width_um", "cell_diameter_um", "file"])
		stream(sample=sample, cells=s["n"], radius_um=float(s["mean_radius"]), radius_spread=float(s["polydispersity"]),
			   area_um2=float(np.mean([c["area"] for c in good])), peaks=s["peaks"], views=len(views), left_out=len(left_out),
			   field_width_um=float(field_um), cell_diameter_um=float(cell_um), file=file)
	return file


def save_count(pictures, result, sample=""):
	"""The fast count. The stream is the "cell_counts" of scripts/growthexps/cellcounting.py:
	its counts are for whole 1 mm squares, seen is what was counted."""
	from gui import cell_plots
	file = _save_data("cell_counts", pictures, [
		{"view": s["view"] + 1, "y": s["y"], "x": s["x"], "left_out": s["why"], "area_um2": round(s["area"], 3),
		 "solidity": round(s["fit"], 3)} for s in result["spots"]])
	_save_figure("cell_count", cell_plots.count_figure, grey(pictures), result)
	stream = _stream("cell_counts", ["counts"], ["df", "density", "label", "sep", "mutant", "condition", "error", "seen", "visible_mm2", "file"])
	stream(counts=result["counts"], df=float(result["df"]), density=result["density"], label=sample, sep=None, mutant=None,
		   condition=None, error=result["error"], seen=result["seen"], visible_mm2=result["visible"], file=file)
	return file


def send(exp):
	"""exp.sync_dir(), and in words how it went. exp may be closed already."""
	exp.sync_dir()
	ok = [transfer["attribs"]["ok"] for transfer in exp.transfers()]
	if not ok or not all(ok):
		return f"Experiment {exp.eid}: {ok.count(False)} of {len(ok)} copies to the file server FAILED.\nEverything is still in {exp.exp_dir}"
	return f"Experiment {exp.eid} closed.\nOn the file server: all {len(ok)} files and folders."


def read_pictures(files):
	"""All pictures in the files, .tif stacks of the panel or .png snaps, as one stack."""
	import tifffile
	from skimage import io
	pictures = []
	for file in map(os.path.expanduser, files):
		picture = tifffile.imread(file) if file.endswith(".tif") else io.imread(file)
		pictures += [picture] if picture.ndim == 2 or picture.ndim == 3 and picture.shape[-1] == 3 else list(picture)
	return np.array(pictures)


def count_files(files, field_um, cell_um=11, df=1, sample=""):
	"""Count the cells in saved pictures, save the result in the open experiment and return it."""
	_experiment()
	pictures = read_pictures(files)
	result = count_cells(grey(pictures), field_um / pictures.shape[2], cell_um, df)
	print(describe_count(result))
	print("saved", save_count(pictures, result, sample))
	return result


def measure_files(files, field_um, most=1000, cell_um=11):
	"""Measure saved pictures (.tif stacks of the panel, or snaps) of the same field
	width, save the result in the open experiment and return the good cells."""
	_experiment()
	pictures = read_pictures(files)
	views = grey(pictures)
	cells = []
	for labels, cells, done, total in outline_cells(views, field_um / views[0].shape[1], most, cell_um):
		print(f"\rCellpose: {done} of {total} spots", end="", flush=True)
	good, left_out = sort_out(cells, cell_um)
	print("\n" + describe(good, left_out))
	print("saved", save_sizes(pictures, cells, field_um, cell_um, most))
	return good


## ------------------------------- napari panel -------------------------------

class CellSizePanel:
	"""
	Dock widget. Read the scale, capture views, then measure the cells in all of them
	(Cellpose) or just count them (fast). Results are saved when an experiment is open.

	A view is a still copy of the live picture. The analysis works on those copies, in the
	background, so the live view goes on and the stage can be moved.
	"""

	def __init__(self, live):
		from magicgui.widgets import Container, FloatSpinBox, Label, LineEdit, PushButton, SpinBox
		from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
		from matplotlib.figure import Figure

		from gui.napari_live import _OnClose

		self.live, self.viewer = live, live.viewer
		self.fps = live.max_fps
		_stop.clear()
		self.views = []                        # captured pictures
		self.cells_in = []                     # the cells the quick search finds in each of them
		self.views_done = False                # True once they are measured or counted
		self.unsaved = []                      # functions that save what was made without an experiment

		self.sample = LineEdit(label="sample")
		self.experiment = PushButton(text="New experiment")
		self.experiment.changed.connect(self.toggle_experiment)

		self.width = FloatSpinBox(label="field width (um)", value=0, min=0, max=100000, step=1)
		self.cell_um = FloatSpinBox(label="cell diameter (um)", value=11, min=1, max=200, step=1)
		self.most = SpinBox(label="cells, all views together", value=100, min=10, max=5000, step=50)
		self.df = FloatSpinBox(label="dilution factor (df)", value=1, min=1, max=10000, step=1)
		self.text = Label(value="Focus on the hemocytometer grid, then 1.")
		self.buttons = {}
		for name, action in (("1. Read scale from grid", self.read_scale), ("2. Capture this view", self.capture),
							 ("3. Measure cell sizes", self.measure), ("or: Count cells (fast)", self.count),
							 ("Live", self.back_to_live), ("Clear", self.clear), ("Save", self.save_all)):
			self.buttons[name] = PushButton(text=name)
			self.buttons[name].changed.connect(action)

		read, capture, measure, count, *small = self.buttons.values()
		row = Container(widgets=small, layout="horizontal", labels=False)
		self.box = Container(widgets=[self.sample, self.experiment, self.width, read, capture, self.cell_um, self.most, measure,
									  self.df, count, row, self.text])
		self.figure = Figure(figsize=(3, 4), layout="constrained")
		self.canvas = FigureCanvasQTAgg(self.figure)
		self.canvas.setMinimumHeight(380)
		self.box.native.layout().addWidget(self.canvas)
		self.viewer.window.add_dock_widget(self.box, area="right", name="cell size")
		self.show_experiment()
		self._on_close = _OnClose(_stop_cellpose)
		self.viewer.window._qt_window.installEventFilter(self._on_close)

	def toggle_experiment(self):
		"""Start an experiment named after the sample, or close the open one and send it to
		the file server. Everything saved while it is open goes in its folder."""
		from expframework.experiment import Experiment
		from expframework.expsync import ExpSync
		if Experiment.current:
			exp = Experiment.current
			exp.close()
			self.text.value = f"Experiment {exp.eid} closed."
			if ExpSync.active:                        # a file server is set up in the config
				self._run(lambda: send(exp), self._show_text, self.text.value + "\nCopying it to the file server...")
		else:
			exp = Experiment.Construct(["cell", "size", *self.sample.value.replace(".", "_").split()])
			exp.params.update(sample=self.sample.value, protocol="cell size distribution")
			exp.logs["attribs"] = exp.attribs           # in experiment.yaml from now on, not only at close()
			exp.__save__()
			self.text.value = f"Experiment {exp.eid} open.\nResults are saved in its folder."
			if self.unsaved:
				self.text.value += "\nPress Save to keep the results made before."
		self.show_experiment()

	def _show_text(self, text):
		self.text.value = text

	def show_experiment(self):
		from expframework.experiment import Experiment
		self.experiment.text = "Close experiment" if Experiment.current else "New experiment"

	def _save(self, save, *args):
		"""Save a result with save(*args), in the background; without an experiment keep it
		for the Save button and warn."""
		self.unsaved.append(lambda: save(*args))
		self.save_all()

	def save_all(self):
		from expframework.experiment import Experiment
		from gui.napari_live import warn_no_experiment
		before = self.text.value
		if not self.unsaved:
			self.text.value = before + "\nNothing left to save."
		elif not Experiment.current:
			warn_no_experiment()
			self.text.value = before + "\n" + NO_EXPERIMENT
		else:
			def save():
				while self.unsaved:
					self.unsaved[0]()
					self.unsaved.pop(0)
				return before + "\nSaved, with figures in analysis/."
			self._run(save, self._show_text, before + "\nSaving...")

	def _run(self, analyse, show, message, progress=None):
		"""analyse() in a thread, then show(its result); errors go to the text line.
		If it is a generator, progress() gets what it yields. Nothing is shown if the
		window was closed in the meantime. The live view slows down for the short jobs
		(those without progress): drawing it takes most of a Pi's processor."""
		from superqt.utils import thread_worker

		def done(result):
			if not self.live.closed:
				show(result)
		def finished():
			if self.live.closed or self.worker is not worker:      # the next job has begun
				return
			self.live.max_fps = self.fps
			for b in (*self.buttons.values(), self.experiment):
				b.enabled = True
		def failed(error):
			if not self.live.closed:
				self.text.value = str(error)
		for b in (*self.buttons.values(), self.experiment):
			b.enabled = False
		self.text.value = message
		self.live.max_fps = self.fps if progress else min(2, self.fps)
		self.worker = worker = thread_worker(analyse)()
		worker.returned.connect(done)
		if progress:
			worker.yielded.connect(lambda update: self.live.closed or progress(*update))
		worker.errored.connect(failed)
		worker.finished.connect(finished)
		worker.start()

	def _frame(self):
		"""A grey copy of the live picture as it is now."""
		return grey(np.array(self.live.layer.data))

	def read_scale(self):
		frame = self._frame()

		def analyse():
			sensor = self.live.cam.sensor_width_um() if hasattr(self.live.cam, "sensor_width_um") else None
			return read_grid(frame), sensor

		def show(result):
			from gui import cell_plots
			grid, sensor = result
			width = grid["um_px"] * frame.shape[1]
			self.width.value = round(width, 1)
			self.text.value = f"{grid['um_px']:.2f} um per pixel"
			if sensor:
				self.text.value += f", {nearest_objective(sensor / width)}x objective ({sensor / width:.1f}x)"
			self.figure.clear()
			cell_plots.draw_grid(self.figure.add_subplot(), frame, grid)
			self.canvas.draw_idle()
			self._save(save_grid, frame, grid, sensor)
		self._run(analyse, show, "Reading the grid...")

	def capture(self):
		"""Add the live picture to the views. It replaces those that show the same cells."""
		if not self.width.value:
			self.text.value = "Read the scale first, or type the field width."
			return
		view = self.live.cam.colour()
		um_px, cell_um = self.width.value / view.shape[1], self.cell_um.value
		if self.views_done:                    # measured or counted already: this starts a new set
			self.views, self.cells_in, self.views_done = [], [], False

		def analyse():
			cells = [c for c in find_spots(grey(view), um_px, cell_um) if not c["why"]]
			return cells, [n for n, before in enumerate(self.cells_in) if same_place(cells, before, view.shape[:2])]

		def show(result):
			cells, same = result
			self.views = [v for n, v in enumerate(self.views) if n not in same] + [view]
			self.cells_in = [c for n, c in enumerate(self.cells_in) if n not in same] + [cells]
			self.text.value = f"Same cells as in view {' and '.join(str(n + 1) for n in same)}: replaced it.\n" if same else ""
			self.text.value += f"{len(self.views)} view{'s' * (len(self.views) > 1)} captured. Move on, or measure."
		self._run(analyse, show, "Capturing...")

	def measure(self):
		"""Measure the cells in all captured views, or in the present one if there are none."""
		from napari.utils.colormaps import DirectLabelColormap
		if not self.width.value:
			self.text.value = "Read the scale first, or type the field width."
			return
		pictures = np.array(self.views or [self.live.cam.colour()])
		views = grey(pictures)
		self.views_done = True
		um_px, cell_um, most = self.width.value / views.shape[2], self.cell_um.value, self.most.value
		self._remove_layers()
		self.viewer.add_image(pictures, name="views", rgb=pictures.shape[-1] == 3)     # a slider goes through them
		yellow = {None: "yellow", 0: "transparent"}
		outlines = self.viewer.add_labels(np.zeros(views.shape, np.int32), name="cells", colormap=DirectLabelColormap(color_dict=yellow), opacity=1)
		outlines.contour = 2
		self.viewer.dims.set_current_step(0, 0)

		def analyse():
			cells = []
			for labels, cells, done, total in outline_cells(views, um_px, most, cell_um):
				yield labels, len(cells), done, total
			return cells

		def progress(labels, found, done, total):
			self.text.value = f"Cellpose: {done} of {total} spots, {found} outlined"
			if done % 5 == 0 or done == total:
				outlines.data = labels

		def show(cells):
			from gui import cell_plots
			good, left_out = sort_out(cells, cell_um)
			outlines.colormap = DirectLabelColormap(color_dict={**yellow, **{label: "red" for label in left_out}})
			self.text.value = describe(good, left_out)
			self.figure.clear()
			if len(good) > 1:
				area, radius = self.figure.subplots(2, 1)
				cell_plots.area_plot(area, good, size_filter(cell_um))
				cell_plots.radius_plot(radius, good, size_filter(cell_um), smooth=True)
			self.canvas.draw_idle()
			self._save(save_sizes, pictures, cells, self.width.value, cell_um, most, self.sample.value)

		self._run(analyse, show, "Starting Cellpose...", progress)
		self.buttons["Live"].enabled = True      # it goes on under the live view

	def count(self):
		"""Count the cells in all captured views, or in the present one if there are none."""
		if not self.width.value:
			self.text.value = "Read the scale first, or type the field width."
			return
		pictures = np.array(self.views or [self.live.cam.colour()])
		views = grey(pictures)
		self.views_done = True
		um_px, cell_um, df = self.width.value / views.shape[2], self.cell_um.value, self.df.value

		def show(result):
			self._remove_layers()
			self.viewer.add_image(pictures, name="views", rgb=pictures.shape[-1] == 3)     # a slider goes through them
			square = self.viewer.add_labels(np.array(result["squares"], np.uint8), name="square", opacity=1)
			square.contour = 3
			inside = [s for s in result["spots"] if s["why"] != "outside"]
			for name, spots, colour in (("left out", [s for s in inside if s["why"]], "red"), ("cells", [s for s in inside if not s["why"]], "yellow")):
				self.viewer.add_points(np.array([(s["view"], s["y"], s["x"]) for s in spots]).reshape(-1, 3), name=name,
									   size=2 * cell_um / um_px, face_color="transparent", border_color=colour)
			self.viewer.dims.set_current_step(0, 0)
			self.text.value = describe_count(result)
			self.figure.clear()
			ax = self.figure.add_subplot()
			ax.bar([str(v) for v, area in enumerate(result["visible"], 1) if area], result["counts"], color="#5ec9b3")
			ax.set(xlabel="view", ylabel="cells per 1 mm\u00b2 square")
			self.canvas.draw_idle()
			self._save(save_count, pictures, result, self.sample.value)
		self._run(lambda: count_cells(views, um_px, cell_um, df), show, "Counting...")

	def back_to_live(self):
		"""Hide the captured views; the eye icons in the layer list bring them back."""
		for name in ("views", "square", "left out", "cells"):
			if name in self.viewer.layers:
				self.viewer.layers[name].visible = False

	def _remove_layers(self):
		for name in ("views", "square", "left out", "cells"):
			if name in self.viewer.layers:
				self.viewer.layers.remove(name)

	def clear(self):
		self.views, self.cells_in, self.views_done, self.unsaved = [], [], False, []
		self._remove_layers()
		self.figure.clear()
		self.canvas.draw_idle()
		self.text.value = "Cleared. The scale is kept."


def add_panel(live):
	return CellSizePanel(live)


if __name__ == "__main__":
	_outline_share(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))
