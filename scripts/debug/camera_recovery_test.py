#!/usr/bin/env python3
# +----------------------------------------------------------------------------+
# | Author    : Yatharth Bhasin (yatharth1997+ts@gmail.com)                    |
# | Date      : December 2026                                                  |
# | Copyright (c) 2026 Yatharth Bhasin                                         |
# | License-Identifier: MIT                                                    |
# +----------------------------------------------------------------------------+

"""
AI Generated -- new file, Claude (Anthropic), 2026-12.

Does the long-term recorder recover from a camera stall by itself?

The recorder (mjpeg_continuous_autosplit, camera mode vid_mjpeg_tpts_multi)
now treats recover_after_s without a new frame as a stall: it stops the
recording, closes, opens and configures the camera, and records on into the
next split, leaving the stalled split partial. This test runs that exact
recording path with short splits and fakes two stalls by stopping the camera
from another thread (frames stop reaching the recorder, as in M1's stall of
28 Nov, 40fa4af101):

    1. mid_split       in the middle of a split: caught by the frame check
    2. split_boundary  2 s before a split switch: split_output() then waits for
                       a frame that never comes, and its timeout catches it

The run evidence runs too (telemetry, kernel.log, libcamera.log, a
camera_stall snapshot with thread dump at 5 s), so it is tested alongside.
Unattended, ~5 min, no shaking, nothing to do but start it.

    create_exp()
    start()          # ~5 min; prints PASS / FAIL with the reasons
    exp.close()

PASS needs: both stalls recovered (camera_recovery, recovered=True), no
camera_lost, every split after each recovery holding data, and the stall
snapshots carrying the thread dump. The faked stall is a clean camera stop,
not a stall inside the driver; a real driver hang can still defeat recovery
(the old camera object may keep the device), and the run then ends cleanly
with camera_lost.
"""

import glob
import os
import threading
import time

from rich import print
from rich.panel import Panel
from rich.pretty import Pretty
from rich.table import Table

from expframework.experiment import Experiment
from hive.assembly import ScopeAssembly
from scripts.longterm import mjpeg_continuous_autosplit as autosplit


__description__ = \
"""Fake two camera stalls in a short autosplit recording and check that the
recorder recovers from both by itself. create_exp() then start()."""


def create_exp():
	global exp, scope
	scope = ScopeAssembly.current
	exp = Experiment.Construct(["camera_recovery_test"])
	a = exp.attribs
	a["chunk_size_sec"] = 30
	a["no_chunks"] = 8
	a["recover_after_s"] = 10
	a["inject_mid_split_at_s"] = 45      # from the start of the recording
	a["inject_before_switch_s"] = 2      # second stall: this long before a switch
	a["quality"] = 100
	a["camera_mode"] = "vid_mjpeg_tpts_multi"
	a["light"] = (0.5, 0, 0)
	a["sync_files"] = False
	print(Panel(Pretty(a), title="camera_recovery_test"))


events = []


def _on_event(kind, **attribs):
	events.append((kind, attribs))
	autosplit._cam_event(kind, **attribs)


def _stop_camera(label):
	"""The faked stall: stop the camera under the running recording. The
	encoder and output stay up, so frames simply stop arriving."""
	cam = scope.cam.cam
	t = threading.Thread(target=cam.stop, daemon=True)
	t.start()
	t.join(10)
	exp.log_event("injected_stall", attribs={"kind": label, "frames": cam.frames})
	print(Panel(f"[yellow]Injected stall: {label} (camera stopped at frame {cam.frames})",
				title="camera_recovery_test"))


def _injector(t0):
	a = exp.attribs
	time.sleep(max(0, t0 + a["inject_mid_split_at_s"] - time.monotonic()))
	_stop_camera("mid_split")
	while not any(k == "camera_recovery" and v.get("recovered") for k, v in events):
		if any(k == "camera_lost" for k, _ in events):
			return
		time.sleep(0.5)
	n = len(autosplit.capturefilelist)       # wait for the next split to start
	while len(autosplit.capturefilelist) == n:
		time.sleep(0.1)
	time.sleep(a["chunk_size_sec"] - a["inject_before_switch_s"])
	_stop_camera("split_boundary")


def start():
	global exp, scope
	exp = Experiment.current
	scope = ScopeAssembly.current
	a = exp.attribs
	autosplit.exp = exp
	autosplit.capturefilelist.clear()
	events.clear()
	scope.lit.setVs(*a["light"])
	scope.cam.close()
	scope.cam.open()
	scope.cam.configure()
	autosplit.start_evidence(exp, scope)
	t0 = time.monotonic()
	threading.Thread(target=_injector, args=(t0,), daemon=True, name="injector").start()
	try:
		scope.cam.read(a["camera_mode"], autosplit.filename_fn, no_splits=a["no_chunks"],
					   tsec=a["chunk_size_sec"], show_preview=False, quality=a["quality"],
					   recover_after_s=a["recover_after_s"], on_event=_on_event)
	finally:
		autosplit.stop_evidence()
		scope.lit.setVs(0, 0, 0)
	_report(time.monotonic() - t0)


def _report(elapsed):
	recs = [v for k, v in events if k == "camera_recovery"]
	lost = [v for k, v in events if k == "camera_lost"]
	ok_recs = [v for v in recs if v.get("recovered")]
	t = Table(title="splits")
	for c in ("split", "file", "MB"):
		t.add_column(c)
	sizes = []
	for i, f in enumerate(autosplit.capturefilelist):
		mb = os.path.getsize(f) / 1e6 if os.path.exists(f) else -1
		sizes.append(mb)
		t.add_row(str(i), os.path.basename(f), f"{mb:.1f}")
	print(t)
	after = [s for r in ok_recs for i, s in enumerate(sizes) if i == r["next_split"]]
	snaps = sorted(glob.glob("*camera_stall_*.txt"))
	threads_ok = bool(snaps) and all("===== threads =====" in open(p).read() for p in snaps)
	reasons = []
	if len(ok_recs) < 2:
		reasons.append(f"{len(ok_recs)} of 2 stalls recovered")
	if lost:
		reasons.append(f"camera_lost: {lost}")
	if not after or min(after) <= 0:
		reasons.append(f"split after a recovery is empty: {after}")
	if not threads_ok:
		reasons.append(f"stall snapshots without a thread dump: {snaps}")
	verdict = "PASS" if not reasons else "FAIL"
	summary = {"verdict": verdict, "reasons": reasons, "recoveries": recs,
			   "camera_lost": lost, "split_mb": [round(s, 1) for s in sizes],
			   "stall_snapshots": snaps, "elapsed_s": round(elapsed, 1)}
	exp.log_event("recovery_test_summary", attribs=summary)
	exp.note(f"camera_recovery_test: {verdict} {reasons}")
	exp.__save__()
	print(Panel(Pretty(summary), title=f"[{'green' if verdict == 'PASS' else 'red'}]{verdict}"))


if __name__ == "__main__":
	scope = ScopeAssembly.current
	print(Panel("create_exp()\nstart()        # ~5 min, unattended\nexp.close()",
				title="camera_recovery_test"))
