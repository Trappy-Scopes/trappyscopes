"""Free-flow pump calibration: about 10 minutes for up to four pumps.

AI Generated -- written by Claude (Anthropic), 2026-12-09.

Every time a head is opened and its tubing re-seated, its flow changes. This
measures it without any load (no chip, no restriction), so the deck can make
the same % give the same mL/min on every pump.

	1. tubing in each head, its outlet in a measuring cylinder
	2. prime: every selected pump runs at PRIME_SPEED until you press Enter
	   (tubes full, no air), then stops
	3. three runs, all selected pumps together, RUN_S (120 s) each, at the
	   bottom, middle and top of each pump's own safe range; a long beep marks
	   the end of each run
	4. after each run, type the mL each pump moved
	5. a line is fitted per pump (mL/min vs speed) and stored on the pump's
	   shelf with the head it was taken with; the bands are recomputed and
	   pushed -- the deck's % now means mL/min, the same on every pump

	exec(open("scripts/pumps/pump_calibration.py").read())
	connect()                     # if not connected yet (the deck script's)
	calibrate([1, 2, 3, 4])       # pool numbers, as on the deck
	calibration_table()           # what is stored, per pump
	finish_calibration()          # close the calibration record

With PUMPS_SIMULATED = True before the exec it rehearses on simulated boards,
offering each simulated volume as the default answer.

author: Yatharth Bhasin
date: 09-December-2026
licence: MIT Licence
"""

import time

from rich.console import Console
from rich.table import Table

from expframework.experiment import Experiment
from actuators.pumps import calibration as cal
from actuators.pumps.pool import board_shelf

## ---------------------------------------------------------------- settings
RUN_S = 120             ## per run; the three runs are 6 min
RUNS = 3                ## bottom, middle(s), top of each pump's safe range
PRIME_SPEED = 1.0
MAX_PUMPS = 4           ## what fits in ~10 min with the reading in between
STAGGER_S = 0.15        ## between starts (and stops): no four heads at once
END_BEEP_MS = 600

## Load the deck's control script once (connect(), POOL, BOARDS ...), unless
## this namespace already has it -- e.g. the deck is open in this CLI.
if "POOL" not in globals():
	if globals().get("PUMPS_SIMULATED"):
		exec(open("scripts/pumps/pump_deck_test.py").read().replace("\ndeck()\n", "\n"))
	else:
		exec(open("scripts/pumps/pump_deck_control.py").read())

cal_exp = None
_CON = Console()


def _say(msg):
	_CON.print(msg)


def _targets(numbers):
	out = []
	for n in numbers:
		where = POOL.locate(n)
		if len(where) != 1 or n == POOL.AIR:
			raise ValueError("pump {} is not a single perfusion pump in the pool".format(n))
		out.append((n,) + where[0])
	return out


def _dirs(targets):
	"""Each pump's saved direction, from its board."""
	out = {}
	for n, b, local in targets:
		ok, st = b.link.call("state", b.pumpset.state)
		st = dict((int(k), v) for k, v in (st or {}).items()) if ok else {}
		out[n] = int((st.get(local) or {}).get("dir", 1) or 1)
	return out


def _start(targets, speeds, dirs):
	for i, (n, b, local) in enumerate(targets):
		if i:
			time.sleep(STAGGER_S)
		b.link.call("run_test", b.pumpset.run_test, local, speeds[n], dirs[n])


def _stop(targets):
	for i, (n, b, local) in enumerate(targets):
		if i:
			time.sleep(STAGGER_S)
		b.link.call("stop_test", b.pumpset.stop_test, local)


def _beep(targets, ms):
	for b in {id(b): b for _, b, _ in targets}.values():
		b.link.call("beep", b.pumpset.beep, ms)


def _sim_volume(b, local):
	try:
		return float(b.pumpset.inner[local].volume_ml())
	except Exception:
		return None


def _ask_ml(name, default=None):
	hint = " [{:.2f}]".format(default) if default is not None else ""
	while True:
		raw = input("  {} mL moved{}: ".format(name, hint)).strip()
		if not raw and default is not None:
			return default
		if not raw:
			return None
		try:
			return float(raw)
		except ValueError:
			_say("[red]a number of mL, e.g. 3.4 -- or Enter to skip this pump[/]")


def _countdown(seconds):
	end = time.monotonic() + seconds
	while True:
		left = end - time.monotonic()
		if left <= 0:
			break
		print("\r  {:4.0f} s left ".format(left), end="", flush=True)
		time.sleep(min(1.0, left))
	print("\r  done.         ")


def calibrate(numbers, run_s=None, note=""):
	"""Calibrate pool pumps `numbers` (up to MAX_PUMPS) together."""
	global cal_exp
	if POOL is None:
		_say("[red]Run connect() first.[/]")
		return None
	numbers = list(numbers)
	if len(numbers) > MAX_PUMPS:
		_say("[red]At most {} pumps per procedure[/] -- the run is sized for "
			 "~10 min.".format(MAX_PUMPS))
		return None
	run_s = float(run_s or RUN_S)
	targets = _targets(numbers)
	dirs = _dirs(targets)
	safe = dict((n, POOL.safe(b, l)) for n, b, l in targets)
	speeds = dict((n, cal.run_speeds(safe[n], RUNS)) for n in numbers)
	name = dict((n, b.name(l)) for n, b, l in targets)
	sim = bool(globals().get("SIMULATED"))

	cal_exp = Experiment.Construct(["pump", "calibration"], user=True, eid=True,
								   date=True, time=True, scopeid=True)
	cal_exp.new_measurementstream("runs", measurements=[
		"pump", "name", "head", "run", "speed", "duration_s", "ml", "ml_per_min"])
	cal_exp.attribs.update({"simulated": sim, "run_s": run_s, "runs": RUNS,
							"pumps": [{"pump": n, "name": name[n], "head": b.head(l),
									   "safe": list(safe[n]), "dir": dirs[n]}
									  for n, b, l in targets],
							"note": note})

	table = Table(title="calibration plan ({} runs x {:.0f} s)".format(RUNS, run_s))
	for col in ("pump", "name", "head", "dir", "speeds"):
		table.add_column(col)
	for n, b, l in targets:
		table.add_row(str(n), name[n], b.head(l), "REV" if dirs[n] < 0 else "fwd",
					  " / ".join("{:.3f}".format(s) for s in speeds[n]))
	_CON.print(table)

	input("Tubing in, outlets in the cylinders. Enter to PRIME at {} ".format(PRIME_SPEED))
	_start(targets, dict((n, PRIME_SPEED) for n in numbers), dirs)
	input("  priming... Enter when every tube is full and bubble-free ")
	_stop(targets)
	cal_exp.log("prime", attribs={"pumps": numbers})

	runs = dict((n, []) for n in numbers)
	for k in range(RUNS):
		step = dict((n, speeds[n][k]) for n in numbers)
		input("\nRun {}/{}: empty or note the cylinders, then Enter to start "
			  "({})".format(k + 1, RUNS, ", ".join("P{} {:.3f}".format(n, step[n])
													for n in numbers)))
		before = dict((n, _sim_volume(b, l)) for n, b, l in targets) if sim else {}
		_start(targets, step, dirs)
		_countdown(run_s)
		_stop(targets)
		_beep(targets, END_BEEP_MS)
		for n, b, l in targets:
			default = None
			if sim and before.get(n) is not None:
				default = round(_sim_volume(b, l) - before[n], 3)
			ml = _ask_ml("P{} {}".format(n, name[n]), default)
			runs[n].append((step[n], ml))
			cal_exp.mstreams["runs"](pump=n, name=name[n], head=b.head(l), run=k + 1,
									 speed=step[n], duration_s=run_s, ml=ml,
									 ml_per_min=None if ml is None else ml / run_s * 60.0)
		cal_exp.__save__()

	result = Table(title="fits (mL/min = slope x speed + intercept)")
	for col in ("pump", "name", "slope", "intercept", "r2", "min-max mL/min"):
		result.add_column(col)
	for n, b, l in targets:
		pts = cal.points(runs[n], run_s)
		rec = cal.record(pts, run_s, b.head(l), safe[n], note=note)
		shelf = POOL.shelf(b, l)
		if shelf is not None:
			cal.add(shelf, rec)
			try:
				shelf.sync()
			except Exception:
				pass
		if rec["fit"]:
			lo, hi = cal.flow(rec["fit"], safe[n][0]), cal.flow(rec["fit"], safe[n][1])
			result.add_row(str(n), name[n], "{:.2f}".format(rec["fit"][0]),
						   "{:.3f}".format(rec["fit"][1]), "{:.3f}".format(rec["r2"]),
						   "{:.2f}-{:.2f}".format(lo, hi))
		else:
			result.add_row(str(n), name[n], "[red]no fit[/]", "", "", "")
		cal_exp.attribs.setdefault("fits", {})[str(n)] = {
			"name": name[n], "fit": list(rec["fit"]) if rec["fit"] else None,
			"r2": rec["r2"], "points": [list(p) for p in pts]}
	_CON.print(result)

	## the new bands: same % = same mL/min across the calibrated pumps
	_build(dict((k, v) for k, v in POOL.skipped.items() if v), [b.label for b in POOL.air])
	push_envelope()
	pump_map()
	cal_exp.attribs["bands"] = _bands_record()
	cal_exp.__save__()
	_say("[green]Stored.[/] finish_calibration() closes the record.")
	return cal_exp.attribs.get("fits")


def calibration_table():
	"""What each pump's shelf holds: its latest usable calibration."""
	table = Table(title="pump calibrations")
	for col in ("pump", "name", "head", "when", "fit", "r2", "safe"):
		table.add_column(col)
	for g, (b, l) in sorted(POOL._map.items()):
		rec = POOL.calibration(b, l)
		table.add_row(str(g), b.name(l), b.head(l),
					  rec["when"] if rec else "[dim]uncalibrated[/]",
					  "{:.2f}, {:.3f}".format(*rec["fit"]) if rec else "",
					  "{:.3f}".format(rec["r2"]) if rec and rec.get("r2") is not None else "",
					  "{}-{}".format(*POOL.safe(b, l)))
	_CON.print(table)


def finish_calibration():
	if cal_exp is not None:
		cal_exp.close()
	_say("[green]Calibration record closed.[/]")


_say("[bold]pump_calibration[/bold] -- connect() -> calibrate([1, 2, 3, 4]) -> "
	 "finish_calibration()")
