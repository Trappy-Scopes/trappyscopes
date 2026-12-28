"""
Plots of livetrack.py: cells, tracks and drift. They take plain arrays and dicts, so they can also be
drawn again from saved data.

The figures are made without pyplot. Checkpoints plot from the scheduler's thread, and pyplot has one
"current figure" for all threads, so two plots made at the same time could end up in each other.

AI generated (Claude, Anthropic), 2026-12.
"""

import numpy as np
from matplotlib.collections import LineCollection
from matplotlib.figure import Figure
from matplotlib.patches import Circle, Patch

INK, INK2, GRID = "#191919", "#666666", "#e7e7e7"
BLUE, ORANGE = "#257de0", "#f47230"
FAST_FAINT, SLOW_DARK, OTHER = "#008a17", "#dc3c3d", "#c2c2c2"


def _style(ax):
	ax.spines[["top", "right"]].set_visible(False)
	ax.spines[["left", "bottom"]].set_color("#c2c2c2")
	ax.tick_params(colors=INK2)
	ax.grid(color=GRID, linewidth=0.8)
	ax.set_axisbelow(True)


def cells_plot(patches, centres, fits, speeds, um_per_pix, no_cells=None):
	"""One small image per cell: number and speed above; size and integrated contrast (IC) below. Circle:
	6 um radius, where IC is summed. The other numbers are in cells.csv.
	The page grows with the number of cells; with many cells the images are smaller and cropped closer.
	patches: {particle: 2D image}, centres: {particle: (x, y) of the cell in its image}"""
	n = len(fits)
	ncols = min(n, max(5, int(np.ceil(np.sqrt(1.6 * n)))))
	nrows = max(1, int(np.ceil(n / max(ncols, 1))))
	side = float(np.clip(15 / max(ncols, 1), 1.35, 2.2))        ## inches per image
	font = 8 if side < 1.7 else 10
	half = 16 if n > 35 else 25                                  ## px shown around the cell

	head, foot, gap, text = 0.5, 0.45, 0.12, 2.9 * font / 72     ## inches; text: the two lines of a cell
	width, height = max(ncols * (side + gap) + gap, 5), head + nrows * (side + text + gap) + foot
	left = (width - ncols * (side + gap) + gap) / 2
	fig = Figure(figsize=(width, height), dpi=120)
	for i, (pid, fit) in enumerate(fits.items()):
		row, col = divmod(i, ncols)
		bottom = height - head - (row + 1) * (side + text + gap) + gap + text / 2
		ax = fig.add_axes([(left + col * (side + gap)) / width, bottom / height, side / width, side / height])
		ax.set_xticks([]); ax.set_yticks([])
		if pid in patches:
			x, y = centres[pid]
			ax.imshow(patches[pid], cmap="gray")
			ax.add_patch(Circle((x, y), 6 / um_per_pix, color="cyan", fill=False, linewidth=0.9))
			ax.set(xlim=(25 - half - 0.5, 25 + half - 0.5), ylim=(25 + half - 0.5, 25 - half - 0.5))

		color, thick = OTHER, 0.8
		if speeds[pid] > 80 and fit["contrast"] < 0.95:
			color, thick = FAST_FAINT, 2.5
		if speeds[pid] < 80 and fit["contrast"] >= 0.95:
			color, thick = SLOW_DARK, 2.5
		ax.spines[:].set(color=color, linewidth=thick)
		ax.set_title(f"{pid}:  {speeds[pid]:.0f} µm/s", fontsize=font, color=INK, pad=5)
		ax.set_xlabel(f"{fit['sigma_um']:.1f} µm,  IC {fit['integrated_contrast']:.1f}", fontsize=font, color=INK2, labelpad=3)

	total = n if no_cells is None else no_cells
	title = f"{total} cell" + ("" if total == 1 else "s")
	if no_cells is not None and no_cells > n:
		title += f" ({no_cells - n} without a size fit)"
	fig.text(0.5, 1 - 0.25 / height, title, ha="center", va="center", color=INK, fontsize=13)
	fig.legend(handles=[Patch(facecolor="none", edgecolor=FAST_FAINT, linewidth=2, label="fast, low contrast"),
						Patch(facecolor="none", edgecolor=SLOW_DARK, linewidth=2, label="slow, high contrast")],
			   loc="lower center", ncols=2, frameon=False, fontsize=9)
	return fig


def outside_trap(trajs, trap):
	"""Numbers of the tracks that lie outside the trap wall for more than half of their frames."""
	dx, dy = trajs["x"] - trap.xc, trajs["y"] - trap.yc
	beyond = np.hypot(dx, dy) - trap.wall_radius_at(np.arctan2(dy, dx)) - trap.wall_halfwidth
	median = beyond.groupby(trajs["particle"]).median()
	return [int(pid) for pid in median.index[median > 0]]


def tracks_plot(trajs, image, no_cells, trap=None, outside=()):
	"""Tracks over the first frame, with the trap wall. With no cells, the frame alone.
	outside: tracks outside the trap, marked with a red circle."""
	import trackpy as tp
	fig = Figure(figsize=(10, 10))
	ax = fig.subplots()
	if no_cells:
		tp.plot_traj(trajs, superimpose=image, ax=ax, label=True)
	else:
		ax.imshow(image, cmap="gray")
	if trap is not None:
		th = np.linspace(0, 2 * np.pi, len(trap.wall_profile) + 1)
		r = trap.wall_radius_at(th)
		ax.plot(trap.xc + r * np.cos(th), trap.yc + r * np.sin(th), "--", color=BLUE, linewidth=0.8)
	for pid in outside:
		track = trajs[trajs["particle"] == pid]
		ax.plot(track["x"].mean(), track["y"].mean(), "o", markersize=34, markerfacecolor="none",
				markeredgecolor=SLOW_DARK, markeredgewidth=2)
	ax.set_title((f"Detected tracks: {no_cells}" if no_cells else "No cells found")
				 + (f", {len(outside)} outside the trap (red)" if outside else ""))
	return fig


def drift_plot(shifts, fps, um_per_pix=None, used=None):
	"""Movement of the sample: against time, and as a path in the image. shifts: (n, 2) of dy, dx in px.
	used: number of frames in which the cells are tracked."""
	t = np.arange(len(shifts)) / fps
	dy, dx = np.asarray(shifts).T
	size = np.hypot(dx, dy)

	fig = Figure(figsize=(14, 5.5), layout="constrained")
	ax, path = fig.subplots(1, 2, width_ratios=[1.7, 1])
	if used and used < len(shifts):
		ax.axvspan(0, used / fps, color="#f2f2f2", zorder=0, label="tracked")
	ax.plot(t, dx, color=BLUE, linewidth=1.8, label="x")
	ax.plot(t, dy, color=ORANGE, linewidth=1.8, label="y")
	ax.set(xlabel="time (s)", ylabel="drift (px)", xlim=(0, max(t[-1], 1 / fps)))
	reach = max(1.0, 1.1 * size.max())       ## a still sample must not look like a moving one
	ax.set_ylim(-reach, reach)
	ax.legend(frameon=False, ncols=3, loc="upper right")
	_style(ax)

	points = np.c_[dx, dy]
	line = LineCollection(np.stack([points[:-1], points[1:]], axis=1), array=t[:-1], cmap="Blues", linewidth=1.5)
	line.set_clim(-0.6 * max(t[-1], 1e-9), t[-1])           ## start at a blue that is visible on white
	path.add_collection(line)
	path.plot(*points[0], "o", color=INK, markersize=8, label="start")
	path.plot(*points[-1], "s", color=ORANGE, markersize=8, label="end")
	path.set(xlim=(-reach, reach), ylim=(reach, -reach), aspect="equal",
			 xlabel="x (px)", ylabel="y (px)")
	path.legend(frameon=False, loc="upper right")
	_style(path)

	largest = f"{size.max():.1f} px" + (f" ({size.max() * um_per_pix:.0f} µm)" if um_per_pix else "")
	fig.suptitle(f"Sample drift: at most {largest}", color=INK, fontsize=13)
	return fig
