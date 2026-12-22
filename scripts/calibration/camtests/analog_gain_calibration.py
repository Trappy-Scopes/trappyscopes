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
# | Date      : December 2026                                                  |
# | Copyright (c) 2026 Yatharth Bhasin                                         |
# | License-Identifier: MIT                                                    |
# +----------------------------------------------------------------------------+

import datetime

## AI generated (Claude, Anthropic), 2026-12. Runs on main and dev.

import logging as log
import os
import shutil
import time

import numpy as np
from rich import print
from rich.panel import Panel
from rich.pretty import Pretty
from rich.table import Table

from expframework.experiment import Experiment
from hive.assembly import ScopeAssembly
from scripts.calibration.camtests.mjpeg_random_access_test import (
	DECODER, INDEXER, build_index, count_timestamps, decode, drop_cache)


__description__ = \
"""Analogue gain calibration: image brightness against gain, at contrast 1 and 2.

Put a blank target in place. Light and exposure stay fixed. For every contrast
and gain the camera is closed, reopened with the new setting, warmed up, and a
3 s clip is recorded. The order is random, balanced over the passes, with a new
seed per scan, saved in the experiment (scan_order event). Only when the whole scan is done are the clips indexed,
and then the brightness of frames from the middle of each clip is measured.

    create_exp()      open the experiment and set exp.params
    check_levels()    ~1 min, before leaving: lowest and highest gain only
    run_all()         unattended: the whole scan and analysis at 18 ms, then again
                      at 6 ms (exposures_ms). ~40 min, up to ~18 GB. 18 ms shows
                      the headroom: high gains saturate.
    run_all(exposure_ms=6)   only one scan, at this exposure
    close_exp()       close the experiment

    scan()            the recordings only
    analyse()         index, brightness, table and plot; can be repeated
"""

STREAMS = {
	## The camera configuration, one row per clip.
	"camera_config": dict(
		monitors=["clip_no", "file", "contrast", "gain", "exposure_ms", "config"],
		measurements=["gain_actual", "digital_gain", "exposure_actual_ms", "ok"]),
	"indexing": dict(
		monitors=["clip_no", "file", "exposure_ms", "size_mb", "indexer", "cache_dropped"],
		measurements=["index_s", "n_frames", "n_timestamps"]),
	"gain_calibration": dict(
		monitors=["clip_no", "file", "contrast", "gain", "pass_no", "exposure_ms", "frames"],
		measurements=["gain_actual", "brightness", "brightness_sd", "white_fraction",
					  "black_fraction"]),
}


## --------------------------------------------------------------------------
##  Experiment setup
## --------------------------------------------------------------------------

def create_exp(**overrides):
	"""Open the experiment. Overrides go into exp.params, e.g. exposure_ms=4."""
	global exp, scope
	if Experiment.current is not None:
		print(Panel(f"A run is open: {Experiment.current.name}. Close it first.", style="red"))
		return
	scope = ScopeAssembly.current
	exp = Experiment.Construct(["camtests", "analog_gain", "calibration"])
	exp.params.update({
		"target": "blank",
		"contrasts": [1.0, 2.0],      ## 2.0 is the camera default
		"gains": [1, 1.25, 1.5, 1.75, 2, 2.5, 3, 3.5, 4, 5, 6, 8, 10, 12, 16],
		"n_passes": 3,                ## the whole scan is repeated
		"shuffle": True,              ## False: plain raster scan
		"seed": None,                 ## None: a new one per scan; a number repeats an order
		"scan_seeds": [],             ## the seed of each scan, filled by scan()
		"light": [0.5, 0, 0],
		"light_warmup_s": 60,         ## LED on before the first clip
		## One scan each, in this order. 18 ms is the camera default: it shows
		## the headroom, so the higher gains are expected to saturate. 6 ms
		## keeps more of the gain range unsaturated.
		"exposures_ms": [18, 6],
		"exposure_ms": 18,            ## of the current scan, set by run_all()
		"fps": 25,
		"quality": 100,
		"warmup_s": 1,                ## start of each clip, not analysed
		"clip_s": 3,
		"frames_per_clip": 5,         ## analysed, evenly spaced after the warm-up
		"clipped_limit": 0.01,        ## more white or black pixels than this = clipped
		"camera_mode": "vid_mjpeg_tpts",
		"est_mb_per_s": 25,           ## for the disk check; noise makes frames larger
		"indexer": INDEXER,
		"decoder": DECODER,
		"clips": [],                  ## filled by scan()
	})
	exp.params.update(overrides)
	exp.logs["attribs"] = exp.attribs
	for name, fields in STREAMS.items():
		exp.new_measurementstream(name, **fields)
		exp.mstreams[name].auto_update_explogs = False      ## see add_row()
	print(Panel(Pretty(exp.params), title="exp.params"))
	exp.__save__()


def add_row(stream, **values):
	"""One reading, without rewriting the whole experiment.yaml each time: with
	a camera configuration per clip that takes longer than the clip itself.
	exp.track() saves once per clip, and scan() and analyse() save at the end."""
	exp = Experiment.current
	exp.logs["results"].append(dict(exp.mstreams[stream](**values)))


## --------------------------------------------------------------------------
##  Recording
## --------------------------------------------------------------------------

def plain(value):
	"""Only types that any YAML reader can load."""
	if isinstance(value, dict):
		return {str(k): plain(v) for k, v in value.items()}
	if isinstance(value, (list, tuple)):
		return [plain(v) for v in value]
	return value if isinstance(value, (str, int, float, bool, type(None))) else str(value)


def record_clip(path, contrast, gain, tsec):
	"""Close and reopen the camera with this setting and record one clip.
	Returns (ok, configuration, last frame's metadata)."""
	exp, cam = Experiment.current, ScopeAssembly.current.cam
	cam.close()
	cam.config["controls"].update({
		"Contrast": float(contrast), "AnalogueGain": float(gain),
		"ExposureTime": int(round(exp.params["exposure_ms"] * 1000))})
	cam.open()
	cam.configure()

	## What the camera really used, which can differ from the request.
	last = {}
	def keep_metadata(request):
		last.update(request.get_metadata())
	cam.cam.post_callback = keep_metadata

	exp.track(f"record contrast {contrast} gain {gain}", cam.read,
			  exp.params["camera_mode"], path, tsec=tsec, show_preview=False,
			  quality=exp.params["quality"], description="MJPEG clip, red channel")
	config = plain(cam.__getstate__())
	cam.close()
	## read() prints camera errors instead of raising, so check the file.
	return os.path.exists(path) and os.path.getsize(path) > 0, config, last


class fixed_light:
	"""LED on and warm; at the end LED off and the camera settings put back,
	also after an error or Ctrl-C."""
	def __init__(self, warmup_s):
		self.warmup_s = warmup_s
	def __enter__(self):
		scope = ScopeAssembly.current
		self.controls = dict(scope.cam.config["controls"])
		scope.lit.setVs(*Experiment.current.params["light"])
		print(f"LED on, warming up for {self.warmup_s} s")
		time.sleep(self.warmup_s)
	def __exit__(self, *exc):
		scope = ScopeAssembly.current
		scope.lit.setVs(0, 0, 0)
		scope.cam.close()
		scope.cam.config["controls"].update(self.controls)


def scan_order(contrasts, gains, n_passes, seed):
	"""[(pass_no, contrast, gain), ...] in recording order.

	The settings are split at random into n_passes groups. Every pass records
	all groups, reshuffled inside, but starts with a different group (ABC, BCA,
	CAB). So each setting is recorded once early, once in the middle and once
	late in a pass, and a drift within the passes does not follow the gain.
	seed None gives the plain raster scan."""
	settings = [(c, g) for c in contrasts for g in gains]
	if seed is None:
		return [(pass_no, c, g) for pass_no in range(n_passes) for c, g in settings]
	rng = np.random.default_rng(seed)
	settings = [settings[i] for i in rng.permutation(len(settings))]
	groups = [settings[i::n_passes] for i in range(n_passes)]
	order = []
	for pass_no in range(n_passes):
		for i in range(n_passes):
			group = groups[(pass_no + i) % n_passes]
			order += [(pass_no, *group[k]) for k in rng.permutation(len(group))]
	return order


def enough_space(n_scans):
	"""Is there room for n_scans scans, plus 2 GB? Says so if not."""
	exp = Experiment.current
	p = exp.params
	clips = n_scans * p["n_passes"] * len(p["contrasts"]) * len(p["gains"])
	need_gb = clips * (p["warmup_s"] + p["clip_s"]) * p["est_mb_per_s"] / 1000
	free_gb = shutil.disk_usage(exp.exp_dir).free / 1e9
	if free_gb >= need_gb + 2:
		return True
	print(Panel(f"{n_scans} scan(s) need ~{need_gb:.1f} GB plus 2 GB spare; {free_gb:.1f} GB "
				f"free. Free some space, or set exp.params['n_passes'] = 1.",
				title="not enough disk space: nothing recorded", style="red"))
	return False


def scan():
	"""Record every contrast x gain, n_passes times. Nothing is analysed yet."""
	exp = Experiment.current
	p = exp.params
	seed = None
	if p["shuffle"]:
		seed = p["seed"] if p["seed"] is not None else np.random.SeedSequence().entropy
	settings = scan_order(p["contrasts"], p["gains"], p["n_passes"], seed)
	tsec = p["warmup_s"] + p["clip_s"]

	if not enough_space(1):
		return False

	p["scan_seeds"].append(seed)
	exp.log("scan_order", attribs={"seed": seed, "exposure_ms": p["exposure_ms"],
								   "order": [list(s) for s in settings]})
	exp.__save__()
	p["clips"] = []
	with fixed_light(p["light_warmup_s"]):
		for clip_no, (pass_no, contrast, gain) in enumerate(settings):
			print(f"[purple]clip {clip_no + 1}/{len(settings)}: contrast {contrast}, gain {gain}")
			path = exp.newfile(f"{p['exposure_ms']}ms_pass{pass_no}_contrast{contrast}_gain{gain}.mjpeg")
			ok, config, md = record_clip(path, contrast, gain, tsec)
			exposure = md.get("ExposureTime")
			add_row("camera_config",
				clip_no=clip_no, file=os.path.basename(path), contrast=contrast, gain=gain,
				exposure_ms=p["exposure_ms"], config=config, ok=ok,
				gain_actual=plain(md.get("AnalogueGain")),
				digital_gain=plain(md.get("DigitalGain")),
				exposure_actual_ms=exposure / 1000 if exposure else None)
			if not ok:                ## carry on: the scan runs unattended
				print(Panel(f"No video at {path}", title="recording failed", style="red"))
				continue
			p["clips"].append({"clip_no": clip_no, "path": path, "pass_no": pass_no,
							   "contrast": contrast, "gain": gain,
							   "gain_actual": plain(md.get("AnalogueGain"))})
	exp.__save__()
	print(Panel(f"{len(p['clips'])} of {len(settings)} clips recorded.", title="scan finished"))
	return True


## --------------------------------------------------------------------------
##  Analysis, after the scan
## --------------------------------------------------------------------------

def brightness(path, offsets):
	"""Brightness of frames_per_clip frames spread over the clip after the
	warm-up; the centre one is the middle of the clip."""
	p = Experiment.current.params
	n = len(offsets)
	ends = np.append(offsets[1:], os.path.getsize(path))
	start = n * p["warmup_s"] / (p["warmup_s"] + p["clip_s"])
	k = p["frames_per_clip"]
	frames = sorted({int(start + (n - start) * (i + 0.5) / k) for i in range(k)})
	means, white, black = [], [], []
	with open(path, "rb") as f:
		for i in frames:
			f.seek(int(offsets[i]))
			img = decode(f.read(int(ends[i] - offsets[i])))
			means.append(img.mean())
			white.append((img == 255).mean())
			black.append((img == 0).mean())
	return {"frames": frames, "brightness": round(float(np.mean(means)), 3),
			"brightness_sd": round(float(np.std(means)), 4),
			"white_fraction": round(float(np.mean(white)), 5),
			"black_fraction": round(float(np.mean(black)), 5)}


def analyse():
	"""Index every clip, then measure the brightness, then table and plot."""
	exp = Experiment.current
	p = exp.params
	if not p["clips"]:
		print(Panel("No clips: call scan() first.", style="red"))
		return

	indexes, index_total_s = {}, 0.0
	for c in p["clips"]:
		## Timed from the disk, not from RAM, as in mjpeg_random_access_test.
		dropped = drop_cache(c["path"])
		t0 = time.perf_counter()
		offsets = build_index(c["path"])
		index_s = time.perf_counter() - t0
		index_total_s += index_s
		indexes[c["clip_no"]] = offsets
		add_row("indexing", clip_no=c["clip_no"], file=os.path.basename(c["path"]),
			exposure_ms=p["exposure_ms"], indexer=INDEXER, cache_dropped=dropped,
			size_mb=round(os.path.getsize(c["path"]) / 1e6, 1), index_s=round(index_s, 4),
			n_frames=len(offsets), n_timestamps=count_timestamps(c["path"]))
	exp.__save__()
	mb = sum(os.path.getsize(c["path"]) for c in p["clips"]) / 1e6
	print(f"Indexed {len(indexes)} clips, {mb:.0f} MB in {index_total_s:.1f} s "
		  f"({mb / index_total_s:.0f} MB/s).")

	rows = []
	for c in p["clips"]:
		try:
			b = brightness(c["path"], indexes[c["clip_no"]])
		except Exception as e:        ## one bad clip must not lose the others
			print(f"[red]{os.path.basename(c['path'])}: {type(e).__name__}: {e}")
			exp.log("analysis_failed", attribs={"clip_no": c["clip_no"], "error": str(e)})
			continue
		row = {**{k: c[k] for k in ("clip_no", "contrast", "gain", "pass_no", "gain_actual")},
			   "exposure_ms": p["exposure_ms"], **b}
		add_row("gain_calibration", file=os.path.basename(c["path"]), **row)
		rows.append(row)
	exp.__save__()
	show(rows)
	plot(rows)


def clipped(row):
	limit = Experiment.current.params["clipped_limit"]
	return "white" if row["white_fraction"] > limit else \
		   "black" if row["black_fraction"] > limit else ""


def show(rows):
	t = Table(title="Brightness (0-255) against analogue gain", padding=(0, 1))
	for c in ("contrast", "gain", "actual", "brightness", "passes sd", "white %", "black %"):
		t.add_column(c, justify="right", no_wrap=True)
	for contrast, gain in sorted({(r["contrast"], r["gain"]) for r in rows}):
		g = [r for r in rows if (r["contrast"], r["gain"]) == (contrast, gain)]
		actual = g[0]["gain_actual"]
		t.add_row(str(contrast), str(gain), "-" if actual is None else f"{actual:.3f}",
				  f"{np.mean([r['brightness'] for r in g]):.1f}",
				  f"{np.std([r['brightness'] for r in g]):.2f}",
				  f"{100 * np.mean([r['white_fraction'] for r in g]):.1f}",
				  f"{100 * np.mean([r['black_fraction'] for r in g]):.1f}")
	print(t)
	limit = Experiment.current.params["clipped_limit"]
	for contrast in sorted({r["contrast"] for r in rows}):
		g = [r for r in rows if r["contrast"] == contrast]
		over = [r["gain"] for r in g if r["white_fraction"] > limit]
		below = [r["gain"] for r in g if not over or r["gain"] < min(over)]
		print(f"Headroom at contrast {contrast}: " + (
			  "saturated at every gain tested" if not below else
			  f"no saturation up to gain {max(below)}" +
			  (f"; saturated from {min(over)}" if over else "")))


def plot(rows):
	"""The calibration curve, saved as a PNG in the experiment."""
	try:
		from matplotlib.figure import Figure
	except ImportError:
		print("[yellow]matplotlib is not installed: no plot. The numbers are in the streams.")
		return
	exp = Experiment.current
	fig = Figure(figsize=(6, 4.2), dpi=150, layout="constrained")
	ax = fig.subplots()
	for contrast, colour in zip(sorted({r["contrast"] for r in rows}),
								("#0072B2", "#D55E00", "#009E73", "#CC79A7")):
		g = [r for r in rows if r["contrast"] == contrast]
		x = lambda r: r["gain_actual"] or r["gain"]
		gains = sorted({r["gain"] for r in g})
		per_gain = [[r for r in g if r["gain"] == k] for k in gains]
		ax.plot([np.mean([x(r) for r in q]) for q in per_gain],
				[np.mean([r["brightness"] for r in q]) for q in per_gain],
				color=colour, lw=1, label=f"contrast {contrast}")
		for bad, face in ((False, colour), (True, "none")):
			q = [r for r in g if bool(clipped(r)) == bad]
			ax.scatter([x(r) for r in q], [r["brightness"] for r in q], s=18,
					   facecolors=face, edgecolors=colour)
	p = exp.params
	ax.set(xlabel="Analogue gain", ylabel="Mean brightness (0-255)", ylim=(0, 260),
		   title=f"{p['exposure_ms']} ms, red {p['light'][0]} V (open = clipped)")
	ax.legend(frameon=False)
	path = exp.newfile(f"gain_calibration_{p['exposure_ms']}ms_{time.strftime('%H_%M_%S')}.png")
	fig.savefig(path)
	print(f"Plot: {path}")


## --------------------------------------------------------------------------
##  What the operator calls
## --------------------------------------------------------------------------

def check_levels():
	"""Lowest and highest gain at each contrast: is the light level usable?"""
	exp = Experiment.current
	p = exp.params
	rows = []
	with fixed_light(2):
		for contrast in p["contrasts"]:
			for gain in (min(p["gains"]), max(p["gains"])):
				path = exp.newfile(f"check_{time.strftime('%H_%M_%S')}_contrast{contrast}_gain{gain}.mjpeg")
				ok, config, md = record_clip(path, contrast, gain, p["warmup_s"] + p["clip_s"])
				if ok:
					rows.append({"contrast": contrast, "gain": gain, "pass_no": 0,
								 "gain_actual": plain(md.get("AnalogueGain")),
								 **brightness(path, build_index(path))})
	show(rows)
	print("The highest gain may well be saturated: the scan finds where that starts. "
		  "If the lowest gain is already saturated, lower exp.params['exposures_ms'].")


def run_all(exposure_ms=None):
	"""The unattended run: for each of exposures_ms, the scan and its analysis.
	exposure_ms: only one scan, at this exposure. An error in one scan or
	analysis is logged and the next one still runs."""
	exp = Experiment.current
	exposures = exp.params["exposures_ms"] if exposure_ms is None else [exposure_ms]
	if not enough_space(len(exposures)):      ## for all of them, before starting
		return
	for i, ms in enumerate(exposures):
		print(Panel(f"Scan {i + 1} of {len(exposures)}: {ms} ms exposure", style="purple"))
		exp.params["exposure_ms"] = ms
		exp.params["clips"] = []
		for step in (scan, analyse):
			try:
				step()
			except Exception as e:
				log.exception(f"{step.__name__} at {ms} ms failed")
				exp.log("step_failed", attribs={"step": step.__name__, "exposure_ms": ms,
												"error": f"{type(e).__name__}: {e}"})
				exp.__save__()
	print(Panel("All scans finished. Close the run: close_exp()", style="green"))


def close_exp():
	"""Close the experiment. The clips stay in the experiment folder."""
	Experiment.current.close()


if __name__ == "__main__":
	print(Panel(__description__, title="analog_gain_calibration"))
