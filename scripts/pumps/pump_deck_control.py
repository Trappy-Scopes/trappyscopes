"""Drive every pump Pico on the scope from one touchscreen deck. REAL PUMPS.

AI Generated -- written by Claude (Anthropic), 2026-12-02. The keypad cannot
address this many pumps, so the deck (actuators/pumps/pumpdeck.py) puts the same
layout on the Pi's touchscreen. The rehearsal twin is
scripts/toyexps/pump_deck_test.py.

Every pump Pico runs one of pico_firmware's unified pump circuits (44e4266 or
later): 2ch_peristat_kitroniks_vx_shield, 4ch_drv8833_pumpctrl or
8ch_drv8833_pumpctrl. connect() finds them in mount order -- the order of
devices: in trappyconfig.yaml -- and numbers their perfusion pumps 1..n across
all boards (actuators/pumps/pool.py). The air pump is AIR, not numbered: it goes
to the board(s) named in AIR, all of them at once; none means mains.

	create_exp()     make the experiment record
	connect()        find the pump boards, set direction, push the envelope
	select()         OPTIONAL: pick which pumps and air ports are in, and which way
	                 each channel turns (fwd / REV, this session), then the deck
	deck()           the deck -- all pumps (less SKIP) unless select() chose
	status()         one-shot table
	stop()           stop the pumps, close the record
	panic()          stop everything, now, no questions

	air("4ch")       which board's air port has the head;  air()  = mains
	pump_map()       pool number -> board, local number, uid
	set_direction()  re-apply REVERSE (connect() and every recovery do it)
	link()           link health;  resume()  retries a DOWN link
	envelope()       show it;  set_envelope(3, fast_speed=0.4)  changes it
	reset_board("8ch")  reboot one pump Pico (its pumps pause ~3 s)
	bleach_clean()   / media_aeration()  log a marker phase from the console;
	                 (False) logs its end. Also the BLEACH / AERATION pads.

Rules kept from keypad_pump_control.py: the board owns the pumps and keeps them
running without the host; the host owns the speed envelope and pushes it on
every connect(); nothing on the screen's thread touches a serial link. Every
command beeps on the board that took it.

author: Yatharth Bhasin
date: 02-December-2026
licence: MIT Licence
"""

import logging as log
import threading
import time

from rich.console import Console
from rich.table import Table

from hive.assembly import ScopeAssembly
from expframework.experiment import Experiment

from actuators.pumps import Dashboard, parse_line
from actuators.pumps import envelope as env
from actuators.pumps.remote import hard_reset
from actuators.pumps.pool import (PumpBoard, PumpPool, FirmwareTooOld, selection_rows,
								  preview, save_selection, load_selection, reverse_sets,
								  is_pump_circuit)
from actuators.pumps.pumpdeck import PumpDeck, open_deck, columns, select_pumps

## ---------------------------------------------------------------- settings
## Perfusion, every board type: fast 0.5; pulses 5 s on / 55 s off at 0.081
## (30% of the 0.03-0.20 band); no kick (a pressure transient into the chip).
## Air: the DFR0523, as on the keypad rig -- a torque floor near 0.5, so it is
## never turned down. Set here, not in the firmware: connect() pushes them.
PERFUSION = {"fast_speed": 0.5, "slow_min": 0.03, "slow_max": 0.20,
			 "slow_speed": 0.081, "pulse_duty": (5, 55),
			 "continuous": False, "kick": (0.0, 0)}
AIRPUMP   = {"fast_speed": 1.0, "slow_min": 0.45, "slow_max": 1.0,
			 "slow_speed": 1.0, "continuous": True, "kick": (1.0, 1000)}

## Keys are a board type (rig tag) or a trappyconfig device name; a device wins.
## 3 Dec: 8ch pump 4 left forward -- it does not turn reversed (BIN2 / GP14
## suspect). Back to "all" once board2 is checked. AI Generated (Claude).
REVERSE = {"8ch": [1, 2, 3, 5, 6, 7, 8]}    ## "all" or [local numbers, "air"]
AIR     = ("8ch",)                  ## air ports with a head on them; () = mains
SKIP    = {}                        ## e.g. {"8ch": (5, 6, 7, 8)} -- left off the deck
BEEP_MS = 35                        ## every command; 0 = silent

MARKERS = {"BLEACH": "bleach_clean",       ## tubes in bleach, circulated on fast
		   "AERATION": "media_aeration"}   ## aeration of media/water

## ---------------------------------------------------------------- state
scope  = None
exp    = None
BOARDS = []                    ## PumpBoard, mount order
POOL   = None                  ## PumpPool: what the deck drives
BOARD  = None                  ## Dashboard: run-time integrator
DECK   = None
ENVELOPE = {}
CONSOLE = Console()


def emit(msg):
	CONSOLE.print(msg)


## ---------------------------------------------------------------- setup
def create_exp():
	global exp, scope
	scope = ScopeAssembly.current
	exp = Experiment.Construct(["pump", "deck", "control"],
								user=True, eid=True, date=True, time=True,
								scopeid=True)
	exp.new_measurementstream("keypress",
								measurements=["pump", "verb", "value", "applied_speed"])
	exp.attribs["simulated"] = False
	exp.attribs["fluid_moved"] = True
	exp.attribs["input"] = "touchscreen deck"
	emit("[green]Experiment ready.[/] Now run connect().")
	return exp


def _on_incident(inc):
	if inc.get("recovered") and POOL is not None:
		## the board may have rebooted under the link: put the direction back
		threading.Thread(target=set_direction, kwargs={"quiet": True},
						 daemon=True).start()
	if exp is None:
		return
	exp.logs.setdefault("link_incidents", []).append(inc)
	del exp.logs["link_incidents"][:-200]


def _start_circuit(name, dev):
	"""A Pico with a pump circuit id but no pumps: its circuit has not run on this
	connection. The CLI's connect soft-resets it into the raw REPL, which skips
	main.py, and only runs main.py when the device has exec_main: True in
	trappyconfig.yaml -- and main.py prints a circuit that fails and carries on.
	Run main.py once, as the mount would have, then put its pumps on the scope.
	AI Generated (Claude), 2026-12-03."""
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
		dev.handshake()                      ## pumpN_<rig> on the scope, as at mount
	except Exception as err:
		emit("[yellow]{}: handshake failed:[/] {}".format(name, err))
	emit("[green]{}: circuit started.[/] [dim]Set exec_main: True for it in "
		 "trappyconfig.yaml so the mount does this itself.[/dim]".format(name))
	return True


def _find_boards():
	"""Every connected Pico with a pumpset, in mount order. Says why any other
	Pico is left out -- nothing is dropped silently (2026-12-03)."""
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
			b = PumpBoard.probe(name, dev)
			if b is None and _start_circuit(name, dev):
				b = PumpBoard.probe(name, dev)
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


def _build(skip, air):
	"""The pool, the dashboard and the deck for one choice of pumps."""
	global POOL, BOARD, DECK, ENVELOPE
	if DECK is not None:
		DECK.stop()
	POOL = PumpPool(BOARDS, air=tuple(air), skip=skip, beep_ms=BEEP_MS)
	ENVELOPE = dict((n, dict(PERFUSION)) for n in POOL.numbers() if n != POOL.AIR)
	if POOL.air:
		ENVELOPE[POOL.AIR] = dict(AIRPUMP)
	BOARD = Dashboard(POOL, roles=POOL.roles())
	DECK = PumpDeck(POOL, POOL, POOL.numbers(), routes=POOL.routes(), roles=POOL.roles(),
					board=BOARD, on_command=_record, on_marker=mark,
					tags=POOL.tags() if len(BOARDS) > 1 else None)
	if exp is not None:
		exp.attribs["pump_map"] = POOL.pump_map()
		exp.attribs["skip"] = dict((k, list(v)) for k, v in (skip or {}).items())
		exp.attribs["air"] = list(air)
	return POOL


def connect():
	"""Find the pump boards, set direction, push the envelope, preflight."""
	global scope, BOARDS
	scope = ScopeAssembly.current
	if scope is None:
		emit("[red]No scope loaded.[/]")
		return None
	for b in BOARDS:
		b.link.stop()
	BOARDS = _find_boards()
	if not BOARDS:
		emit("[red]No pump board found.[/] Mount the pump Pico(s) first.")
		return None
	for b in BOARDS:
		b.link.start()
	_build(SKIP, AIR)
	pump_map()
	set_direction()
	push_envelope()
	preflight()
	return POOL


def push_envelope(numbers=None):
	nums = numbers or [t for t, _ in columns(POOL.numbers(), POOL.routes())]
	emit("[bold]Applying speed envelope[/bold]")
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
	nums = [t for t, _ in columns(POOL.numbers(), POOL.routes())]
	ok = bool(states)
	if env.diff(ENVELOPE, states, numbers=nums):
		ok = False
		if verbose:
			env.verify(ENVELOPE, states, numbers=nums, emit=emit)
	running = [n for n in nums if states.get(n, {}).get("fast") or states.get(n, {}).get("pulse")]
	if running:
		emit("[yellow]Already running:[/] {} -- kept going across the reconnect, by "
			 "design.".format(running))
	if verbose and ok:
		emit("[green]Preflight clear.[/] select() or deck() when ready.")
	return ok


def pump_map():
	"""Pool number -> board and local number."""
	table = Table(title="pump map ({})".format(POOL.summary()))
	for col in ("pump", "board", "device", "local", "uid"):
		table.add_column(col)
	for row in POOL.pump_map():
		table.add_row(*[str(row[k]) for k in ("pump", "board", "device", "local", "uid")])
	CONSOLE.print(table)
	for label, gone in POOL.skipped.items():
		if gone:
			emit("[yellow]{} skipped:[/] {}".format(label, gone))
	return POOL.pump_map()


def set_direction(reverse=None, quiet=False):
	"""Apply REVERSE (or the dict given) on every board, and record it on the
	pump shelves. set_reverse() only where a pump differs -- it stops the pump."""
	global REVERSE
	if reverse is not None:
		REVERSE = dict(reverse)
	if POOL is None:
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


## ---------------------------------------------------------------- the deck
def select():
	"""Choose pumps, air ports and direction on the screen, then open the deck.

	Direction starts from REVERSE and replaces it for this session (recoveries
	re-apply the new one); edit REVERSE above to change the default. A channel
	whose direction changes is stopped first."""
	if not BOARDS:
		emit("[red]Run connect() first.[/]")
		return None
	start = load_selection(BOARDS) or (
		dict((k, v) for k, v in POOL.skipped.items() if v), [b.label for b in POOL.air])
	got = select_pumps(selection_rows(BOARDS), skip=start[0], air=start[1],
					   reverse=reverse_sets(BOARDS, REVERSE),
					   preview=lambda s, a: preview(BOARDS, s, a), title="pumps")
	if got is None:
		emit("[dim]Selection left; nothing changed.[/dim]")
		return None
	save_selection(BOARDS, got["skip"], got["air"])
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
	history = open_deck(DECK, title="pumps", banner="REAL PUMPS")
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
	cols = columns(POOL.numbers(), POOL.routes()) if POOL else []
	bad = env.diff(ENVELOPE, states, numbers=[t for t, _ in cols]) or {}
	table = Table(title="speed envelope -- host vs board")
	for col in ("pump", "heads", "board", "fast", "band", "set", "duty", "kick", "check"):
		table.add_column(col)
	for t, heads in cols:
		s = ENVELOPE.get(t, {})
		table.add_row("AIR" if t == POOL.AIR else str(t), "+".join(map(str, heads)),
					  POOL.tags().get(t, ""), str(s.get("fast_speed")),
					  "{}-{}".format(s.get("slow_min"), s.get("slow_max")),
					  str(s.get("slow_speed")),
					  "continuous" if s.get("continuous") else str(s.get("pulse_duty")),
					  str(s.get("kick")),
					  "[red]MISMATCH[/]" if t in bad else "[green]ok[/]")
	CONSOLE.print(table)
	return dict(ENVELOPE)


def set_envelope(n, apply_now=True, **kwargs):
	"""set_envelope(3, fast_speed=0.4) -- change and push. Aliases resolve."""
	n = POOL.routes().get(n, n)
	try:
		spec = env.update(ENVELOPE, n, **kwargs)
	except ValueError as err:
		emit("[red]{}[/]".format(err))
		return None
	shared = set(POOL.routes()) | set(POOL.routes().values())
	if n in shared and float(spec.get("fast_speed", 0)) > PERFUSION["fast_speed"]:
		emit("[yellow]pump{} drives two heads on one bridge[/] -- fast {} is above {}; "
			 "watch for an overcurrent latch.".format(n, spec["fast_speed"],
													 PERFUSION["fast_speed"]))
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
	"""reset_board("8ch") -- reboot one pump Pico; it restores its pumps from
	pumpstate.txt, and direction is set again."""
	hit = [b for b in BOARDS if which in (b.label, b.device, b.rig)]
	if len(hit) != 1:
		emit("[red]Name one board:[/] {}".format([b.label for b in BOARDS]))
		return False
	ok = hard_reset(hit[0].device, wait_s=wait_s)
	if ok:
		hit[0].link.resume()
		set_direction()                 ## the reboot forgot it
	return ok


## ---------------------------------------------------------------- status / stop
def status():
	"""One-shot table, one row per column."""
	if POOL is None:
		emit("[red]Not connected.[/]")
		return None
	states = POOL.state()
	cols = [t for t, _ in columns(POOL.numbers(), POOL.routes())]
	CONSOLE.print(BOARD.table(dict((n, states[n]) for n in cols if n in states)))
	emit(POOL.summary())
	return states


def stop():
	"""Stop every pump on every board and close the record."""
	if POOL is None:
		emit("[red]Not connected.[/]")
		return False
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
	if DECK is not None:
		DECK.stop()
	for b in BOARDS:
		b.link.stop()
	return True


emit("[bold]pump_deck_control[/bold] -- pooled pump boards, REAL. "
	 "create_exp() -> connect() -> [select()] -> deck()")
