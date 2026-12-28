# +----------------------------------------------------------------------------+
# |                                                                            |
# |       .-"""""""-.             ___                                          |
# |     .'           '.       _,~"                                             |
# |    /          .##.  \   ,~"                                                |
# |   |           '##'  |~"                                                    |
# |    \                /~,                                                    |
# |     '.            .'   "~,_                                                |
# |       '-........-'        "~,__                                            |
# |                                                                            |
# | Author    : Yatharth Bhasin (yatharth1997+ts@gmail.com)                    |
# | Date      : June 2026                                                      |
# | Copyright (c) 2026 Yatharth Bhasin                                         |
# | License-Identifier: MIT                                                    |
# +----------------------------------------------------------------------------+

__description__ = \
"""Script to track and segment moving cells on the fly.
Functions Added
---------------
`add_cell_object()`
`record_short_video(filename, time_s=10)`
`track_sample(filename="sample_video.mjpeg", fps=25, 
			 time_s=3, no_processes=4, minmass=0.2,
			  pix_size_um=3.1, stub_size_s=2)`
`view_cells()` : Use fim to open saved tracks.
`start_trapping()` : mark when trapping begins.
`init_count()` : count the cells after trapping, before the pumps are connected.
Complete workflow
-----------------

Use `see_cells(filename="sample_video.mjpeg", fps=25, time_s=3, 
			   no_processes=4, minmass=0.2, pix_size_um=3.1, 
			   stub_size_s=2)`

+ Add cell object --> Record Video --> Track and Segment --> Open Plots"""



def __installer__():
	"""
	Installation path for the specific libraries: trackpy. Does not include scikit-image.
	For Raspberry Pi OS!
	Call at your own risk (--break-system-packages)!
	"""
	import os
	for lib in ["trackpy", "numba"]:
		os.system(f"sudo pip install {lib} --break-system-packages")




import numpy as np
import errno
import os

import threading
import trackpy as tp
#tp.enable_numba()
import pandas as pd
import schedule


from skimage import measure
from skimage.filters import threshold_otsu
from skimage.filters import threshold_local

from rich.pretty import Pretty
from rich.panel import Panel

## Trappy-Scopes Imports
from hive.physical import PhysicalObject
from core.utilities.mjpegframes import MjpegFrames
from scripts.alignmenttools.trapfit import detect_trap
from scripts.celltracking import driftcorrect, trackplots

global __live_cell_save__path__
__live_cell_save__path__ = "."        ## folder of the latest tracking, for view_cells()

## Checkpoints run in the scheduler's thread: one recording and tracking at a time.
__live_cell_lock__ = threading.RLock()

def add_cell_object():
	"""Add a cell object to the ScopeAssembly."""
	global scope
	cell = PhysicalObject("cell", no_cells=0, tracks=None, speeds={}, sizes={}, gauss_fits={})
	scope.add_device("cell", cell)
	print("Added cell(s) object:", scope.cell)



def record_short_video(filename, time_s=10, beacon=False):
	"""Record a short video to capture moving cells. beacon: keep the beacon on while recording."""
	global exp, scope

	if exp is None:
		raise Exception("No experiment is open.")
	if not exp.active:
		raise Exception("No experiment is open.")

	scope.cam.close()

	### Capture
	try:
		scope.cam.open()
		scope.cam.configure()
		if beacon:
			scope.beacon.on()
		scope.cam.read("vid_mjpeg_tpts", 
					   filename,
					   tsec=time_s, 
					 	show_preview=False,
						quality=100)
		scope.cam.close()
	except Exception as e:
		scope.cam.close()
		exp.note(f"Camera failed to capture video for live tracks")
		print(e)
		raise          ## else an older video, if there is one, would be tracked instead
	finally:
		if beacon:
			scope.beacon.off()
		scope.cam.close()
		scope.cam.open()
		scope.cam.configure()
		print("Camera open for previews.")


	## TOTO Should open the camera maybe?

def track_sample(filename="sample_video.mjpeg", fps=25, time_s=3, no_processes=4, minmass=0.1,
				 pix_size_um=3.1, stub_size_s=2, save_dir=None):
	"""Function to track and segment moving cells.
	   If the file is not found, it uses a fixed local path on `MDEv` to test the script. It will fail on other systems.
	   A longer video will be used to calculate the backgrounds, if passed.

	   Frames are read straight from the .mjpeg. The drift of the sample (bench shaking) is measured on every
	   frame and taken out of the background and of the positions: x, y are drift-corrected, x_raw, y_raw are
	   the positions in the image. The drift is saved as drift.csv and drift.png.

	   save_dir: folder for the plots and tables; default: the folder of the latest see_cells().
	""" 
	save_dir = __live_cell_save__path__ if save_dir is None else save_dir
	## For testing only
	if not os.path.exists(filename):
		filename = "/Users/byatharth/Downloads/55f3930aa3_2026_04_09__12_25_48__1775733948587604583__split_0_10sec.mjpeg"

	## AI generated (Claude), 2026-12: indexed MJPEG instead of an .avi copy, and drift correction.
	video = MjpegFrames(filename)
	print("Frames in video:", len(video))
	frames = [video[i] for i in range(min(fps * time_s, len(video)))]     ## the frames that are tracked

	normal = driftcorrect.normal_light(video)
	ref = int(np.argmax(normal))                  ## first normally lit frame
	try:
		trap = detect_trap(video[ref])
	except Exception as e:
		trap = None
		print(f"[Trap fit failed: {type(e).__name__}: {e}] Drift is measured from the whole frame.")

	shifts = exp.track("Drift correction", driftcorrect.measure_drift, video, trap, ref, description="Measuring the sample drift on every frame")
	pd.DataFrame({"frame": np.arange(len(video)), "dx": shifts[:, 1], "dy": shifts[:, 0], "normal_light": normal}).to_csv(
		os.path.join(save_dir, "drift.csv"), index=False)
	um_per_pix = pix_size_um / scope.optics["magnification"] if "optics" in scope else None
	trackplots.drift_plot(shifts, fps, um_per_pix, used=len(frames)).savefig(os.path.join(save_dir, "drift.png"))
	print(f"Largest drift: {np.hypot(*shifts.T).max():.2f} px")

	global background
	background = exp.track("Background model", driftcorrect.drift_background, video, shifts, normal, description="Mean of the drift-corrected frames")

	def subtract_all():
		"""Background subtraction, with the background moved to each frame's position."""
		return [driftcorrect.subtract_background(frame, background, shifts[i]) for i, frame in enumerate(frames)]
	bgs = exp.track("Background subtraction", subtract_all, description="Doing background subtraction on a subset of frames")
	print("BGS frames:", len(bgs))

	tp.quiet()
	f = exp.track("Live tracking", tp.batch, bgs[:], 21, minmass=minmass, invert=False, processes=no_processes, separation=10, description="Tracking features in every frame")

	no_detected, trajs, outside = 0, None, []
	if len(f) > 0:          ## trackpy cannot link an empty table
		## Link in the coordinates of the sample, so that shaking is not motion
		f["x_raw"], f["y_raw"] = f["x"], f["y"]
		at = f["frame"].to_numpy(dtype=int)
		f["x"], f["y"] = f["x"] - shifts[at, 1], f["y"] - shifts[at, 0]

		t = exp.track("Linking tracks", tp.link, f, 4, memory=3, description="Linking features into trajectories.")

		trajs = exp.track("Filtering srubs", tp.filter_stubs, t, fps * stub_size_s, description=f"Filtering trajectories that are less than {stub_size_s} seconds.")

		trajs = trajs.reset_index(drop=True)
		trajs["particle"] = trajs.groupby("particle").ngroup()
		no_detected = len(trajs.particle.unique())
		if trap is not None and no_detected > 0:
			outside = trackplots.outside_trap(trajs, trap)

	## Also without cells, so that every tracking leaves its plot
	trackplots.tracks_plot(trajs, video[ref], no_detected, trap, outside).savefig(os.path.join(save_dir, "detected_tracks.png"))
	print("Detected tracks:", no_detected)

	if no_detected > 0:

		if "optics" not in scope:
			print("Creating dummy optics object")
			optics = PhysicalObject("optics", magnification=1.5)
			scope.add_device("optics", optics)

		magnification = scope.optics["magnification"]
		um_per_pix = pix_size_um / magnification

		## Speeds
		speeds = {}
		for particle, group in trajs.groupby("particle"):
			group = group.sort_values("frame")
			dx, dy = group["x"].diff(), group["y"].diff()
			dt = group["frame"].diff() / fps
			displacement_um = np.sqrt(dx**2 + dy**2) * um_per_pix
			speeds[particle] = float((displacement_um / dt).mean())

		## sRGB linearisation
		def srgb_to_linear(img):
			mask = img <= 0.04045
			linear = np.empty_like(img, dtype=np.float32)
			linear[mask]  = img[mask] / 12.92
			linear[~mask] = ((img[~mask] + 0.055) / 1.055) ** 2.4
			return linear

		## Gaussian model
		def gaussian2d(xy, amp, x0, y0, sigma, bg):
			x, y = xy
			return (amp * np.exp(-((x-x0)**2 + (y-y0)**2) / (2*sigma**2)) + bg).ravel()

		## Numerical IC in 6um radius
		radius_px = 6.0 / um_per_pix
		Y, X = np.indices((50, 50))
		circle_mask = (X - 25)**2 + (Y - 25)**2 < radius_px**2

		from scipy.optimize import curve_fit
		yy, xx = np.indices((50, 50))
		t0 = trajs.reset_index(drop=True)

		## Per-frame Gaussian fits
		gauss_fits = {}
		display_patches = {}
		display_centres = {}

		for particle_id, group in t0.groupby("particle"):
			# Store first frame patch for display
			first_row = group.iloc[0]
			cx, cy = int(first_row["x_raw"]), int(first_row["y_raw"])
			first_patch = srgb_to_linear(frames[int(first_row["frame"])][cy-25:cy+25, cx-25:cx+25].astype(np.float32))
			if first_patch.shape == (50, 50):
				display_patches[particle_id] = first_patch
				display_centres[particle_id] = (25 + first_row["x_raw"] - cx, 25 + first_row["y_raw"] - cy)

			particle_fits = []
			for _, row in group.iterrows():
				cx, cy = int(row["x_raw"]), int(row["y_raw"])
				patch = srgb_to_linear(frames[int(row["frame"])][cy-25:cy+25, cx-25:cx+25].astype(np.float32))
				if patch.shape != (50, 50):
					continue
				p0 = [patch.min() - patch.max(), 25, 25, 3, patch.max()]
				try:
					popt, _ = curve_fit(gaussian2d, (xx, yy), patch.ravel(), p0=p0)
					amp, x0, y0, sigma, bg = popt
					if abs(sigma) > 20 or bg <= 0:
						continue
					# Numerical IC in 6um radius, normalised by bg
					border = np.concatenate([patch[0,:], patch[-1,:], patch[:,0], patch[:,-1]])
					bg_measured = np.median(border)
					ic_numerical = (bg_measured - patch[circle_mask]).sum() / bg_measured if bg_measured > 0 else np.nan
					particle_fits.append({
						"sigma_um":            abs(sigma) * um_per_pix,
						"contrast":            abs(amp) / bg,
						"integrated_contrast": ic_numerical,
					})
				except Exception:
					continue
				if len(particle_fits) >= 100:
					break

			if not particle_fits:
				continue

			df_fits = pd.DataFrame(particle_fits)
			gauss_fits[particle_id] = {
				"sigma_um":                df_fits["sigma_um"].mean(),
				"sigma_um_std":            df_fits["sigma_um"].std(),
				"contrast":                df_fits["contrast"].mean(),
				"contrast_std":            df_fits["contrast"].std(),
				"integrated_contrast":     df_fits["integrated_contrast"].mean(),
				"integrated_contrast_std": df_fits["integrated_contrast"].std(),
				"n_frames":                len(df_fits),
			}

		for pid, fit in gauss_fits.items():
			print(f"p{pid}: σ={fit['sigma_um']:.2f}±{fit['sigma_um_std']:.2f}µm  "
				  f"C={fit['contrast']:.3f}±{fit['contrast_std']:.3f}  "
				  f"IC={fit['integrated_contrast']:.3f}±{fit['integrated_contrast_std']:.3f}  "
				  f"n={fit['n_frames']}")

		## Plot
		cells = pd.DataFrame.from_dict(gauss_fits, orient="index")
		cells.insert(0, "speed_um_s", pd.Series(speeds))
		cells["gyration_radius_um"] = trajs.groupby("particle")["size"].median() * um_per_pix
		cells.to_csv(os.path.join(save_dir, "cells.csv"), index_label="particle")
		trackplots.cells_plot(display_patches, display_centres, gauss_fits, speeds, um_per_pix,
							  no_cells=no_detected).savefig(os.path.join(save_dir, "detected_cells.png"))

		if not "cell" in scope:
			add_cell_object()
		scope.cell["no_cells"]   = no_detected
		scope.cell["outside_trap"] = outside if trap is not None else None      ## None: no trap fit
		trajs.to_csv(os.path.join(save_dir, "tracks.csv"))
		scope.cell["speeds"]     = speeds
		scope.cell["sizes"]      = {pid: fit["sigma_um"] for pid, fit in gauss_fits.items()}
		scope.cell["gauss_fits"] = gauss_fits

	else:
		scope.cell["no_cells"] = 0
		scope.cell["outside_trap"] = []
		scope.cell["speeds"]   = {}
		scope.cell["sizes"]    = {}
		scope.cell["gauss_fits"] = {}
		print(Panel("No cells found!", style="white on red"))

def __view_folder__(folder):
	"""Open the plots in a folder using fim in terminal"""
	paths = [os.path.join(folder, img) for img in ["detected_tracks.png", "detected_cells.png", "drift.png"]]
	from core.utilities.fim import fim
	fim([path for path in paths if os.path.exists(path)])

def __numbered__(name, n):
	"""Folder of the n-th time: trapped, trapped_2, trapped_3..."""
	return name if n == 1 else f"{name}_{n}"

def __next_number__(name):
	"""First n for which the folder does not exist yet."""
	n = 1
	while os.path.exists(__numbered__(name, n)):
		n += 1
	return n

def __latest__(name):
	return __numbered__(name, max(1, __next_number__(name) - 1))

def view_cells():
	"""Visualise the generated plots using fim in terminal"""
	__view_folder__(__live_cell_save__path__)

def view_cells_init():
	"""View the cells tracked by the latest init_count()."""
	__view_folder__(__latest__("init_count"))

def view_cells_trapped():
	"""View tracked cells - step 0, of the latest trapping."""
	__view_folder__(__latest__("trapped"))

def view_cells_checkpoint1():
	"""View checkpoint1 tracked cells - step 1, of the latest trapping."""
	__view_folder__(__numbered__("checkpoint1", __next_number__("trapped") - 1))

def view_cells_checkpoint2():
	"""View checkpoint2 tracked cells - step 2, of the latest trapping."""
	__view_folder__(__numbered__("checkpoint2", __next_number__("trapped") - 1))


def see_cells(filename="sample_video.mjpeg", fps=25, record_time_s=10, time_s=3, 
			   no_processes=4, minmass=0.1, pix_size_um=3.1, 
			   stub_size_s=2, view=True, beacon=False):
	"""
	Add cell object --> Record Video --> Track and Segment --> Open Plots
	"""

	global exp, scope, __live_cell_save__path__
	if exp is None:
		raise Exception("Exp not open")
	if not exp.active:
		raise Exception("Exp not open")

	if "optics" not in scope:
		raise Exception("Optical properties are undefined. Do alignment first.")

	if "cell" not in scope:
		add_cell_object()
	filename = os.path.abspath(filename)      ## tracking takes minutes: the working directory may change
	save_dir = os.path.dirname(filename)
	os.makedirs(save_dir, exist_ok=True)
	with __live_cell_lock__:
		__live_cell_save__path__ = save_dir
		record_short_video(filename, record_time_s, beacon=beacon)

		track_sample(filename, fps=fps, time_s=time_s, 
				   no_processes=no_processes, minmass=minmass, pix_size_um=pix_size_um, 
				   stub_size_s=stub_size_s, save_dir=save_dir)
	if view:
		view_cells()


def print_cell_list(cell, title, style="none"):
	"""Panel with the count, sizes and speeds, and a warning if tracks lie outside the trap wall."""
	from rich.console import Group
	from rich.text import Text
	params = cell.params
	short = lambda v: {k: round(float(x), 1) for k, x in v.items()} if isinstance(v, dict) else v
	lines = [Pretty({k: short(v) for k, v in params.items() if k in ["no_cells", "sizes", "speeds"]})]
	outside = params.get("outside_trap", [])
	if outside is None:
		lines.insert(0, Text("WARNING: no trap fit, so tracks outside the trap are not detected.", style="bold black on yellow"))
	elif outside:
		lines.insert(0, Text(f"WARNING: {len(outside)} of {params['no_cells']} tracks outside the trap wall: "
							 f"{', '.join(map(str, outside))}. They are included in the count.", style="bold black on yellow"))
	print(Panel(Group(*lines), title=title, style=style))


## Higher order functions
def start_trapping():
	"""Mark when trapping begins: logs a `start_trapping` event. AI generated (Claude), 2026-12."""
	global exp
	if exp is None or not exp.active:
		raise Exception("Exp not open")
	exp.log("start_trapping")
	exp.__save__()

def open_trap():
	"""Mark the trap open and trigger cancellation of checkpoints"""
	global exp, scope
	exp.log("open_trap")
	exp.schedule.clear()
	if "cell" in scope:
		scope.cell["speed_log"] = []
	scope.beacon.off()
	exp.__save__()

def init_count(single_cell_exception=False):
	"""Count the trapped cells before the pumps are connected. Same tracking as trapped_one() and
	trapped_many(), saved in init_count/ (a repeat in init_count_2/, ...); schedules no checkpoints and does not log the trap as closed.
	The count is logged as an `init_count` event. AI generated (Claude), 2026-12."""
	global exp, scope
	folder = __numbered__("init_count", __next_number__("init_count"))
	see_cells(filename=f"{folder}/sample_video.mjpeg", view=False)
	no_cells = int(scope.cell["no_cells"])
	exp.log("init_count", attribs={"no_cells": no_cells, "folder": folder})
	exp.__save__()

	scope.beacon.off()
	if no_cells == 0 or (single_cell_exception and no_cells > 1):
		scope.beacon.blink()
		print(Panel("NO CELL DETECTED!" if no_cells == 0 else "MORE THAN ONE CELL!", title="Initial count", style="white on red"))
	else:
		print_cell_list(scope.cell, "Cell list -- init_count")
	return no_cells

def scheduled_checkpoint(name, folder, single_cell_exception=False):
	"""A checkpoint as the scheduler runs it: once. An error is reported and noted; left alone, it would
	end the scheduler's thread, and with it the next checkpoint. AI generated (Claude), 2026-12."""
	try:
		with __live_cell_lock__:
			checkpoint(name, single_cell_exception=single_cell_exception, folder=folder)
	except Exception as e:
		import traceback
		traceback.print_exc()
		print(Panel(f"{name} failed: {type(e).__name__}: {e}", title="Live track", style="white on red"))
		exp.note(f"{name} failed: {type(e).__name__}: {e}")
	return schedule.CancelJob

def checkpoint(name, single_cell_exception=False, folder=None):
	"""Checkpoint cell count and cell speed. Saved in `folder`, by default named after the checkpoint."""
	from expframework.experiment import Experiment
	from hive.assembly import ScopeAssembly
	exp = Experiment.current
	scope = ScopeAssembly.current
	exp.clocks = name
	see_cells(filename=f"{folder or name}/sample_video.mjpeg", view=False, beacon=True)

	scope.beacon.off()

	no_cells = scope.cell["no_cells"]
	if single_cell_exception:
		if no_cells > 1:
			scope.beacon.blink()
			print(Panel(Pretty("MORE THAN ONE CELL!"), title="Live track", style="white on red"))
		if no_cells == 1:
			if not "speed_log" in scope.cell.attribs:
				scope.cell["speed_log"] = []
			scope.cell["speed_log"].append(next(iter(scope.cell["speeds"].values())))

	if no_cells == 0:
		scope.beacon.blink()
		print(Panel(Pretty("No CELL DETECTED!"), title="Live track", style="white on red"))

	else:
		print_cell_list(scope.cell, f"Cell list -- {name}", style="white on red")


def trapped_many(single_cell_exception=False, schedule_checkpoint_mins=10):
	"""Mark that the cell is trapped and trigger cell count and speed calculation. The checkpoints follow
	after schedule_checkpoint_mins and twice that. Trapping again in the same experiment saves in
	trapped_2/, checkpoint1_2/, checkpoint2_2/ and so on."""
	global exp, scope
	for tag in ("checkpoint1", "checkpoint2"):      ## of an earlier trapping
		exp.schedule.clear(tag)
	n = __next_number__("trapped")
	exp.clocks = "trapped"
	exp.log("trap_closed")
	see_cells(filename=f"{__numbered__('trapped', n)}/sample_video.mjpeg", view=False)

	scope.beacon.off()

	no_cells = scope.cell["no_cells"]
	if single_cell_exception:
		if no_cells > 1:
			scope.beacon.blink()
			print(Panel(Pretty("MORE THAN ONE CELL!"), title="Live track", style="white on red"))
		if no_cells == 1:
			if not "speed_log" in scope.cell.attribs:
				scope.cell["speed_log"] = []
			scope.cell["speed_log"].append(next(iter(scope.cell["speeds"].values())))

	if no_cells == 0:
		scope.beacon.blink()
		print(Panel(Pretty("No CELL DETECTED!"), title="Live track", style="white on red"))

	else:
		print_cell_list(scope.cell, "Cell list", style="white on red")

	if schedule_checkpoint_mins > 0:
		for i, name in enumerate(("checkpoint1", "checkpoint2"), start=1):
			exp.schedule.every(schedule_checkpoint_mins * i).minutes.do(scheduled_checkpoint, name, os.path.abspath(__numbered__(name, n)),
				single_cell_exception=single_cell_exception).tag(name)
		print("Scheduled 2 checkpoints")


def trapped_one(schedule_checkpoint_mins=10):
	"""Just a single cell version of trapped_many."""
	trapped_many(single_cell_exception=True, schedule_checkpoint_mins=schedule_checkpoint_mins)



