"""Deep clean of a pump's tubing, run from the host.

AI Generated -- written by Claude (Anthropic), 2026-12-09. Ported from
pico_firmware's actuators/cleaning.py (CleaningPump, deleted in 76b6ea8),
which nothing on a board used any more. Same sequence, same numbers:

	forward  fwd_s  (6 s)   at base
	coast    gap_s  (0.25 s)          -- never reverse a loaded head straight away
	reverse  rev_s  (2 s)   at base x mult (3), clamped to 1.0
	coast    gap_s
	... repeated `cycles` times, then the pumps stop.

It drives the boards' test runs (run_test / stop_test), so the pumps' saved
state is never touched and whatever mode a pump was in resumes afterwards.
Blocking: run it on a worker thread (the deck's, or threading.Thread) and
stop it with the Event.

	stop = threading.Event()
	deep_clean(pool, [1, 2], base=0.5, cycles=5, stop=stop)
"""

import threading
import time

FWD_S = 6.0
REV_S = 2.0
GAP_S = 0.25
MULT = 3.0


def _targets(pool, numbers):
	"""[(board, local)] for pool numbers."""
	out = []
	for n in numbers:
		out.extend(pool.locate(n))
	return out


def _all(targets, verb, *args):
	failed = []
	for b, local in targets:
		ok, _ = b.link.call(verb, getattr(b.pumpset, verb), local, *args)
		if not ok:
			failed.append((b.label, local))
	return failed


def _wait(stop, seconds):
	"""Sleep, returning True if asked to stop."""
	return stop.wait(seconds) if stop is not None else (time.sleep(seconds) or False)


def deep_clean(pool, numbers, base=0.5, cycles=5, fwd_s=FWD_S, rev_s=REV_S,
			   gap_s=GAP_S, mult=MULT, stop=None, emit=None):
	"""Run the deep-clean sequence on pool pumps `numbers`. Returns the number
	of cycles completed. The test runs are always stopped on the way out."""
	targets = _targets(pool, numbers)
	if not targets:
		return 0
	stop = stop or threading.Event()
	base = min(1.0, max(0.0, float(base)))
	back = min(1.0, base * float(mult))
	done = 0
	try:
		for i in range(int(cycles)):
			for speed, direction, hold in ((base, +1, fwd_s), (0.0, +1, gap_s),
										   (back, -1, rev_s), (0.0, +1, gap_s)):
				if speed > 0:
					bad = _all(targets, "run_test", speed, direction)
				else:
					bad = _all(targets, "stop_test")
				if bad and emit:
					emit("deep clean: no answer from {}".format(bad))
				if _wait(stop, hold):
					return done
			done = i + 1
			if emit:
				emit("deep clean: cycle {}/{}".format(done, cycles))
		return done
	finally:
		_all(targets, "stop_test")
