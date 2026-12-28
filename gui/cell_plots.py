"""
The figures of the cell size panel, one per step of the workflow, with the maths
written on them. Each function draws on a matplotlib Figure; gui/cell_size.py saves
them in the "analysis" folder of the open experiment.

	grid_figure     1. the scale: grid lines, fit, field width, magnification
	steps_figure    2. where cells may be, what Cellpose gets, what is kept
	sizes_figure    3. the size distribution
	count_figure    the fast count and the cell density

AI Generated (Claude, Anthropic), 2026-12-27.
"""
import numpy as np

LINE, KEPT, LEFT_OUT, CROP = "#ff2d95", "#ffd400", "#ff5a4f", "#00d0ff"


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


def histograms(axes, cells):
	for ax, values, label in zip(axes, ([c["area"] for c in cells], [c["width"] / 2 for c in cells]),
								 ("cell area (um\u00b2)", "cell radius (um), half the shorter axis")):
		ax.hist(values, bins="auto", color="#5ec9b3")
		ax.set_xlabel(label)
		ax.set_ylabel("cells")


def sizes_figure(figure, cells, summary, left_out, field_um, um_px):
	figure.set_size_inches(15, 5)
	area, radius, words = figure.subplots(1, 3)
	histograms((area, radius), cells)
	s = summary
	reasons = list(left_out.values())
	words.axis("off")
	words.text(0, 1, va="top", fontsize=11, s=(
		f"Scale: {field_um:.1f} um field = {um_px:.4f} um per pixel\n\n"
		f"Each outline gets an ellipse with length L and width W\n"
		f"    area = pi / 4 x L x W        radius = W / 2\n\n"
		f"n = {s['n']} cells        left out: " + (", ".join(f"{reasons.count(r)} {r}" for r in dict.fromkeys(reasons)) or "none") + "\n\n"
		f"mean radius = {s['mean_radius']:.2f} um  (standard error {s['sem']:.2f} um = sd / sqrt(n))\n\n"
		f"spread = sd / mean = {s['polydispersity']:.1%}    (narrow: below 15 %)\n\n"
		f"peaks in the distribution: {s['peaks'] if s['peaks'] is not None else 'needs 50 cells or more'}"))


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
