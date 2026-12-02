"""Drive the 8+1 pump set from the touchscreen deck. REAL PUMPS -- fluid moves.

AI Generated -- written by Claude (Anthropic), 2026-12-02. The keypad cannot
address nine pumps, so this replaces it with the same layout on the Pi's
touchscreen (actuators/pumps/pumpdeck.py). There is no simulation here; the
rehearsal twin is scripts/toyexps/pump_deck_test.py.

	create_exp()     make the experiment record
	connect()        bind the pump board, read its routing, push the envelope,
	                 preflight
	deck()           the touchscreen deck; q / Esc / Exit return here.
	                 The pumps keep running after you leave it.
	status()         one-shot table
	stop()           stop the pumps, close the record
	panic()          stop everything, now, no questions

	link()           link health;  resume()  leaves a DOWN link and retries
	envelope()       show it;  set_envelope(6, fast_speed=0.10)  changes it
	reset_board()    reboot the pump Pico (pumps pause ~3 s, then restore)
	set_direction()  re-apply REVERSED (pumps 1-8 run the other way); connect()
	                 does it.  set_direction(())  runs them all forward again
	bleach_clean()   / media_aeration()  log a marker phase from the console;
	                 (False) logs its end. Also the BLEACH / AERATION pads.

The board is pico_firmware circuits/8ch_drv8833_pumpctrl.py: pumps 1-8 on four
DRV8833 breakouts, pump 9 the DFR0523 aeration pump.

TWO HEADS PER BRIDGE (wiring patch, 1 Dec 2026). Pumps 5 and 7 are aliases of
6 and 8 on the board. connect() reads the board's routes() and the deck shows
one column per bridge ("P5+6", "P7+8"), so no screen action can send two
conflicting commands to one bridge. Watch those pairs at fast speed (0.5): two
heads on one channel roughly halve the current headroom, and an overcurrent
trip latches the DRV8833 until it is power-cycled.

The rules from keypad_pump_control.py hold: the board owns the pumps and keeps
them running without the host; the host owns the speed envelope and pushes it
on every connect(); nothing on the screen's thread touches the serial link.
"""

import ast
import logging as log
import threading
import time

from rich.console import Console
from rich.table import Table

from hive.assembly import ScopeAssembly
from expframework.experiment import Experiment

from actuators.pumps import RemotePumpSet, Dashboard, parse_line
from actuators.pumps import envelope as env
from actuators.pumps.remote import hard_reset, pump_device
from actuators.pumps.supervisor import LinkSupervisor
from actuators.pumps.pumpdeck import PumpDeck, open_deck, columns

## ---------------------------------------------------------------- envelope
## Pumps 1-8 (perfusion): fast 0.5 as on the keypad rig; pulses 5 s on / 55 s
## off at 0.081 inside a 0.03-0.20 band (30% -- on the deck's 5% grid); no
## stiction kick (a kick is a pressure transient into the chip). Set here, not
## in the firmware: connect() pushes them over its boot values (fast 0.12, slow
## 0.083). Yatharth, 2 Dec. Pump 9 is the DFR0523, as on the keypad rig (pump 3
## there): it has a torque floor near 0.5, so it is never turned down.
PULSE_ON_S     = 5
PULSE_PERIOD_S = 60
PULSE_OFF_S    = PULSE_PERIOD_S - PULSE_ON_S
PERFUSION_FAST  = 0.5
PERFUSION_SPEED = 0.081

_PERFUSION = {"fast_speed": PERFUSION_FAST, "slow_min": 0.03, "slow_max": 0.20,
			  "slow_speed": PERFUSION_SPEED, "pulse_duty": (PULSE_ON_S, PULSE_OFF_S),
			  "continuous": False, "kick": (0.0, 0)}
ENVELOPE = dict((n, dict(_PERFUSION)) for n in range(1, 9))
ENVELOPE[9] = {"fast_speed": 1.0, "slow_min": 0.45, "slow_max": 1.0,
			   ## 1.0 as on the keypad rig (Yatharth, 26 Aug: aeration runs flat
			   ## out). The firmware's own boot value (dfrpump.py) is 0.60.
			   "slow_speed": 1.0, "continuous": True, "kick": (1.0, 1000)}

## ---------------------------------------------------------------- direction
## Pumps that run the other way, set from the host -- the firmware is not
## changed. The firmware always drives "forward", so set_direction() swaps each
## listed motor's two PWM pins on the board (motor.fwdpin <-> motor.revpin) and
## re-applies the pump; every later fwd() -- POWER, PULSE, prime -- then drives
## the other pin. Yatharth, 2 Dec: all eight perfusion heads reversed.
## It lives in the board's RAM. A board reboot rebuilds the motors forward, and
## pumps restored from pumpstate.txt run FORWARD until the host applies this
## again: connect(), reset_board() and every link recovery do. Pump 9 (DFR0523)
## has no pin pair and is left as it is.
REVERSED = (1, 2, 3, 4, 5, 6, 7, 8)          ## () runs them all forward again

_DIRECTION_CODE = '''
def _host_direction(wanted):
    import machine
    out, seen = [], []
    for n, want in wanted.items():
        p = globals().get("pump%d" % n)
        m = getattr(p, "motor", None)
        if m is None or not hasattr(m, "revpin") or m in seen:
            continue                     ## no pin pair, or an alias already done
        seen.append(m)
        if getattr(m, "host_reversed", False) != want:
            s = machine.disable_irq()
            m.fwdpin, m.revpin = m.revpin, m.fwdpin
            m.host_reversed = want
            machine.enable_irq(s)
            p.__apply__()
        if m.host_reversed:
            out.append(n)
    return out
print(repr(_host_direction(WANTED)))
del _host_direction
'''

PUMP_NUMBERS = tuple(range(1, 10))
PUMP_ROLES   = {9: "aeration"}

## Keypad marker names -> event type in experiment.yaml (same as the keypad).
MARKERS = {"BLEACH": "bleach_clean",       ## tubes in bleach, circulated on fast
		   "AERATION": "media_aeration"}   ## aeration of media/water

## ---------------------------------------------------------------- state
scope   = None
exp     = None
PUMPSET = None
LINK    = None                 ## LinkSupervisor
BOARD   = None                 ## Dashboard: volume / run-time integrator
DECK    = None                 ## PumpDeck controller
ROUTES  = {}
NUMBERS = []                   ## pump numbers the board actually reports
REVERSED_NOW = []              ## pumps the board last reported reversed
CONSOLE = Console()


def emit(msg):
	CONSOLE.print(msg)


def distinct():
	"""Pump numbers that address a bridge of their own -- push and read these."""
	return [t for t, _ in columns(NUMBERS or PUMP_NUMBERS, ROUTES)]


## ---------------------------------------------------------------- setup
def create_exp():
	global exp, scope
	scope = ScopeAssembly.current
	exp = Experiment.Construct(["pump", "deck", "control"],
								user=True, eid=True, date=True, time=True,
								scopeid=True)
	## Same stream as the keypad script, so the records read alike.
	## applied_speed is the unit speed a SPEED press set.
	exp.new_measurementstream("keypress",
								measurements=["pump", "verb", "value", "applied_speed"])
	exp.attribs["pumps"] = list(PUMP_NUMBERS)
	exp.attribs["simulated"] = False
	exp.attribs["fluid_moved"] = True
	exp.attribs["input"] = "touchscreen deck"
	emit("[green]Experiment ready.[/] Now run connect().")
	return exp


def _on_incident(inc):
	if inc.get("recovered") and DECK is not None:
		## the board may have rebooted under the link: put the direction back
		threading.Thread(target=set_direction, daemon=True).start()
	if exp is None:
		return
	exp.logs.setdefault("link_incidents", []).append(inc)
	del exp.logs["link_incidents"][:-200]


def set_direction(reversed_pumps=None):
	"""Apply REVERSED on the board (or the pumps given; () = all forward).
	Idempotent. Returns the pumps the board reports reversed, or None."""
	global REVERSED, REVERSED_NOW
	if reversed_pumps is not None:
		REVERSED = tuple(reversed_pumps)
	dev = pump_device("pumpset")
	if dev is None or LINK is None:
		emit("[red]Not connected[/] -- direction not set.")
		return None
	rev = set(ROUTES.get(n, n) for n in REVERSED)
	if 9 in rev:
		emit("[yellow]Pump 9 (DFR0523) cannot be reversed from here[/] -- left as is.")
	wanted = dict((t, t in rev) for t in distinct() if t != 9)
	ok, out = LINK.call("direction", dev.device.exec_,
						_DIRECTION_CODE.replace("WANTED", repr(wanted)), timeout=10)
	try:
		now = sorted(ast.literal_eval(out.decode().strip())) if ok else None
	except (ValueError, SyntaxError, AttributeError):
		now = None
	if now is None:
		emit("[red]Could not set the pump direction.[/] {}".format(LINK.summary()))
		return None
	REVERSED_NOW = now
	want = sorted(t for t, w in wanted.items() if w)
	if now != want:
		emit("[red]Direction mismatch:[/] wanted {} reversed, the board reports {}.".format(
			want, now))
	else:
		emit("[green]Reversed (host):[/] {}".format(
			", ".join(DECK.label(t) if DECK else "pump{}".format(t) for t in now)
			or "none -- all forward"))
	if exp is not None:
		exp.attribs["reversed"] = list(now)
	return now


def _read_routes():
	"""The board's routes(); {} if it has none (older circuit, or not patched)."""
	dev = pump_device("pumpset")
	if dev is None:
		return {}
	ok, out = LINK.call("routes", dev, "globals().get('routes', dict)()")
	if not ok or not isinstance(out, dict):
		emit("[yellow]Could not read routes() from the board[/] -- assuming every "
			 "pump has its own bridge.")
		return {}
	return dict((int(k), int(v)) for k, v in out.items())


def connect(numbers=PUMP_NUMBERS):
	"""Bind the pump board, read its routing, push the envelope, preflight."""
	global scope, PUMPSET, LINK, BOARD, DECK, ROUTES, NUMBERS
	scope = ScopeAssembly.current
	if getattr(scope, "pumpset", None) is None:
		emit("[red]Not connected:[/] scope.pumpset missing.")
		emit("  [dim]Mount the pump Pico first -- running "
			 "8ch_drv8833_pumpctrl.[/dim]")
		return None

	if LINK is not None:
		LINK.stop()
	PUMPSET = RemotePumpSet(numbers=numbers)
	LINK = LinkSupervisor(PUMPSET, on_incident=_on_incident).start()

	states = LINK.state()
	if not states:
		emit("[red]Pumps did not answer.[/] {}".format(LINK.summary()))
		return None
	NUMBERS = [n for n in numbers if n in states]
	missing = [n for n in numbers if n not in states]
	if missing:
		emit("[yellow]The board has no pump {}[/] -- they are left off the deck. "
			 "(pump 9 is missing when the DFR0523 failed to start.)".format(missing))
	ROUTES = _read_routes()
	if ROUTES:
		emit("[yellow]Shared bridges:[/] {} -- one deck column each.".format(
			", ".join("pump{} -> pump{}".format(a, b) for a, b in sorted(ROUTES.items()))))

	BOARD = Dashboard(PUMPSET, roles=PUMP_ROLES)
	DECK = PumpDeck(LINK, PUMPSET, NUMBERS, routes=ROUTES, roles=PUMP_ROLES,
					board=BOARD, on_command=_record, on_marker=mark)

	emit("[yellow]REAL PUMPS[/] via scope.pumpset -> bridges {}".format(distinct()))
	if exp is not None:
		exp.attribs["backend"] = "RemotePumpSet"
		exp.attribs["routes"] = dict(ROUTES)
	set_direction()

	emit("[bold]Applying speed envelope[/bold]")
	env.push(ENVELOPE, PUMPSET, LINK, numbers=distinct(), emit=emit)
	env.verify(ENVELOPE, LINK.state(), numbers=distinct(), emit=emit)
	if exp is not None:
		exp.attribs["envelope"] = dict((k, dict(v)) for k, v in ENVELOPE.items())

	cal = BOARD.load_calibration(refresh=True)
	BOARD.reset_volumes()
	emit("[green]Calibration loaded[/] for pump(s) {}".format(sorted(cal)) if cal else
		 "[dim]No pump has a calibration -- the deck shows run time, not ml.[/dim]")
	preflight()
	return PUMPSET


def preflight(verbose=True):
	"""Is this rig fit to start? Reports, never fixes."""
	if LINK is None:
		emit("[red]Run connect() first.[/]")
		return False
	states = LINK.state()
	if not states:
		emit("[red]Pumps did not answer.[/] {}".format(LINK.summary()))
		return False
	ok = True
	if env.diff(ENVELOPE, states, numbers=distinct()):
		ok = False
		if verbose:
			env.verify(ENVELOPE, states, numbers=distinct(), emit=emit)
	running = [n for n in distinct()
			   if states.get(n, {}).get("fast") or states.get(n, {}).get("pulse")]
	if running:
		emit("[yellow]Already running:[/] pump(s) {} -- the board kept them going "
			 "across the reconnect, which is by design.".format(running))
	if verbose and ok:
		emit("[green]Preflight clear.[/] deck() when ready.")
	return ok


## ---------------------------------------------------------------- the deck
def deck():
	"""The touchscreen deck. Returns when you leave it; the pumps keep running."""
	if DECK is None:
		emit("[red]Run connect() first.[/]")
		return None
	history = open_deck(DECK, title="pumps 8+1", banner="REAL PUMPS")
	emit("[dim]{} commands sent, {} failed. Pumps are STILL RUNNING -- stop() or "
		 "panic() to stop them.[/dim]".format(DECK.sent, DECK.failed))
	emit(LINK.summary())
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
	exp.mstreams["keypress"](pump=n, verb=verb, value=value, applied_speed=speed)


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
	if exp is None:
		log.warning("%s %s not logged: no experiment open", kind, phase)
		if not from_deck:
			emit("[yellow]{} {}: no experiment open -- not logged.[/]".format(kind, phase))
		return False
	exp.log(kind, attribs={"phase": phase, "source": "deck" if from_deck else "console"})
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
	"""What the host will push, beside what the board currently reports."""
	states = LINK.state() if LINK is not None else {}
	bad = env.diff(ENVELOPE, states, numbers=distinct()) or {}
	table = Table(title="speed envelope -- host vs board")
	for col in ("pump", "heads", "role", "fast", "band", "set", "duty", "kick", "board"):
		table.add_column(col)
	for t, heads in columns(NUMBERS or PUMP_NUMBERS, ROUTES):
		s = ENVELOPE.get(t, {})
		table.add_row(str(t), "+".join(map(str, heads)), PUMP_ROLES.get(t, "perfusion"),
					  str(s.get("fast_speed")),
					  "{}-{}".format(s.get("slow_min"), s.get("slow_max")),
					  str(s.get("slow_speed")),
					  "continuous" if s.get("continuous") else str(s.get("pulse_duty")),
					  str(s.get("kick")),
					  "[red]MISMATCH[/]" if t in bad else "[green]ok[/]")
	CONSOLE.print(table)
	return dict(ENVELOPE)


def set_envelope(n, apply_now=True, **kwargs):
	"""set_envelope(6, fast_speed=0.10) -- change and push. Aliases resolve."""
	n = ROUTES.get(n, n)
	try:
		spec = env.update(ENVELOPE, n, **kwargs)
	except ValueError as err:
		emit("[red]{}[/]".format(err))
		return None
	if n in set(ROUTES) | set(ROUTES.values()):
		if float(spec.get("fast_speed", 0)) > PERFUSION_FAST:
			emit("[yellow]pump{} drives two heads on one bridge[/] -- fast {} is "
				 "above {}; watch for an overcurrent latch.".format(
					 n, spec["fast_speed"], PERFUSION_FAST))
	if apply_now and LINK is not None:
		env.push(ENVELOPE, PUMPSET, LINK, numbers=[n], emit=emit)
		env.verify(ENVELOPE, LINK.state(), numbers=[n], emit=emit)
	return spec


## ---------------------------------------------------------------- link
def link():
	"""Link health. Never touches the port -- safe to call any time."""
	if LINK is None:
		emit("[red]Not connected.[/]")
		return None
	h = LINK.health()
	emit("[bold]{}[/bold]".format(LINK.summary()))
	if not h["repair_thread"]:
		emit("[red]The repair thread is not alive[/] -- run connect() again.")
	for inc in LINK.incidents(5):
		emit("  [dim]{}  {}  {}[/dim]".format(
				time.strftime("%H:%M:%S", time.localtime(inc["t"])),
				inc["where"], inc["error"][:80]))
	return h


def resume():
	"""Leave a DOWN link and start trying again. Deliberately manual."""
	if LINK is None:
		return False
	emit("[yellow]Retrying the link.[/]")
	return LINK.resume()


def reset_board(wait_s=3.0):
	"""Reboot the pump Pico. The pumps stop for the couple of seconds it takes;
	the circuit restores them from pumpstate.txt on the way up."""
	ok = hard_reset("pumpset", wait_s=wait_s)
	if ok and LINK is not None:
		LINK.resume()
		set_direction()                 ## the reboot rebuilt the motors forward
	return ok


## ---------------------------------------------------------------- status / stop
def status():
	"""One-shot table, one row per bridge."""
	if LINK is None:
		emit("[red]Not connected.[/]")
		return None
	states = LINK.state()
	if not states:
		emit("[red]No answer from the pumps.[/] {}".format(LINK.summary()))
		return None
	CONSOLE.print(BOARD.table(dict((n, states[n]) for n in distinct() if n in states)))
	if ROUTES:
		emit("[dim]shared bridges: {}[/dim]".format(ROUTES))
	emit("[dim]reversed (host): {}[/dim]".format(REVERSED_NOW or "none"))
	emit(LINK.summary())
	return states


def stop():
	"""Stop the pumps and close the record."""
	if LINK is None:
		emit("[red]Not connected.[/]")
		return False
	ok = LINK.stop_all()
	emit("[green]Pumps stopped.[/]" if ok else
		 "[red]Could not stop the pumps[/] -- {}".format(LINK.summary()))
	if exp is not None:
		try:
			exp.attribs["volumes_ml"] = BOARD.volumes()
			exp.attribs["runtimes_s"] = BOARD.runtimes()
			exp.__save__()
		except Exception as err:
			log.error("saving the experiment failed: %s", err)
	return ok


def panic():
	"""Stop everything, now. Bypasses the supervisor's DOWN state."""
	emit("[bold red]PANIC[/bold red]")
	try:
		ScopeAssembly.current.pumpset.stop_all()
		emit("[green]Pumps stopped.[/]")
		return True
	except Exception as err:
		emit("[red]Direct stop failed:[/] {}".format(err))
		emit("  [dim]The board keeps pumping without the host. "
			 "reset_board(), or pull the pump supply.[/dim]")
		return False


def shutdown():
	"""Release the repair thread. Call before dropping the script."""
	if DECK is not None:
		DECK.stop()
	if LINK is not None:
		LINK.stop()
	return True


emit("[bold]pump_deck_control[/bold] -- 8+1 pumps, REAL. "
	 "create_exp() -> connect() -> deck()")
