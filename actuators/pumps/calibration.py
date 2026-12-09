"""Free-flow calibration of peristaltic heads, and the % scale built from it.

AI Generated -- written by Claude (Anthropic), 2026-12-09.

A head's flow depends on how its tubing sits in it, so it changes every time a
head is opened. The calibration is quick on purpose
(scripts/pumps/pump_calibration.py): prime, then run the selected pumps
together at the bottom, middle and top of each pump's safe range for 120 s
each, and type in the mL each one moved into its measuring cylinder.

	fit([(speed, ml_per_min), ...])      -> (slope, intercept), mL/min = slope*s + b

From the fits of the pumps in use:

	common_range(pumps)  -> (Fmin, Fmax), the flow every one of them can reach
	                        inside its own safe range
	bands(pumps)         -> {n: (s_lo, s_hi)}, the speeds that give Fmin..Fmax
	                        on each pump

Pushed to the boards as their limits, the board's level % then means the same
mL/min on every calibrated pump: 0 % = Fmin, 100 % = Fmax. A pump with no
(current) calibration keeps its safe range and is shown as "uncal".

Records live on each pump's own shelf (the pump's name, e.g. pump3_8ch) under
"calibration": a list, newest last. A record is used only while the head it
was taken with is the head the board reports.
"""

import datetime

MIN_POINTS = 2


def fit(points):
	"""Least-squares line through [(speed, ml_per_min)]. None if it cannot be
	fitted (fewer than two speeds, or a flat/negative slope)."""
	pts = [(float(s), float(f)) for s, f in points if s is not None and f is not None]
	if len(set(s for s, _ in pts)) < MIN_POINTS:
		return None
	n = len(pts)
	sx = sum(s for s, _ in pts)
	sy = sum(f for _, f in pts)
	sxx = sum(s * s for s, _ in pts)
	sxy = sum(s * f for s, f in pts)
	den = n * sxx - sx * sx
	if den == 0:
		return None
	slope = (n * sxy - sx * sy) / den
	intercept = (sy - slope * sx) / n
	if slope <= 0:
		return None
	return (slope, intercept)


def r_squared(points, line):
	pts = [(float(s), float(f)) for s, f in points]
	if not pts or line is None:
		return None
	mean = sum(f for _, f in pts) / len(pts)
	ss_tot = sum((f - mean) ** 2 for _, f in pts)
	ss_res = sum((f - (line[0] * s + line[1])) ** 2 for s, f in pts)
	return 1.0 if ss_tot == 0 else 1.0 - ss_res / ss_tot


def flow(line, speed):
	"""mL/min at a unit speed."""
	return line[0] * float(speed) + line[1]


def speed_for(line, ml_per_min):
	"""Unit speed that gives ml_per_min."""
	return (float(ml_per_min) - line[1]) / line[0]


def run_speeds(safe, k=3):
	"""The calibration speeds for a safe range: bottom, middle(s), top."""
	lo, hi = float(safe[0]), float(safe[1])
	if k < 2:
		return [round((lo + hi) / 2, 4)]
	return [round(lo + (hi - lo) * i / (k - 1), 4) for i in range(k)]


def points(runs, duration_s):
	"""[(speed, mL)] measured over duration_s -> [(speed, mL/min)]."""
	minutes = float(duration_s) / 60.0
	return [(float(s), float(ml) / minutes) for s, ml in runs if ml is not None]


def common_range(pumps):
	"""(Fmin, Fmax) every pump reaches inside its own safe range, or None.

	pumps: {n: (line, (lo, hi))}.
	"""
	if not pumps:
		return None
	f_lo = max(max(flow(line, safe[0]), 0.0) for line, safe in pumps.values())
	f_hi = min(flow(line, safe[1]) for line, safe in pumps.values())
	if f_hi <= f_lo:
		return None
	return (f_lo, f_hi)


def bands(pumps, common=None):
	"""{n: (s_lo, s_hi)} -- each pump's speeds for the common flow range,
	clamped into its safe range. {} when there is no common range."""
	common = common or common_range(pumps)
	if common is None:
		return {}
	out = {}
	for n, (line, safe) in pumps.items():
		lo = min(max(speed_for(line, common[0]), safe[0]), safe[1])
		hi = min(max(speed_for(line, common[1]), safe[0]), safe[1])
		out[n] = (round(lo, 4), round(hi, 4))
	return out


def flow_at_percent(common, pct):
	"""mL/min at a level % on the common scale."""
	return common[0] + (common[1] - common[0]) * float(pct) / 100.0


## ---------------------------------------------------------------- records
def record(points_, duration_s, head, safe, note=""):
	"""One calibration as stored on a pump's shelf."""
	line = fit(points_)
	return {"when": datetime.datetime.now().isoformat(timespec="seconds"),
			"head": head, "safe": tuple(safe), "duration_s": duration_s,
			"points": [tuple(p) for p in points_],
			"fit": line, "r2": r_squared(points_, line) if line else None,
			"note": note}


def latest(shelf, head=None):
	"""The newest usable calibration on a shelf, or None.

	A record taken with another head is stale -- the head was swapped -- and
	is never used. Records stay on the shelf as history.
	"""
	if shelf is None:
		return None
	try:
		history = list(shelf.get("calibration", []) or [])
	except Exception:
		return None
	for rec in reversed(history):
		if not rec.get("fit"):
			continue
		if head is not None and rec.get("head") not in (None, head):
			return None
		return rec
	return None


def add(shelf, rec, keep=50):
	"""Append a record to a shelf's history (newest last)."""
	history = list(shelf.get("calibration", []) or [])
	history.append(rec)
	shelf["calibration"] = history[-keep:]
	return rec
