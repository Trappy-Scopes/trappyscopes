"""
The figures of the cell size panel, one per step of the workflow, with the maths
written on them. Each function draws on a matplotlib Figure; gui/cell_size.py saves
them in the "analysis" folder of the open experiment.

	grid_figure     1. the scale: grid lines, fit, field width, magnification
	steps_figure    2. where cells may be, what Cellpose gets, what is kept
	sizes_figure    3. the size distribution
	cells_figure    4. every measured cell with its outline
	count_figure    the fast count and the cell density

AI Generated (Claude, Anthropic), 2026-12-27.
"""
import numpy as np

LINE, KEPT, LEFT_OUT, CROP = "#ff2d95", "#ffd400", "#ff5a4f", "#00d0ff"
BARS, MODE, SPREAD, FILTERED = "#a9dfd3", "#1f9e89", "#c2410c", "#d9d9d9"


def show(ax, img, title=""):
	ax.imshow(img, cmap="gray", vmin=60, vmax=255)
	ax.set_title(title, loc="left", fontsize=10)
	ax.set_xticks([])
	ax.set_yticks([])
	ax.autoscale(False)              # marks at the edge must not add a margin


def draw_grid(ax, img, grid, title=""):
	"""The picture with the fitted lines (multiples of 50 um) on it."""
	show(ax, img, title)
	height, width = img.shape
	middle_x, middle_y = (width - 1) / 2, (height - 1) / 2
	cos, sin = np.cos(np.radians(grid["tilt"])), np.sin(np.radians(grid["tilt"]))
	along = np.array([-0.5, 1.5]) * max(width, height)
	for down, axis in enumerate(grid["axes"]):
		for position in axis["start"] + axis["slope"] * axis["steps"]:
			across = np.full(2, position)
			x, y = (along, across) if down else (across, along)
			x, y = x - middle_x, y - middle_y                  # turn back by the tilt
			ax.plot(middle_x + cos * x - sin * y, middle_y + sin * x + cos * y, color=LINE, lw=1)
	ax.set_xlim(0, width)
	ax.set_ylim(height, 0)


def grid_figure(figure, img, grid, sensor_um=None):
	figure.set_size_inches(15, 9)
	(picture, profile), (fit, words) = figure.subplots(2, 2, width_ratios=(1.2, 1))
	draw_grid(picture, img, grid, "Fitted lines on the picture")

	best = max(grid["axes"], key=lambda axis: axis["steps"][-1])
	profile.plot(best["profile"], color="#444444", lw=0.8)
	profile.plot(best["peaks"], best["profile"][best["peaks"]], "o", color=LINE, ms=4)
	profile.set(xlabel="position (pixels)", ylabel="mean brightness", title=f"Mean of all {best['name']}: each peak is a line")

	for axis, mark in zip(grid["axes"], "os"):
		fit.plot(axis["steps"] * 50, axis["lines"], mark, mfc="none", color=LINE if axis is best else "#444444",
				 label=f"{axis['name']}: {axis['slope'] / 50:.4f} pixels per um")
		fit.plot(axis["steps"] * 50, axis["start"] + axis["slope"] * axis["steps"], color="#999999", lw=0.8)
	fit.set(xlabel="distance on the grid (um)", ylabel="line position (pixels)", title="Line position against known distance")
	fit.legend()

	um_px, width = grid["um_px"], img.shape[1]
	miss = np.concatenate([(a["start"] + a["slope"] * a["steps"] - a["lines"]) * um_px for a in grid["axes"]])
	text = (f"1. Turn the picture by its tilt: {grid['tilt']:.2f} degrees\n\n"
			f"2. Gaps between lines (pixels): {', '.join(f'{size:.1f}' for size in grid['gaps'])}\n"
			f"    Their ratios tell which are 50 um and which 250 um\n\n"
			f"3. Fit   position = start + b x distance\n"
			f"    b = {best['slope'] / 50:.4f} pixels per um    ({best['name']}, the longest run)\n\n"
			f"4. Scale = 1 / b = {um_px:.4f} um per pixel\n\n"
			f"5. Field width = {width} pixels x {um_px:.4f} = {width * um_px:.1f} um\n\n")
	if sensor_um:
		text += (f"6. Magnification = width on the sensor / field width\n"
				 f"    = {sensor_um:.0f} um / {width * um_px:.1f} um = {sensor_um / (width * um_px):.2f}x\n\n")
	text += f"Lines miss the fit by {np.sqrt((miss**2).mean()):.2f} um (rms), at most {np.abs(miss).max():.2f} um"
	words.axis("off")
	words.text(0, 1, text, va="top", fontsize=11)


def steps_figure(figure, views, searches, cells, left_out, crop_px, most):
	"""searches: what the quick search found in each view, (sharp cells, blurred ones)."""
	from matplotlib.patches import Rectangle
	figure.set_size_inches(15, 5 * len(views) * views[0].shape[0] / views[0].shape[1] + 0.5)
	crops = sum(len(spots) for spots, skipped in searches)
	if crops > most:
		figure.suptitle(f"Cellpose got {most} of the {crops} crops, picked at random", fontsize=11, x=0.01, ha="left")
	for v, (row, (spots, skipped)) in enumerate(zip(figure.subplots(len(views), 3, squeeze=False), searches)):
		mine = [c for c in cells if c["view"] == v]
		good = [c for c in mine if c["label"] not in left_out]
		bad = [c for c in mine if c["label"] in left_out]
		show(row[0], views[v], f"View {v + 1}.  1. Quick search: {len(spots) + len(skipped)} dark spots")
		show(row[1], views[v], f"2. {len(spots)} crops for Cellpose, {len(skipped)} blurred ones skipped")
		show(row[2], views[v], f"3. {len(good)} good cells, {len(bad)} left out")
		for c in (*spots, *skipped):
			row[0].plot(c["x"], c["y"], "o", mfc="none", color=KEPT, ms=7)
		for c in spots:
			row[1].add_patch(Rectangle((c["x"] - crop_px / 2, c["y"] - crop_px / 2), crop_px, crop_px, fill=False, ec=CROP))
		for c in skipped:
			row[1].plot(c["x"], c["y"], "x", color=LEFT_OUT, ms=6)
		for c in good:
			row[2].plot(c["x"], c["y"], "o", mfc="none", color=KEPT, ms=8)
		for c in bad:
			row[2].plot(c["x"], c["y"], "x", color=LEFT_OUT, ms=6)
			row[2].annotate(left_out[c["label"]], (c["x"], c["y"]), (6, 0), textcoords="offset points", color=LEFT_OUT, fontsize=7, annotation_clip=True, clip_on=True)


def distribution(ax, values, limits, label, unit, smooth=False):
	"""
	Histogram of the values, or their kernel density if smooth, with the mean, the mode
	and the spread (standard deviation). limits: what the size filter lets through; the
	axis starts at 0, so the lower limit is on the plot.
	"""
	from scipy.stats import gaussian_kde
	mean, sd, (low, high) = values.mean(), values.std(ddof=1), limits
	if smooth:
		x = np.linspace(max(mean - 5 * sd, 0), mean + 5 * sd, 500)
		density = gaussian_kde(values)(x)
		top, mode = density.max(), x[density.argmax()]
		ax.fill_between(x, density, color=BARS)
		ax.plot(x, density, color=MODE, lw=1.5)
		ax.plot([mode, mode], [0, top], color=MODE, lw=2, label=f"mode {mode:.3g} {unit}")
		ax.set_ylabel(f"kernel density (per {unit})")
	else:
		counts, edges = np.histogram(values, bins="auto")
		top, highest = counts.max(), counts.argmax()
		bars = ax.bar(edges[:-1], counts, np.diff(edges), align="edge", color=BARS, edgecolor="white", lw=0.8)
		bars[highest].set(facecolor=MODE, label=f"mode {edges[highest:highest + 2].mean():.3g} {unit}")
		ax.set_ylabel("cells")
	ax.plot([mean, mean], [0, 1.11 * top], "--", color="#222222", lw=1.3, label=f"mean {mean:.3g} {unit}")
	ax.plot([mean - sd, mean + sd], [1.06 * top] * 2, color=SPREAD, lw=2.5, label=f"spread \u00b1 {sd:.2g} {unit} ({sd / mean:.0%})")

	right = 1.25 * values.max()
	ax.axvspan(0, low, color=FILTERED, lw=0, zorder=0)
	ax.text(low, 1.19 * top, f" size filter: from {low:.3g}", fontsize=7, color="#666666")
	ax.text(right, 1.19 * top, f"to {high:.3g} {unit} \u2192", fontsize=7, color="#666666", ha="right")
	ax.set(xlim=(0, right), ylim=(0, 1.27 * top), xlabel=label, title=f"n = {len(values)} cells")
	ax.spines[["top", "right"]].set_visible(False)
	ax.legend(loc="upper center", bbox_to_anchor=(0.5, 0), borderaxespad=4.5, frameon=False, fontsize=8)     # below the axis label


def area_plot(ax, cells, filter_um):
	"""filter_um: smallest and largest diameter that the size filter lets through."""
	distribution(ax, np.array([c["area"] for c in cells]), np.pi / 4 * np.square(filter_um), "cell area, fitted ellipse (\u00b5m\u00b2)", "\u00b5m\u00b2")


def radius_plot(ax, cells, filter_um, smooth=False):
	"""The radius is half the shorter axis; the filter's is that of a circle with the same area."""
	distribution(ax, np.array([c["width"] / 2 for c in cells]), np.divide(filter_um, 2), "cell radius (\u00b5m)", "\u00b5m", smooth)


def sizes_figure(figure, cells, filter_um):
	figure.set_size_inches(13, 4.6)
	area, radius, smooth = figure.subplots(1, 3)
	area_plot(area, cells, filter_um)
	radius_plot(radius, cells, filter_um)
	radius_plot(smooth, cells, filter_um, smooth=True)


def cells_figure(figure, pictures, cells, um_px, columns=11):
	"""Each cell cut out of its picture, the smallest first, with its radius, the outline
	from Cellpose and the ellipse fitted to it."""
	from matplotlib.patches import Ellipse
	cells = sorted(cells, key=lambda c: c["width"])
	reach = round(0.8 * max(c["length"] for c in cells) / um_px)       # pixels around the middle of a cell
	tile, rows = 2 * reach + 2, -(-len(cells) // columns)               # one pixel stays white between them
	pictures = np.asarray(pictures)
	framed = np.pad(pictures, ((0, 0), (reach, reach), (reach, reach)) + ((0, 0),) * (pictures.ndim - 3), mode="edge")
	sheet = np.full((rows * tile, columns * tile, *pictures.shape[3:]), 255, np.uint8)

	figure.set_size_inches(15, 15 * rows / columns + 0.5)
	ax = figure.add_subplot()
	for number, c in enumerate(cells):
		top, left = np.array(divmod(number, columns)) * tile
		sheet[top:top + tile - 1, left:left + tile - 1] = framed[c["view"], c["y"]:c["y"] + tile - 1, c["x"]:c["x"] + tile - 1]
		middle = np.array([top, left]) + reach
		outline, centre = middle + c["outline"] / um_px, middle + c["centre"] / um_px
		ax.plot(outline[:, 1], outline[:, 0], color=CROP, lw=0.6)
		ax.add_patch(Ellipse(centre[::-1], c["width"] / um_px, c["length"] / um_px, angle=-np.degrees(c["turn"]), fill=False, ec=LINE, lw=0.6, ls="--"))
		ax.text(left + 0.5, top + 0.5, f"{c['width'] / 2:.1f}", va="top", fontsize=8, color="white", bbox=dict(fc="black", alpha=0.45, lw=0, pad=1))
	show(ax, sheet, f"The {len(cells)} measured cells and their radius (\u00b5m).  Blue: Cellpose outline.  Pink, dashed: fitted ellipse")
	ax.images[0].set_interpolation("bicubic")
	ax.axis("off")


def count_figure(figure, views, result):
	"""result: what cell_size.count_cells() returns."""
	r = result
	columns = min(len(views), 2)
	rows = -(-len(views) // columns)
	figure.set_size_inches(15, 15 / columns * rows * views[0].shape[0] / views[0].shape[1] + 1.2)
	pictures = figure.subplots(rows, columns, squeeze=False).ravel()
	for ax in pictures[len(views):]:
		ax.axis("off")
	for v, (ax, view) in enumerate(zip(pictures, views)):
		seen, visible = r["seen"][v], r["visible"][v]
		show(ax, view, f"View {v + 1}: {seen} cells / {visible:.3f} mm\u00b2 visible = {seen / visible:.0f} per square" if visible
			 else f"View {v + 1}: no grid square found, not used")
		if visible:
			ax.contour(r["squares"][v], [0.5], colors=LINE, linewidths=2)
		for s in r["spots"]:
			if s["view"] == v and s["why"] != "outside":
				ax.plot(s["x"], s["y"], "x" if s["why"] else "o", mfc="none", color=LEFT_OUT if s["why"] else KEPT, ms=6)
				if s["why"]:
					ax.annotate(s["why"], (s["x"], s["y"]), (5, 0), textcoords="offset points", color=LEFT_OUT, fontsize=6, annotation_clip=True, clip_on=True)
	figure.suptitle(fontsize=11, x=0.01, ha="left", t=(
		f"Cells in the 1 mm\u00b2 corner square (pink), corrected for the part outside the picture:  count = seen / visible area\n"
		f"counts {', '.join(f'{n:.0f}' for n in r['counts'])}: mean {np.mean(r['counts']):.0f} per square of 1 mm\u00b2 x 0.1 mm = 0.1 \u00b5L\n"
		f"density = mean x 10000 x dilution {r['df']:g} = {r['density']:.2e} cells per mL \u00b1 {r['error']:.0%} (from the differences between views, or 1 / sqrt(cells) if larger)"))
