"""Free-flow pump calibration: about 10 minutes for up to four pumps.

AI Generated -- written by Claude (Anthropic), 2026-12-09.

Every time a head is opened and its tubing re-seated, its flow changes. This
measures it without any load (no chip, no restriction), so the deck can make
the same % give the same mL/min on every pump.

	1. tubing in each head, its outlet in a measuring cylinder
	2. PRIME: every selected pump runs at PRIME_SPEED until stopped
	   (tubes full, no air)
	3. three runs, all selected pumps together, RUN_S (120 s) each, at the
	   bottom, middle and top of each pump's own safe range; a long beep marks
	   the end of each run
	4. after each run, each cylinder's READING -- cumulative: empty the
	   cylinders once after priming, then do not empty them between runs;
	   each run's volume is its reading minus the one before
	5. REVIEW: each pump's three points and fitted line; ACCEPT or REJECT.
	   ACCEPT: a line per pump (mL/min vs speed) is stored on the pump's shelf
	   with the head it was taken with; the bands are recomputed and pushed --
	   the deck's % now means mL/min, the same on every pump

	exec(open("scripts/pumps/pump_calibration.py").read())
	connect()                     # if not connected yet (the deck script's)
	cal_deck()                    # the touch deck -- or cal_deck([1, 2, 3, 4])
	calibrate([1, 2, 3, 4])       # the same, typed at the prompt
	calibration_table()           # what is stored, per pump

The deck and calibrate() share one CalibrationRun (CAL): leave the deck mid-way
and cal_deck() carries on where it was. Each calibration is one experiment,
made at the first PRIME or RUN and closed by ACCEPT, REJECT or RESET; it
records which.

With PUMPS_SIMULATED = True before the exec it rehearses on simulated boards;
each run's simulated volume is filled in for you.

author: Yatharth Bhasin
date: 09-December-2026
licence: MIT Licence
"""

import time

from rich.console import Console
from rich.table import Table

from expframework.experiment import Experiment
from actuators.pumps import calibration as cal
from actuators.pumps.calrun import CalibrationRun
from actuators.pumps.caldeck import open_cal_deck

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

CAL = None
_CON = Console()


def _say(msg, level="info"):
	_CON.print("[red]{}[/]".format(msg) if level == "error" else msg)


def _cal_exp():
	return Experiment.Construct(["pump", "calibration"], user=True, eid=True,
								date=True, time=True, scopeid=True)


def _after_store():
	"""Rebuild the pool with the new fits, push the bands to the boards."""
	_build(dict((k, v) for k, v in POOL.skipped.items() if v), [b.label for b in POOL.air])
	push_envelope()
	if CAL is not None:
		CAL.pool = POOL
	return _bands_record()


def _cal(numbers=None):
	"""The shared CalibrationRun, made on first use, on the current POOL."""
	global CAL
	if POOL is None:
		_say("Run connect() first.", "error")
		return None
	if CAL is None:
		CAL = CalibrationRun(POOL, runs=RUNS, run_s=RUN_S, prime_speed=PRIME_SPEED,
							 stagger_s=STAGGER_S, end_beep_ms=END_BEEP_MS,
							 max_pumps=MAX_PUMPS, sim=bool(globals().get("SIMULATED")),
							 make_exp=_cal_exp, after_store=_after_store, emit=_say)
	CAL.pool = POOL
	if numbers is not None:
		numbers = list(numbers)
		if len(numbers) > MAX_PUMPS:
			raise ValueError("at most {} pumps per calibration".format(MAX_PUMPS))
		if CAL.locked():
			_say("A calibration is under way -- CAL.reset() to pick other pumps.", "error")
		else:
			for i in range(MAX_PUMPS):
				CAL.set_slot(i, None)
			for i, n in enumerate(numbers):
				CAL.set_slot(i, n)
	return CAL


def cal_deck(numbers=None):
	"""The calibration touch deck. Pumps stop when it closes; volumes stay."""
	run = _cal(numbers)
	if run is None:
		return None
	try:
		return open_cal_deck(run)
	finally:
		run.emit = _say


def _ask_ml(name, default=None):
	hint = " [{:.2f}]".format(default) if default is not None else ""
	while True:
		raw = input("  {} cylinder reading, mL{}: ".format(name, hint)).strip()
		if not raw and default is not None:
			return default
		if not raw:
			return None
		try:
			return float(raw)
		except ValueError:
			_say("a number of mL, e.g. 3.4 -- or Enter to skip this pump", "error")


def _wait(run):
	while run.busy():
		left = run.seconds_left()
		if left is not None:
			print("\r  {:4.0f} s left ".format(left), end="", flush=True)
		time.sleep(0.5)
	print("\r  done.         ")


def calibrate(numbers, run_s=None, note=""):
	"""The same calibration as the deck, typed at the prompt. Ctrl-C stops."""
	run = _cal()
	if run is None:
		return None
	if run.locked():
		run.reset()
	_cal(numbers)
	if run_s is not None:
		run.set_run_s(run_s)
	run.note = note
	plan = Table(title="calibration plan ({} runs x {:.0f} s)".format(run.runs, run.run_s))
	for col in ("pump", "name", "head", "speeds"):
		plan.add_column(col)
	for n in run.pumps():
		plan.add_row(str(n), run.name(n), run.head(n),
					 " / ".join("{:.3f}".format(s) for s in run.speeds(n)))
	_CON.print(plan)
	try:
		input("Tubing in, outlets in the cylinders. Enter to PRIME at {} ".format(PRIME_SPEED))
		run.prime()
		input("  priming... Enter when every tube is full and bubble-free ")
		run.stop()
		run.join()
		for k in range(run.runs):
			input("\nRun {}/{}: {}, then Enter to start ".format(
				k + 1, run.runs, "EMPTY the cylinders" if k == 0
				else "leave the cylinders as they are"))
			run.run_next()
			_wait(run)
			if run.done <= k:
				_say("run {} was cut short -- calibrate() again to restart".format(k + 1),
					 "error")
				return None
			for n in run.pumps():
				while True:
					try:
						run.set_ml(n, k, _ask_ml("P{} {}".format(n, run.name(n)),
												 run.volume(n, k)))
						break
					except ValueError as err:
						_say(str(err), "error")
	except KeyboardInterrupt:
		run.stop()
		run.join()
		_say("stopped -- the volumes so far stay in CAL; cal_deck() carries on", "error")
		return None
	show_fits(run)
	if input("Accept and store these fits? [y/N] ").strip().lower() not in ("y", "yes"):
		run.reject("rejected at the prompt")
		return None
	fits = run.accept()
	pump_map()
	return fits


def show_fits(run=None):
	"""Each pump's three points (mL/min vs speed) and its fitted line."""
	run = run or CAL
	for n in run.pumps():
		rec = run.fit(n)
		_CON.print("[bold]P{} {}[/bold]  {}".format(
			n, run.name(n), "slope {:.2f} mL/min per unit speed, r² {:.3f}".format(
				rec["fit"][0], rec["r2"] or 0) if rec and rec["fit"] else "no fit"))
		for line in cal.text_plot(rec["points"] if rec else [], rec["fit"] if rec else None,
								  width=50, height=8, x_range=run.safe(n)):
			print("   " + line)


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
	"""Stop the pumps and close an unsaved calibration's record."""
	if CAL is not None:
		CAL.reset()
	_say("[green]Calibration closed.[/]")


_say("[bold]pump_calibration[/bold] -- connect() -> cal_deck() (touch) or "
	 "calibrate([1, 2, 3, 4]) (typed)")
