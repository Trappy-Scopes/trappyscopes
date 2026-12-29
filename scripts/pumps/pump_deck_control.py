"""Drive every pump Pico on the scope from one touchscreen deck. REAL PUMPS.

AI Generated -- written by Claude (Anthropic), 2026-12-02; reworked 2026-12-09
for pico_firmware's pump tables (76b6ea8) and the scope's device trees. The
rehearsal twin, scripts/pumps/pump_deck_test.py, runs THIS file against
simulated boards.

Every pump Pico runs one of pico_firmware's pump circuits (2ch Kitronik, 4ch or
8ch DRV8833). Each is its own subtree on the scope (scope.tree["<pico>"]), so
two boards' `pumpset` and `buzzer` never overwrite each other. connect() finds
them in mount order -- the order of devices: in trappyconfig.yaml -- and numbers
their perfusion pumps 1..n across all boards (actuators/pumps/pool.py). The air
pump is AIR, not numbered: it goes to the board(s) named in AIR, all at once;
none means mains.

	create_exp()     make the experiment record
	connect()        find the pump boards, push bands and envelope, preflight
	select()         OPTIONAL: pick pumps, air ports and direction (saved on the
	                 boards), test every mounted pump (FWD / REV), then the deck
	clean()          the same selection screen, then the cleaning deck: timed
	                 steps (water, tween 20, water, ...), START ALL / STOP ALL
	deck()           the deck: POWER / PULSE (mL/min or speed, %, #pulses) /
	                 clr / SPD+ / SPD-
	status()         one-shot table
	stop()           stop the pumps, close the record
	panic()          stop everything, now, no questions

	air("4ch")       which board's air port has the head;  air()  = mains
	pump_map()       pool number -> board, local number, name, head
	bands()          each pump's band: calibrated (same % = same mL/min) or safe
	set_safe(3, 0.05, 0.2)  change pump 3's safe range (its shelf), re-push
	test("fwd", 0.2) / test("stop")   the select() test from the console
	deep_clean([1, 2], base=0.5, cycles=5)  /  stop_clean()
	link();  resume();  reset_board("8ch")
	bleach_clean() / media_aeration()  log a marker phase; (False) logs its end

The board keeps the last state each pump was set to -- modes, speed, direction
-- and its limits, across a power cycle. The host keeps everything else on
each pump's shelf (its name, e.g. pump3_8ch): head, safe range, selection,
direction and calibration (scripts/pumps/pump_calibration.py). Nothing on
the screen's thread touches a serial link. Every command beeps on the board
that took it.

author: Yatharth Bhasin
date: 02-December-2026
licence: MIT Licence
"""

import logging as log
import queue
import threading
import time

from rich.console import Console
from rich.table import Table

from hive.assembly import ScopeAssembly
from expframework.experiment import Experiment

from actuators.pumps import Dashboard, parse_line
from actuators.pumps import envelope as env
from actuators.pumps import calibration as cal
from actuators.pumps.cleaning import deep_clean as _deep_clean
from actuators.pumps.remote import hard_reset
from actuators.pumps.pool import (PumpBoard, PumpPool, FirmwareTooOld, selection_rows,
								  preview, save_selection, load_selection, reverse_sets,
								  board_reverse, is_pump_circuit, BuzzerBlink,
								  STATEDIR as _STATEDIR)
from actuators.pumps.cleandeck import CleanRun, open_clean_deck
from actuators.pumps.pumpdeck import PumpDeck, open_deck, columns, select_pumps

## ---------------------------------------------------------------- settings
## Perfusion, every board type: fast 0.5; pulses 5 s on / 55 s off; no kick (a
## pressure transient into the chip). The pulse BAND is not set here: each
## pump gets its calibrated band (same % = same mL/min) or its safe range,
## from its shelf -- see bands(). The pulse SPEED is not pushed either: the
## board keeps the last one set.
## Air: the DFR0523 -- a torque floor near 0.5, so it is never turned down.
PERFUSION = {"fast_speed": 0.5, "pulse_duty": (5, 55),
			 "continuous": False, "kick": (0.0, 0)}
AIRPUMP   = {"fast_speed": 1.0, "continuous": True, "kick": (1.0, 1000)}

## Direction is saved on the boards and chosen in select(). None keeps what the
## boards have; {"8ch": "all"} or {"8ch": [1, 2, "air"]} forces it on connect().
REVERSE = None
AIR     = ("8ch",)                  ## air ports with a head on them; () = mains
SKIP    = {}                        ## e.g. {"8ch": (5, 6)} -- left off the deck
BEEP_MS = 35                        ## every command; 0 = silent
TEST_SPEEDS = (0.1, 0.2, 0.5, 1.0)  ## the select() test row's speed pad

## clean(): the steps in order, and the timer each one starts with. Never put
## bleach next to the IPA (they react): keep a water step on both sides of it.
CLEAN_STEPS = ("water", "tween 20", "water", "20% IPA", "water", "air")
CLEAN_TIMER_S = 300

MARKERS = {"BLEACH": "bleach_clean",       ## tubes in bleach, circulated on fast
		   "AERATION": "media_aeration"}   ## aeration of media/water

## pump_deck_test.py sets PUMPS_SIMULATED / PUMPS_STATEDIR before running this file.
SIMULATED = bool(globals().get("PUMPS_SIMULATED", False))
STATEDIR = globals().get("PUMPS_STATEDIR") or _STATEDIR

## ---------------------------------------------------------------- state
scope  = None
exp    = None
BOARDS = []                    ## PumpBoard, mount order
POOL   = None                  ## PumpPool: what the deck drives
BOARD  = None                  ## Dashboard: run-time integrator
DECK   = None
ENVELOPE = {}
BANDS  = {}
CONSOLE = Console()
_WORK = queue.Queue()          ## test runs and deep cleans: off the screen's thread
_CLEAN_STOP = threading.Event()


def emit(msg):
	CONSOLE.print(msg)


def _worker():
	while True:
		fn, args = _WORK.get()
		try:
			fn(*args)
		except Exception as err:
			log.error("pump worker: %s", err)
		finally:
			_WORK.task_done()


threading.Thread(target=_worker, name="pumps-worker", daemon=True).start()


## ---------------------------------------------------------------- setup
def create_exp():
	global exp, scope
	scope = ScopeAssembly.current
	exp = Experiment.Construct(["pump", "deck", "sim" if SIMULATED else "control"],
								user=True, eid=True, date=True, time=True,
								scopeid=True)
	exp.new_measurementstream("keypress",
								measurements=["pump", "verb", "value", "applied_speed"])
	exp.attribs["simulated"] = SIMULATED
	exp.attribs["fluid_moved"] = not SIMULATED
	exp.attribs["input"] = "touchscreen deck"
	emit("[green]Experiment ready.[/] Now run connect().")
	return exp


def _on_incident(inc):
	if inc.get("recovered") and POOL is not None and REVERSE is not None:
		## the board keeps its direction now; only a forced REVERSE is re-applied
		threading.Thread(target=set_direction, kwargs={"quiet": True},
						 daemon=True).start()
	if exp is None:
		return
	exp.logs.setdefault("link_incidents", []).append(inc)
	del exp.logs["link_incidents"][:-200]


def _start_circuit(name, dev):
	"""A Pico with a pump circuit id but no pumps: its circuit has not run on this
	connection (the device needs exec_main: True in trappyconfig.yaml). Run
	main.py once, as the mount would have, and refresh its tree."""
	cid = dev('getattr(globals().get("board"), "circuit_id", None)')
	if not is_pump_circuit(cid):
		return False
	emit("[yellow]{}: circuit {} is not running on this connection -- running "
		 "main.py.[/]".format(name, cid))
	try:
		out = str(dev('exec(open("main.py").read())',
					  timeout=getattr(dev, "EXEC_MAIN_TIMEOUT_S", 30)) or "")
	except Exception as err:
		emit("[red]{}: main.py failed:[/] {}".format(name, err))
		return False
	if "init failed" in out:
		emit("[red]{}: the circuit failed to build:[/]\n{}".format(
				name, out[out.index("init failed"):][:800]))
		return False
	try:
		dev.handshake()                      ## refreshes scope.tree[name]
	except Exception as err:
		emit("[yellow]{}: handshake failed:[/] {}".format(name, err))
	emit("[green]{}: circuit started.[/] [dim]Set exec_main: True for it in "
		 "trappyconfig.yaml so the mount does this itself.[/dim]".format(name))
	return True


def _find_boards():
	"""Every connected Pico with a pumpset, in mount order. Says why any other
	Pico is left out -- nothing is dropped silently."""
	from hive.processorgroups.micropython import MicropythonDevice
	boards = []
	for name, dev in list(scope.devices.items()):
		if not isinstance(dev, MicropythonDevice):
			continue
		if not getattr(dev, "connected", False):
			emit("[bold red]{} is configured but not connected[/] -- if it is a pump "
				 "board, every pump number after it has SHIFTED.".format(name))
			continue
		try:
			b = PumpBoard.probe(name, dev, node=scope.tree.get(name))
			if b is None and _start_circuit(name, dev):
				b = PumpBoard.probe(name, dev, node=scope.tree.get(name))
		except FirmwareTooOld as err:
			emit("[red]{}[/]".format(err))
			continue
		except Exception as err:
			emit("[yellow]{} did not answer the probe:[/] {}".format(name, err))
			continue
		if b is None:
			emit("[dim]{}: no pumps on it -- not a pump board, left out.[/dim]".format(name))
			continue
		b.link = type(b.link)(b.pumpset, name=name, on_incident=_on_incident)
		boards.append(b)
	return boards


def _flow(target, pct):
	"""mL/min at pct on the common calibrated scale; None if uncalibrated."""
	got = BANDS.get(target) or {}
	if not got.get("calibrated") or not BANDS.get("flow"):
		return None
	return cal.flow_at_percent(BANDS["flow"], pct)


def _build(skip, air):
	"""The pool, the bands, the dashboard and the deck for one choice of pumps."""
	global POOL, BOARD, DECK, ENVELOPE, BANDS
	if DECK is not None:
		DECK.stop()
	POOL = PumpPool(BOARDS, air=tuple(air), skip=skip, beep_ms=BEEP_MS, statedir=STATEDIR)
	BANDS = POOL.bands()
	ENVELOPE = {}
	for n in POOL.numbers():
		spec = dict(AIRPUMP if n == POOL.AIR else PERFUSION)
		spec["slow_min"], spec["slow_max"] = BANDS[n]["band"]
		ENVELOPE[n] = spec
	BOARD = Dashboard(POOL, roles=POOL.roles(), simulated=SIMULATED)
	BOARD.load_calibration()
	DECK = PumpDeck(POOL, POOL, POOL.numbers(), roles=POOL.roles(),
					board=BOARD, on_command=_record, on_marker=mark,
					tags=POOL.tags() if len(BOARDS) > 1 else None, flow=_flow)
	if exp is not None:
		exp.attribs["pump_map"] = POOL.pump_map()
		exp.attribs["skip"] = dict((k, list(v)) for k, v in (skip or {}).items())
		exp.attribs["air"] = list(air)
		exp.attribs["bands"] = _bands_record()
	return POOL


def _bands_record():
	out = dict((str(n), {"band": list(v["band"]), "calibrated": v["calibrated"]})
			   for n, v in BANDS.items() if n != "flow")
	out["flow_ml_min"] = list(BANDS["flow"]) if BANDS.get("flow") else None
	return out


def connect(boards=None):
	"""Find the pump boards, push bands and envelope, preflight.

	boards: PumpBoards to use instead of scanning the scope (the simulation)."""
	global scope, BOARDS
	scope = ScopeAssembly.current
	if boards is None and scope is None:
		emit("[red]No scope loaded.[/]")
		return None
	for b in BOARDS:
		b.link.stop()
	BOARDS = list(boards) if boards is not None else _find_boards()
	if not BOARDS:
		emit("[red]No pump board found.[/] Mount the pump Pico(s) first.")
		return None
	for b in BOARDS:
		b.link.start()
	_build(SKIP, AIR)
	POOL.describe_all()                       ## who each pump is, on its shelf
	pump_map()
	if REVERSE is not None:
		set_direction()
	push_envelope()
	preflight()
	return POOL


def push_envelope(numbers=None):
	nums = numbers or POOL.numbers()
	emit("[bold]Applying bands and envelope[/bold]")
	env.push(ENVELOPE, POOL, POOL, numbers=nums, emit=emit)
	env.verify(ENVELOPE, POOL.state(), numbers=nums, emit=emit)
	if exp is not None:
		exp.attribs["envelope"] = dict((k, dict(v)) for k, v in ENVELOPE.items())


def preflight(verbose=True):
	"""Is this rig fit to start? Reports, never fixes."""
	if POOL is None:
		emit("[red]Run connect() first.[/]")
		return False
	states = POOL.state()
	nums = POOL.numbers()
	ok = bool(states)
	if env.diff(ENVELOPE, states, numbers=nums):
		ok = False
		if verbose:
			env.verify(ENVELOPE, states, numbers=nums, emit=emit)
	running = [n for n in nums if states.get(n, {}).get("fast") or states.get(n, {}).get("pulse")]
	if running:
		emit("[yellow]Already running:[/] {} -- kept going across the reconnect, by "
			 "design.".format(running))
	uncal = [n for n in nums if n != POOL.AIR and not BANDS.get(n, {}).get("calibrated")]
	if uncal:
		emit("[dim]uncalibrated (safe range, speed only): {}[/dim]".format(uncal))
	if verbose and ok:
		emit("[green]Preflight clear.[/] select() or deck() when ready.")
	return ok


def pump_map():
	"""Pool number -> board, local number, name and head."""
	table = Table(title="pump map ({})".format(POOL.summary()))
	cols = ("pump", "board", "local", "name", "head")
	for col in cols + ("band",):
		table.add_column(col)
	for row in POOL.pump_map():
		b = BANDS.get(row["pump"]) if isinstance(row["pump"], int) else None
		band = "" if b is None else "{:.3f}-{:.3f}{}".format(
			b["band"][0], b["band"][1], " cal" if b["calibrated"] else "")
		table.add_row(*([str(row[k]) for k in cols] + [band]))
	CONSOLE.print(table)
	if BANDS.get("flow"):
		emit("calibrated pumps: 0-100 % = {:.2f}-{:.2f} mL/min".format(*BANDS["flow"]))
	for label, gone in POOL.skipped.items():
		if gone:
			emit("[yellow]{} skipped:[/] {}".format(label, gone))
	return POOL.pump_map()


def bands():
	"""Each pump's band and whether it is calibrated."""
	pump_map()
	return dict(BANDS)


def set_safe(n, low, high, apply_now=True):
	"""set_safe(3, 0.05, 0.2) -- pump 3's safe range, on its shelf. The band
	(calibrated or not) is recomputed and pushed to the board as its limits."""
	where = POOL.locate(n)
	if not where:
		emit("[red]No pump {}[/]".format(n))
		return None
	for b, local in where:
		POOL.set_safe(b, local, low, high)
	_build(dict((k, v) for k, v in POOL.skipped.items() if v),
		   [b.label for b in POOL.air])
	if apply_now:
		push_envelope()
	return BANDS.get(n)


def set_direction(reverse=None, quiet=False):
	"""Turn pumps round on the boards (they keep it). reverse: {rig or device:
	"all" | [local numbers, "air"]}; None re-applies REVERSE."""
	global REVERSE
	if reverse is not None:
		REVERSE = dict(reverse)
	if POOL is None or REVERSE is None:
		return None
	got = POOL.set_direction(REVERSE)
	rev = ["{} {}".format(b, t) for (b, t), r in sorted(got.items()) if r]
	bad = ["{} {}".format(b, t) for (b, t), r in sorted(got.items()) if r is None]
	if not quiet or bad:
		emit("[green]Reversed:[/] {}".format(", ".join(rev) or "none -- all forward"))
		if bad:
			emit("[red]Direction unknown (no answer):[/] {}".format(", ".join(bad)))
	if exp is not None:
		exp.attribs["reversed"] = rev
	return got


def air(*boards):
	"""air("4ch") -- the air port(s) with a head; air() = mains. Rebuilds the deck."""
	if POOL is None:
		emit("[red]Run connect() first.[/]")
		return None
	unknown = PumpPool(BOARDS, air=boards, statedir=None).set_air(*boards)
	if unknown:
		emit("[red]No board called {}[/]".format(unknown))
		return None
	_build(dict((k, v) for k, v in POOL.skipped.items() if v), boards)
	if POOL.air:
		push_envelope([POOL.AIR])
	emit("AIR -> {}".format("+".join(b.label for b in POOL.air) or "mains"))
	return [b.label for b in POOL.air]


## ---------------------------------------------------------------- tests
def _do_test(action, speed):
	if action == "stop":
		bad = POOL.stop_test()
	else:
		bad = POOL.test_all(speed, -1 if action == "rev" else +1)
	if bad:
		log.warning("test %s: no answer from %s", action, bad)
	if exp is not None:
		exp.log("pump_test", attribs={"action": action, "speed": speed,
									  "no_answer": [list(x) if isinstance(x, tuple) else x
													for x in bad]})


def test(action="fwd", speed=0.2):
	"""Every mounted pump (unselected and air ports too): "fwd", "rev" or "stop".
	Queued on the worker; the pumps' saved state is not touched."""
	if POOL is None:
		emit("[red]Run connect() first.[/]")
		return None
	if action == "stop":
		POOL.test_abort.set()                ## cut short a staggered start in flight
	else:
		POOL.test_abort.clear()
	_WORK.put((_do_test, (action, speed)))
	return action


def _board(label):
	for b in BOARDS:
		if b.label == label:
			return b
	raise KeyError("no board {!r}".format(label))


def _do_test_one(label, local, action, speed):
	b = _board(label)
	if local == "air":
		local = b.air
	if action == "stop":
		ok, _ = b.link.call("stop_test", b.pumpset.stop_test, local)
	else:
		ok, _ = b.link.call("run_test", b.pumpset.run_test, local, speed,
							-1 if action == "rev" else 1)
	if exp is not None:
		exp.log("pump_test", attribs={"board": label, "pump": local, "action": action,
									  "speed": speed, "ok": bool(ok)})


def test_one(label, local, action="fwd", speed=0.2):
	"""One pump, by board label and its number on that board ("air" for the
	air port): "fwd", "rev" or "stop". Queued on the worker; the pump's saved state is not touched."""
	_WORK.put((_do_test_one, (label, local, action, speed)))
	return action


def beep(label=None, ms=400):
	"""One board's buzzer (by label), or every board's in turn, 1 s apart."""
	def go():
		for b in ([_board(label)] if label else BOARDS):
			b.link.call("beep", b.pumpset.beep, int(ms))
			if not label:
				time.sleep(1.0)
	_WORK.put((go, ()))


## ---------------------------------------------------------------- the deck
def _choose(start, title, go):
	"""The selection screen, from the choice `start` (skip, air) or, with None,
	what the pool has now. Returns its result, None when it was left."""
	start = start or (dict((k, v) for k, v in POOL.skipped.items() if v),
					  [b.label for b in POOL.air])
	start_rev = reverse_sets(BOARDS, REVERSE) if REVERSE is not None else board_reverse(BOARDS)
	try:
		got = select_pumps(selection_rows(BOARDS), skip=start[0], air=start[1],
						   reverse=start_rev, test=test, test_speeds=TEST_SPEEDS,
						   test_one=test_one, buzz=BuzzerBlink(BOARDS), go_text=go,
						   preview=lambda s, a: preview(BOARDS, s, a), title=title)
	finally:
		test("stop")                         ## whatever happened on the screen
	if got is None:
		emit("[dim]Selection left; nothing changed.[/dim]")
	return got


def select():
	"""Choose pumps, air ports and direction on the screen, test them, then
	open the deck. Direction starts from what the boards have saved; a channel
	whose direction changes is stopped first."""
	if not BOARDS:
		emit("[red]Run connect() first.[/]")
		return None
	got = _choose(load_selection(BOARDS, STATEDIR), "pumps", "START DECK ▶")
	if got is None:
		return None
	save_selection(BOARDS, got["skip"], got["air"], STATEDIR)
	_build(got["skip"], got["air"])
	set_direction(got["reverse"])
	pump_map()
	push_envelope()
	return deck()


def deck():
	"""The touchscreen deck. Returns when you leave it; the pumps keep running."""
	if DECK is None:
		emit("[red]Run connect() first.[/]")
		return None
	history = open_deck(DECK, title="pumps", banner="SIMULATED" if SIMULATED else "REAL PUMPS")
	emit("[dim]{} commands sent, {} failed. Pumps are STILL RUNNING -- stop() or "
		 "panic() to stop them.[/dim]".format(DECK.sent, DECK.failed))
	emit(POOL.summary())
	return history


def _record(line):
	"""One sent line -> one keypress record. Runs on the deck's worker thread."""
	if exp is None:
		return
	parsed = parse_line(line)
	if parsed is None:                       ## "STOP ALL"
		exp.mstreams["keypress"](pump="all", verb="STOP", value=True, applied_speed=0.0)
		return
	n, verb, value = parsed
	speed = DECK.unit_speed(n) if verb == "SPEED" else None
	exp.mstreams["keypress"](pump="air" if n == POOL.AIR else n, verb=verb, value=value,
							 applied_speed=speed)


## ---------------------------------------------------------------- cleaning deck
def _stop_modes(pool):
	"""POWER and PULSE off on the pumps about to be cleaned, or stopping one in the
	cleaning deck would bring its perfusion back. Returns the pumps that failed."""
	bad = []
	for n in pool.numbers():
		for b, local in pool.locate(n):
			ok, st = b.link.call("state", b.pumpset.state)
			st = dict((int(k), v) for k, v in (st or {}).items()).get(local) if ok else None
			if st is None:
				bad.append("{} {}".format(b.label, local))
				continue
			for verb, on in (("POWER", st.get("fast")), ("PULSE", st.get("pulse"))):
				if not on:
					continue
				ok, _ = b.link.call("command", b.pumpset.command,
									"PUMP {} {} OFF".format(local, verb), 0)
				if ok:
					emit("[yellow]{} {}: {} was on -- switched off for cleaning.[/]".format(
							b.label, local, verb))
				else:
					bad.append("{} {}".format(b.label, local))
	return bad


def _log_clean(what, attribs):
	if exp is None:
		return
	exp.log("pump_clean", attribs=dict(attribs, action=what))
	if what in ("step_done", "stop"):
		exp.__save__()


def clean():
	"""Clean the tubing: choose pumps, air and direction, then the cleaning deck
	(actuators/pumps/cleandeck.py). NO CHIP CONNECTED.

	The pumps chosen here are remembered apart from select()'s; the direction is
	the pump's own and is shared. The perfusion deck keeps its pumps, but a pump
	that was running is switched off and stays off. Leaving stops every pump."""
	if not BOARDS:
		emit("[red]Run connect() first.[/]")
		return None
	got = _choose(load_selection(BOARDS, STATEDIR, prefix="clean_")
				  or load_selection(BOARDS, STATEDIR), "clean", "CLEAN ▶")
	if got is None:
		return None
	save_selection(BOARDS, got["skip"], got["air"], STATEDIR, prefix="clean_")
	pool = PumpPool(BOARDS, air=tuple(got["air"]), skip=got["skip"], beep_ms=BEEP_MS,
					statedir=None)
	if not pool.numbers():
		emit("[red]No pumps chosen.[/]")
		return None
	set_direction(got["reverse"])
	_WORK.join()                             ## the selection's STOP TESTS has gone out
	bad = _stop_modes(pool)
	if bad:
		emit("[red]No answer from {} -- not cleaning. See link().[/]".format(", ".join(bad)))
		return None
	run = CleanRun(pool, reverse=got["reverse"], steps=CLEAN_STEPS,
				   timer_s=CLEAN_TIMER_S, on_event=_log_clean)
	stuck = open_clean_deck(run, banner="SIMULATED" if SIMULATED else "REAL PUMPS")
	if stuck:
		emit("[bold red]{} did not confirm the stop[/] -- panic(), or pull the "
			 "supply.".format(", ".join(stuck)))
	else:
		emit("[green]Cleaning deck closed; its pumps are stopped.[/]")
	return run


## ---------------------------------------------------------------- deep clean
def deep_clean(numbers=None, base=0.5, cycles=5):
	"""Forward 6 s / coast / reverse 2 s at 3x base / coast, `cycles` times, on
	pool pumps `numbers` (all selected if None). Runs on the worker;
	stop_clean() ends it. Uses test runs, so each pump's mode resumes after."""
	if POOL is None:
		emit("[red]Run connect() first.[/]")
		return None
	nums = numbers or [n for n in POOL.numbers() if n != POOL.AIR]
	_CLEAN_STOP.clear()

	def run():
		if exp is not None:
			exp.log("deep_clean", attribs={"phase": "start", "pumps": list(nums),
										   "base": base, "cycles": cycles})
		done = _deep_clean(POOL, nums, base=base, cycles=cycles, stop=_CLEAN_STOP,
						   emit=lambda m: log.info(m))
		emit("[green]deep clean: {} of {} cycles[/]".format(done, cycles))
		if exp is not None:
			exp.log("deep_clean", attribs={"phase": "end", "cycles_done": done})
			exp.__save__()
	_WORK.put((run, ()))
	return nums


def stop_clean():
	_CLEAN_STOP.set()
	return True


## ---------------------------------------------------------------- markers
def mark(name, on, from_deck=True):
	"""Log the start (on) or end of a marker phase as an experiment event."""
	name = str(name).upper()
	kind = MARKERS.get(name)
	if kind is None:
		log.warning("unknown marker: %s", name)
		return False
	if not from_deck and DECK is not None:
		DECK.markers[name] = bool(on)        ## keep the pad in step
	phase = "start" if on else "end"
	attribs = {"phase": phase, "source": "deck" if from_deck else "console"}
	if name == "AERATION":
		## aeration on while no Pico air port runs: the pump is on mains
		running = bool(POOL and POOL.air and DECK and DECK.is_running(POOL.AIR))
		attribs["air_source"] = ("+".join(b.label for b in POOL.air) if running
								 else "mains")
	if exp is None:
		log.warning("%s %s not logged: no experiment open", kind, phase)
		if not from_deck:
			emit("[yellow]{} {}: no experiment open -- not logged.[/]".format(kind, phase))
		return False
	exp.log(kind, attribs=attribs)
	exp.__save__()
	if not from_deck:
		emit("[bold]{} {}[/] logged".format(kind, phase))
	return True


def bleach_clean(start=True):
	"""Log the start of a bleach clean of the tubes; bleach_clean(False) its end."""
	return mark("BLEACH", start, from_deck=False)


def media_aeration(start=True):
	"""Log the start of media/water aeration; media_aeration(False) its end."""
	return mark("AERATION", start, from_deck=False)


## ---------------------------------------------------------------- envelope
def envelope():
	"""What the host will push, beside what the boards currently report."""
	states = POOL.state() if POOL is not None else {}
	nums = POOL.numbers() if POOL else []
	bad = env.diff(ENVELOPE, states, numbers=nums) or {}
	table = Table(title="speed envelope -- host vs board")
	for col in ("pump", "board", "fast", "band", "duty", "kick", "check"):
		table.add_column(col)
	for t in nums:
		s = ENVELOPE.get(t, {})
		table.add_row("AIR" if t == POOL.AIR else str(t), POOL.tags().get(t, ""),
					  str(s.get("fast_speed")),
					  "{}-{}".format(s.get("slow_min"), s.get("slow_max")) +
					  (" cal" if BANDS.get(t, {}).get("calibrated") else ""),
					  "continuous" if s.get("continuous") else str(s.get("pulse_duty")),
					  str(s.get("kick")),
					  "[red]MISMATCH[/]" if t in bad else "[green]ok[/]")
	CONSOLE.print(table)
	return dict(ENVELOPE)


def set_envelope(n, apply_now=True, **kwargs):
	"""set_envelope(3, fast_speed=0.4) -- change and push. The band comes from
	set_safe() / the calibration, not from here."""
	try:
		spec = env.update(ENVELOPE, n, **kwargs)
	except ValueError as err:
		emit("[red]{}[/]".format(err))
		return None
	if apply_now and POOL is not None:
		push_envelope([n])
	return spec


## ---------------------------------------------------------------- link
def link():
	"""Link health, per board. Never touches a port."""
	if POOL is None:
		emit("[red]Not connected.[/]")
		return None
	h = POOL.health()
	emit("[bold]{}[/bold]".format(POOL.summary()))
	if not h["repair_thread"]:
		emit("[red]A repair thread is not alive[/] -- run connect() again.")
	for inc in POOL.incidents(5):
		emit("  [dim]{}  {}  {}[/dim]".format(
				time.strftime("%H:%M:%S", time.localtime(inc["t"])),
				inc["where"], inc["error"][:80]))
	return h


def resume():
	"""Leave a DOWN link and start trying again. Deliberately manual."""
	return POOL.resume() if POOL is not None else False


def reset_board(which, wait_s=3.0):
	"""reset_board("8ch") -- reboot one pump Pico; it restores its pumps --
	modes, speed, direction, limits -- from pumpstate.txt."""
	hit = [b for b in BOARDS if which in (b.label, b.device, b.rig)]
	if len(hit) != 1:
		emit("[red]Name one board:[/] {}".format([b.label for b in BOARDS]))
		return False
	ok = hard_reset(hit[0].device, wait_s=wait_s)
	if ok:
		hit[0].link.resume()
	return ok


## ---------------------------------------------------------------- status / stop
def status():
	"""One-shot table, one row per pump."""
	if POOL is None:
		emit("[red]Not connected.[/]")
		return None
	states = POOL.state()
	CONSOLE.print(BOARD.table(dict((n, states[n]) for n in POOL.numbers() if n in states)))
	emit(POOL.summary())
	return states


def stop():
	"""Stop every pump on every board and close the record."""
	if POOL is None:
		emit("[red]Not connected.[/]")
		return False
	stop_clean()
	ok = POOL.stop_all()
	emit("[green]Pumps stopped.[/]" if ok else
		 "[red]Could not stop every board[/] -- {}".format(POOL.summary()))
	if exp is not None:
		try:
			exp.attribs["runtimes_s"] = BOARD.runtimes()
			exp.__save__()
		except Exception as err:
			log.error("saving the experiment failed: %s", err)
	return ok


def panic():
	"""Stop everything, now, bypassing the supervisors."""
	emit("[bold red]PANIC[/bold red]")
	stop_clean()
	ok = True
	for b in BOARDS:
		try:
			b.pumpset.stop_all()
			emit("[green]{} stopped.[/]".format(b.label))
		except Exception as err:
			ok = False
			emit("[red]{}: direct stop failed:[/] {} -- reset_board(\"{}\") or pull "
				 "its supply.".format(b.label, err, b.label))
	return ok


def shutdown():
	"""Release the threads. Call before dropping the script."""
	stop_clean()
	if DECK is not None:
		DECK.stop()
	for b in BOARDS:
		b.link.stop()
	return True


if not SIMULATED:
	emit("[bold]pump_deck_control[/bold] -- pooled pump boards, REAL. "
		 "create_exp() -> connect() -> [select()] -> deck()")
