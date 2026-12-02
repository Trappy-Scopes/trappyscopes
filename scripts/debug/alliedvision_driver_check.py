"""
AI Generated (Claude, Anthropic), 2026-12-02 -- hardware check of
detectors/cameras/alliedvision.py on a real camera, outside the CLI.

    python scripts/debug/alliedvision_driver_check.py /mnt/ssd/drivercheck

Runs each action directly (no Experiment needed) and checks the files:
JPEG count = frames in .tpts = rows in .frames.csv, .tpts monotonic, frame
ids contiguous, the .npy stack loads with the right shape.
"""
import json, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import numpy as np
from detectors.cameras.alliedvision import Camera


def check_files(media):
	stem = os.path.splitext(media)[0]
	tpts = [float(x) for x in open(stem + ".tpts").read().split("\n")[1:] if x]
	rows = [l.split(",") for l in open(stem + ".frames.csv").read().split("\n")[1:] if l]
	ids = [int(r[0]) for r in rows]
	out = {"file": os.path.basename(media), "MB": round(os.path.getsize(media) / 1e6, 1),
		   "frames_tpts": len(tpts), "frames_csv": len(rows),
		   "tpts_monotonic": all(b > a for a, b in zip(tpts, tpts[1:])),
		   "id_gaps": sum(b - a - 1 for a, b in zip(ids, ids[1:])),
		   "fps_from_tpts": round((len(tpts) - 1) / (tpts[-1] / 1000), 2) if len(tpts) > 1 and tpts[-1] else None}
	if media.endswith(".mjpeg"):
		out["jpegs"] = open(media, "rb").read().count(b"\xff\xd8\xff")
	if media.endswith(".npy"):
		a = np.load(media, mmap_mode="r")
		out["npy_shape"] = list(a.shape)
	return out


d = sys.argv[1] if len(sys.argv) > 1 else "/mnt/ssd/drivercheck"
os.makedirs(d, exist_ok=True)
os.chdir(d)
cam = Camera()
cam.open()
rb = cam.apply()
print("readback:", json.dumps(rb))
res = {}
cam.actions["img"]("img.png", tsec=1)
cam.actions["img"]("img.npy", tsec=1)
a = np.load("img.npy")
res["img"] = {"png_MB": round(os.path.getsize("img.png") / 1e6, 2), "npy_shape": list(a.shape),
			  "mean": round(float(a.mean()), 1), "max": int(a.max())}
s = cam.actions["vid_mjpeg_tpts"]("clip.mjpeg", tsec=10, quality=95)
res["vid_mjpeg_tpts"] = {**s, **check_files("clip.mjpeg")}
s = cam.actions["stack_tpts"]("stack.npy", tsec=4)
res["stack_tpts"] = {**s, **check_files("stack.npy")}
events = []
s = cam.actions["vid_mjpeg_tpts_multi"](lambda i: f"split_{i}.mjpeg", no_splits=3, tsec=5,
										 recover_after_s=5, on_event=lambda k, **a: events.append((k, a)))
res["vid_mjpeg_tpts_multi"] = {"totals": s, "events": events,
							   "splits": [check_files(f"split_{i}.mjpeg") for i in range(3)]}
m = cam.cam.capture_metadata()
res["metadata"] = m
res["getstate_ok"] = bool(json.dumps(cam.__getstate__()))
cam.close()
cam.close()                      # must be safe twice
print(json.dumps(res, indent=1))
