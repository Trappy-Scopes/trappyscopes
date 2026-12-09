"""How much current do the pump heads draw -- is a 2.8 A USB-C supply enough?

AI Generated -- written by Claude (Anthropic), 2026-12-09.

Each USB-C supply feeds up to two DRV8833 boards (four heads). A head runs at
a few hundred mA, but takes several times that for milliseconds when it
starts or stalls. If four heads on one supply start together, the 5 V rail
can dip below the DRV8833's ~2.7 V cutoff and the bridges drop out. This
script measures it, with a multimeter in series with ONE supply's 5 V line
(A range, MIN/MAX mode if the meter has it).

	connect()        find the pump boards (or SIM = True to rehearse)
	supplies()       show / edit which pumps share a supply (SUPPLIES below)
	run_head(n)      one head: steady current at TEST_SPEED, then a short stall
	run_all_heads()  every head on the chosen supply, one at a time
	run_starts(s)    every head on supply `s`: all at once, then staggered --
	                 did anything drop out?
	report()         per supply: worst-case start-up sum vs BUDGET_A
	finish()         stop everything, save and close the record

Everything is typed in at the console; nothing is guessed. Readings go to the
experiment's "current" measurement stream.

Safety: a stall is held for STALL_S (2 s) at most and then released by the
script. The DRV8833 limits its own current, so a stall cannot cook it, but do
not hold a head for longer than that.

author: Yatharth Bhasin
date: 09-December-2026
licence: MIT Licence
"""

import time

from rich.console import Console
from rich.table import Table

from hive.assembly import ScopeAssembly, DeviceNode
from expframework.experiment import Experiment
from actuators.pumps.pool import PumpBoard, PumpPool, FirmwareTooOld

## ---------------------------------------------------------------- settings
SIM = False             ## True: simulated boards, same prompts
TEST_SPEED = 1.0        ## the speed the steady current is read at
RUN_S = 6               ## steady run before the reading is asked for
STALL_S = 2.0           ## stall hold, released by the script
STAGGER_S = 0.15        ## the deck's stagger between test starts
BUDGET_A = 2.5          ## what one supply should see at most, with margin
SUPPLY_A = 2.8          ## what the supply is rated for

## Which pumps share a USB-C supply: {supply name: [(board label, local), ...]}.
## None = worked out by supplies(): on the 8ch boards 1+2 (pumps 1-4) and
## 3+4 (pumps 5-8) each have one; any other board has its own. Air pumps run
## from their own 5-6 V supply and are left out.
SUPPLIES = None

## ---------------------------------------------------------------- state
scope = None
exp = None
POOL = None
CONSOLE = Console()
READINGS = {}           ## (label, local) -> {"run_a": x, "stall_a": y}


def emit(msg):
	CONSOLE.print(msg)


def _ask_float(prompt):
	"""A number from the console, or None if left blank."""
	while True:
		raw = input(prompt).strip()
		if not raw:
			return None
		try:
			return float(raw)
		except ValueError:
			emit("[red]a number in amps, e.g. 0.42 -- or Enter to skip[/]")


def _ask_yes(prompt):
	return input(prompt + " [y/N] ").strip().lower().startswith("y")


## ---------------------------------------------------------------- setup
def connect():
	"""Find the pump boards and open the record."""
	global scope, exp, POOL
	scope = ScopeAssembly.current
	boards = []
	if SIM:
		from actuators.pumps.simulated import sim_board
		boards = [PumpBoard.from_info(r, ps.info(), ps)
				  for r, ps in (("8ch", sim_board("8ch")), ("2ch", sim_board("2ch")))]
	else:
		for name, node in scope.tree.items():
			if not isinstance(node, DeviceNode) or "pumpset" not in node:
				continue
			try:
				b = PumpBoard.probe(name, node.device, node=node)
			except FirmwareTooOld as err:
				emit("[red]{}[/]".format(err))
				continue
			if b is not None:
				boards.append(b)
	if not boards:
		emit("[red]No pump board found.[/]")
		return None
	POOL = PumpPool(boards, air=(), statedir=None, beep_ms=0)
	exp = Experiment.Construct(["pump", "current", "test"], user=True, eid=True,
							   date=True, time=True, scopeid=True)
	exp.new_measurementstream("current", measurements=[
		"supply", "board", "local", "name", "test", "speed", "amps", "dropped_out"])
	exp.attribs.update({"simulated": SIM, "test_speed": TEST_SPEED, "stall_s": STALL_S,
						"stagger_s": STAGGER_S, "budget_a": BUDGET_A,
						"supply_rating_a": SUPPLY_A,
						"pump_map": POOL.pump_map()})
	supplies()
	emit("[green]Ready.[/] Meter in series with ONE supply's 5 V. "
		 "run_all_heads(\"<supply>\") -> run_starts(\"<supply>\") -> report()")
	return POOL


def supplies():
	"""Which pumps share a supply. Edit SUPPLIES above to override."""
	global SUPPLIES
	if SUPPLIES is None:
		SUPPLIES = {}
		for b in POOL.boards:
			if b.rig == "8ch":
				SUPPLIES["{} 1-4".format(b.label)] = [(b.label, n) for n in b.numbers if n <= 4]
				SUPPLIES["{} 5-8".format(b.label)] = [(b.label, n) for n in b.numbers if n > 4]
			else:
				SUPPLIES[b.label] = [(b.label, n) for n in b.numbers]
	table = Table(title="supplies")
	table.add_column("supply")
	table.add_column("pumps")
	for s, pumps in SUPPLIES.items():
		table.add_row(s, ", ".join("{} {}".format(l, n) for l, n in pumps))
	CONSOLE.print(table)
	if exp is not None:
		exp.attribs["supplies"] = dict((s, [list(p) for p in v]) for s, v in SUPPLIES.items())
	return SUPPLIES


def _board(label):
	for b in POOL.boards:
		if b.label == label:
			return b
	raise KeyError(label)


def _supply_of(label, local):
	for s, pumps in SUPPLIES.items():
		if (label, local) in pumps:
			return s
	return "?"


def _run(label, local, speed):
	b = _board(label)
	ok, _ = b.link.call("run_test", b.pumpset.run_test, local, speed, +1)
	return ok


def _stop(label=None, local=None):
	for b in POOL.boards:
		if label is None or b.label == label:
			b.link.call("stop_test", b.pumpset.stop_test, local)


def _record(label, local, test, amps, speed=TEST_SPEED, dropped=None):
	b = _board(label)
	exp.mstreams["current"](supply=_supply_of(label, local), board=label, local=local,
							name=b.name(local), test=test, speed=speed, amps=amps,
							dropped_out=dropped)


## ---------------------------------------------------------------- the tests
def run_head(label, local):
	"""One head: steady current at TEST_SPEED, then a short stall."""
	name = _board(label).name(local)
	emit("\n[bold]{}[/bold] ({} {}) -- tubing in the head as in use".format(name, label, local))
	input("  Enter to start it at {} ".format(TEST_SPEED))
	if not _run(label, local, TEST_SPEED):
		emit("[red]  did not start -- check the link[/]")
		return None
	time.sleep(RUN_S)
	run_a = _ask_float("  steady current, A (Enter = skip): ")
	_record(label, local, "run", run_a)
	stall_a = None
	if _ask_yes("  stall test: hold the rotor, then Enter -- released after {} s. Do it?".format(
			STALL_S)):
		input("  holding? Enter ")
		time.sleep(STALL_S)
		_stop(label, local)
		stall_a = _ask_float("  highest current while stalled (meter MAX), A: ")
		_record(label, local, "stall", stall_a)
	_stop(label, local)
	READINGS[(label, local)] = {"run_a": run_a, "stall_a": stall_a}
	exp.__save__()
	return READINGS[(label, local)]


def run_all_heads(supply=None):
	"""Every head on `supply` (all of them if None), one at a time."""
	pumps = SUPPLIES[supply] if supply else [p for v in SUPPLIES.values() for p in v]
	for label, local in pumps:
		run_head(label, local)
	return report()


def run_starts(supply):
	"""All heads on one supply started at once, then staggered. Watch the
	pumps: did any stop, or a board drop off?"""
	pumps = SUPPLIES[supply]
	results = {}
	for test, stagger in (("start_together", 0.0), ("start_staggered", STAGGER_S)):
		emit("\n[bold]{}[/bold]: {} heads on {}, {}".format(
			test, len(pumps), supply, "all at once" if not stagger else
			"{:.0f} ms apart".format(stagger * 1000)))
		input("  meter on MAX, reset it; Enter to start ")
		for i, (label, local) in enumerate(pumps):
			if i and stagger:
				time.sleep(stagger)
			_run(label, local, TEST_SPEED)
		time.sleep(RUN_S)
		peak = _ask_float("  meter MAX, A (Enter = skip): ")
		steady = _ask_float("  current now, all running, A: ")
		dropped = _ask_yes("  did any pump stop or stutter, or a board drop off?")
		_stop()
		alive = [b.label for b in POOL.boards if b.link.call("state", b.pumpset.state)[0]]
		for label, local in pumps:
			_record(label, local, test, peak, dropped=dropped)
		results[test] = {"peak_a": peak, "steady_a": steady, "dropped_out": dropped,
						 "boards_answering": alive}
		emit("  boards answering afterwards: {}".format(", ".join(alive) or "[red]none[/]"))
	exp.attribs.setdefault("starts", {})[supply] = results
	exp.__save__()
	return results


def report():
	"""Per supply: the steady sum and the worst case (every head stalled or
	starting at once), against BUDGET_A."""
	table = Table(title="supplies vs {} A budget ({} A rated)".format(BUDGET_A, SUPPLY_A))
	for col in ("supply", "heads", "measured", "steady sum A", "worst case A", "verdict"):
		table.add_column(col)
	summary = {}
	for s, pumps in SUPPLIES.items():
		got = [READINGS[p] for p in pumps if p in READINGS]
		run = sum(r["run_a"] or 0.0 for r in got)
		worst = sum((r["stall_a"] or r["run_a"] or 0.0) for r in got)
		if len(got) < len(pumps) and got:
			## scale up for heads not measured yet, from the mean of those that were
			worst = worst / len(got) * len(pumps)
			run = run / len(got) * len(pumps)
		verdict = ("-" if not got else "[green]ok[/]" if worst <= BUDGET_A else
				   "[yellow]stagger needed[/]" if run <= BUDGET_A else "[red]too much[/]")
		table.add_row(s, str(len(pumps)), str(len(got)), "{:.2f}".format(run),
					  "{:.2f}".format(worst), verdict)
		summary[s] = {"heads": len(pumps), "measured": len(got),
					  "steady_sum_a": round(run, 3), "worst_case_a": round(worst, 3)}
	CONSOLE.print(table)
	if exp is not None:
		exp.attribs["current_report"] = summary
		exp.attribs["readings"] = dict(("{} {}".format(*k), v) for k, v in READINGS.items())
		exp.__save__()
	return summary


def finish():
	"""Stop every test run, save and close the record."""
	if POOL is not None:
		_stop()
	if exp is not None:
		report()
		exp.close()
	emit("[green]Done.[/]")


emit("[bold]pump_current_test[/bold] -- connect() -> run_all_heads(supply) -> "
	 "run_starts(supply) -> finish()")
