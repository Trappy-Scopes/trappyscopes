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

import csv
import os
import random
import shutil
import statistics
import time

import numpy as np
from rich import print
from rich.panel import Panel
from rich.pretty import Pretty
from rich.table import Table

from expframework.experiment import Experiment
from hive.assembly import ScopeAssembly

try:
	import cv2                        ## what MjpegSplit uses
	DECODER = "cv2"
except ImportError:                   ## not a declared dependency of the scopes
	import simplejpeg                 ## comes with picamera2; also libjpeg-turbo
	DECODER = "simplejpeg"


__description__ = \
"""MJPEG indexing and random access test.

Can a recorded MJPEG be indexed, read frame by frame in random order, and
computed on? How long does each step take, and does it depend on file size?

Records 1, 3 and 5 min clips under normal conditions. Each file is then opened
3 times; each time it is indexed and 20 random frames are read, decoded and
averaged, one after the other.

    create_exp()     open the experiment and set exp.params
    record()         record the clips (~10 min, ~8.4 GB); lights off afterwards
    run_access()     index + random access on the recorded clips
    run_all()        record() then run_access()
    show_results()   print the summary again
    close_exp()      close the experiment

    run_access(files=["/path/a.mjpeg"])   use existing files, no recording

The indexing and reading code is that of trackyscope's MjpegSplit.
"""


## --------------------------------------------------------------------------
##  Indexing -- Yatharth's code, from trackyscope.io.mjpeg (MjpegSplit), copied
##  so that the scope does not need trackyscope. The full class caches the index;
##  here it is rebuilt every time, because building it is what is timed.
## --------------------------------------------------------------------------

INDEXER = "trackyscope build_index"

JPEG_SIGNATURE = b"\xff\xd8\xff\xe0\x00\x10JFIF"   # JFIF start-of-image + APP0 header
_SCAN_CHUNK = 64 << 20

def build_index(path) -> np.ndarray:
	"""Byte offset of every frame. ~9 s for a 9.5 GB split."""
	offsets, overlap, pos = [], len(JPEG_SIGNATURE) - 1, 0
	with open(path, "rb") as fh:
		while True:
			buf = fh.read(_SCAN_CHUNK)
			if not buf:
				break
			i = 0
			while (j := buf.find(JPEG_SIGNATURE, i)) >= 0:
				offsets.append(pos + j)
				i = j + 1
			if len(buf) < _SCAN_CHUNK:
				break
			pos += len(buf) - overlap          # step back so a signature on the chunk boundary is seen
			fh.seek(pos)
	return np.asarray(offsets, dtype=np.int64)


## --------------------------------------------------------------------------
##  Experiment setup
## --------------------------------------------------------------------------

READ_FIELDS = ["file", "minutes", "open_no", "read_no", "frame", "offset", "bytes",
			   "read_ms", "decode_ms", "compute_ms", "total_ms", "mean", "error"]

def create_exp(**overrides):
	"""Open the experiment. Overrides go into exp.params, e.g. n_reads=10."""
	global exp, scope
	if Experiment.current is not None:
		print(Panel(f"A run is open: {Experiment.current.name}. Close it first.", style="red"))
		return
	scope = ScopeAssembly.current
	exp = Experiment.Construct(["camtests", "mjpeg", "random_access"])

	exp.params.update({
		"durations_min": [1, 3, 5],
		"n_opens": 3,                 ## opens per file; each one indexes again
		"n_reads": 20,                ## random frames per open
		"seed": 1,                    ## the frame numbers are reproducible
		"drop_cache": True,           ## read from the disk, not from RAM
		"fps": 25,                    ## camera defaults, for the record
		"exposure_ms": 18,
		"quality": 100,
		"light": [0.5, 0, 0],
		"light_stabilization_delay_s": 2,
		"camera_mode": "vid_mjpeg_tpts",
		"est_mb_per_s": 16,           ## measured ~15.5 on M1; for the disk check
		"files": [],                  ## filled by record()
	})
	exp.params.update(overrides)
	exp.logs["attribs"] = exp.attribs

	## One row per open. The single reads go to a CSV and to exp.track().
	exp.new_measurementstream("indexing",
		monitors=["file", "minutes", "size_mb", "open_no", "indexer", "cache_dropped"],
		measurements=["index_s", "n_frames", "n_timestamps"])
	exp.new_measurementstream("random_access",
		monitors=["file", "minutes", "size_mb", "open_no", "n_reads", "n_failed", "cache_dropped"],
		measurements=["open_ms", "read_ms", "decode_ms", "compute_ms", "total_ms", "total_ms_max"])

	print(Panel(Pretty(exp.params), title="exp.params"))
	exp.__save__()


## --------------------------------------------------------------------------
##  Recording
## --------------------------------------------------------------------------

def record():
	"""Record one clip per entry of durations_min, under normal conditions."""
	exp, scope = Experiment.current, ScopeAssembly.current
	p = exp.params

	need_gb = sum(p["durations_min"]) * 60 * p["est_mb_per_s"] / 1000
	free_gb = shutil.disk_usage(exp.exp_dir).free / 1e9
	if free_gb < need_gb + 2:
		print(Panel(f"Needs ~{need_gb:.1f} GB plus 2 GB spare; {free_gb:.1f} GB free.",
					title="not enough disk space", style="red"))
		return False

	p["files"] = []
	scope.lit.setVs(*p["light"])
	time.sleep(p["light_stabilization_delay_s"])
	try:
		for minutes in p["durations_min"]:
			path = exp.newfile(f"clip_{minutes}min.mjpeg")
			scope.cam.close()
			scope.cam.open()
			scope.cam.configure()
			exp.track(f"record {minutes} min", scope.cam.read, p["camera_mode"], path,
					  tsec=minutes * 60, show_preview=False, quality=p["quality"],
					  description="MJPEG recording, red channel")
			## read() prints camera errors instead of raising, so check the file.
			if not os.path.exists(path) or os.path.getsize(path) == 0:
				print(Panel(f"No video at {path}", title="recording failed", style="red"))
				return False
			p["files"].append(path)
			exp.__save__()
	finally:
		scope.cam.close()             ## nothing else runs during the access test
		scope.lit.setVs(0, 0, 0)
	return True


## --------------------------------------------------------------------------
##  Random access
## --------------------------------------------------------------------------

def decode(raw):
	"""JPEG bytes -> 2D uint8 array, as in MjpegSplit.read()."""
	if DECODER == "simplejpeg":
		return simplejpeg.decode_jpeg(raw, colorspace="GRAY")[..., 0]
	frame = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
	if frame is None:
		raise ValueError("cv2 could not decode this frame")
	return frame[..., 2] if frame.ndim == 3 else frame


def drop_cache(path):
	"""Remove the file from the RAM page cache, without root. Returns False
	where the system cannot do it (macOS)."""
	if not hasattr(os, "posix_fadvise"):
		return False
	fd = os.open(path, os.O_RDONLY)
	try:
		os.fsync(fd)                  ## pages not yet written cannot be dropped
		os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
	finally:
		os.close(fd)
	return True


def read_frame(f, offset, size):
	"""Seek to one frame, read it, decode it and take its mean intensity."""
	r = {}
	try:
		t0 = time.perf_counter()
		f.seek(offset)
		jpeg = f.read(size)
		t1 = time.perf_counter()
		img = decode(jpeg)
		t2 = time.perf_counter()
		r["mean"] = round(float(img.mean()), 4)
		t3 = time.perf_counter()
		r.update(read_ms=(t1 - t0) * 1e3, decode_ms=(t2 - t1) * 1e3,
				 compute_ms=(t3 - t2) * 1e3, total_ms=(t3 - t0) * 1e3)
	except Exception as e:            ## a bad index must not end the test
		r["error"] = f"{type(e).__name__}: {e}"
	return r


def count_timestamps(path):
	"""Frames according to the camera's .tpts file, or None without one."""
	tpts = path.replace(".mjpeg", ".tpts")
	if tpts == path or not os.path.exists(tpts):
		return None
	with open(tpts) as f:
		return sum(1 for line in f if line.strip() and not line.startswith("#"))


def access_file(path, open_no, rng, writer):
	"""One open: index the file, then read n_reads random frames from it."""
	exp = Experiment.current
	p = exp.params
	name = os.path.basename(path)
	size_mb = round(os.path.getsize(path) / 1e6, 1)
	n_timestamps = count_timestamps(path)

	dropped = drop_cache(path) if p["drop_cache"] else False
	t0 = time.perf_counter()
	offsets = exp.track(f"index {name} open {open_no}", build_index, path,
							   description=f"Indexing with {INDEXER}")
	index_s = time.perf_counter() - t0
	index_s = exp.logs["events"][-1].get("duration", index_s)   ## without the save
	n = len(offsets)
	sizes = np.diff(np.append(offsets, os.path.getsize(path)))
	minutes = round((n_timestamps or n) / p["fps"] / 60, 2)
	common = {"file": name, "minutes": minutes, "size_mb": size_mb, "open_no": open_no,
			  "cache_dropped": dropped}
	exp.mstreams["indexing"](**common, indexer=INDEXER, index_s=float(index_s),
							 n_frames=n, n_timestamps=n_timestamps)
	if n == 0:
		print(Panel(f"{name}: the index is empty", style="red"))
		return
	if n_timestamps is not None and n != n_timestamps:
		print(f"[yellow]{name}: {n} frames indexed, {n_timestamps} timestamps")

	## Indexing has just pulled the file into RAM: drop it again.
	if p["drop_cache"]:
		drop_cache(path)
	frames = rng.sample(range(n), min(p["n_reads"], n))
	rows = []
	t0 = time.perf_counter()
	f = open(path, "rb")
	open_ms = (time.perf_counter() - t0) * 1e3
	with f:
		for read_no, k in enumerate(frames):
			r = exp.track(f"read {name} open {open_no} no {read_no} frame {k}",
						  read_frame, f, int(offsets[k]), int(sizes[k]),
						  description="Random access: read, decode, mean")
			row = {"file": name, "minutes": minutes, "open_no": open_no, "read_no": read_no,
				   "frame": k, "offset": int(offsets[k]), "bytes": int(sizes[k]), **r}
			writer.writerow(row)
			rows.append(row)

	good = [r for r in rows if "error" not in r]
	med = {k: round(statistics.median(r[k] for r in good), 3) if good else None
		   for k in ("read_ms", "decode_ms", "compute_ms", "total_ms")}
	exp.mstreams["random_access"](**common, n_reads=len(rows), n_failed=len(rows) - len(good),
		open_ms=round(open_ms, 3), **med,
		total_ms_max=round(max(r["total_ms"] for r in good), 3) if good else None)


def run_access(files=None):
	"""Index and random-access every file, n_opens times each."""
	exp = Experiment.current
	p = exp.params
	files = [os.path.abspath(f) for f in (files or p["files"])]
	if not files:
		print(Panel("No files: call record() first, or pass files=[...].", style="red"))
		return
	p["files"] = files
	p["indexer"] = INDEXER
	p["decoder"] = DECODER
	rng = random.Random(p["seed"])
	csvname = exp.newfile(f"random_access_{time.strftime('%H_%M_%S')}.csv")
	with open(csvname, "w", newline="") as fcsv:
		writer = csv.DictWriter(fcsv, fieldnames=READ_FIELDS)
		writer.writeheader()
		## All files once, then all again: a slow drift does not look like a size effect.
		for open_no in range(p["n_opens"]):
			for path in files:
				access_file(path, open_no, rng, writer)
				fcsv.flush()
	exp.__save__()
	show_results()
	print(f"Every read: {csvname}")


def show_results():
	"""Medians per open, from this session's measurement streams."""
	exp = Experiment.current
	t = Table(title="MJPEG random access: medians per open, ms", padding=(0, 0))
	for c in ("min", "MB", "open", "frames", "index s", "read", "decode", "mean",
			  "total", "max", "fail"):
		t.add_column(c, justify="right", no_wrap=True)
	index = {(r["file"], r["open_no"]): r for r in exp.mstreams["indexing"].readings}
	for r in sorted(exp.mstreams["random_access"].readings,
					key=lambda r: (r["size_mb"], r["file"], r["open_no"])):
		i = index[(r["file"], r["open_no"])]
		ms = ("-" if r[k] is None else f"{r[k]:.1f}" for k in
			  ("read_ms", "decode_ms", "compute_ms", "total_ms", "total_ms_max"))
		t.add_row(f"{r['minutes']:.1f}", f"{r['size_mb']:.0f}", str(r["open_no"]),
				  str(i["n_frames"]), f"{i['index_s']:.2f}", *ms, str(r["n_failed"]))
	print(t)


def run_all():
	"""Record the clips, then test them."""
	if record():
		run_access()


def close_exp():
	"""Close the experiment. The clips stay in the experiment folder."""
	Experiment.current.close()


if __name__ == "__main__":
	print(Panel(__description__, title="mjpeg_random_access_test"))
