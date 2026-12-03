"""
The pooled pump deck, driving simulated pump boards. Nothing moves.

AI Generated -- written by Claude (Anthropic), 2026-12-02. The rehearsal twin of
scripts/chambertests/pump_deck_control.py: the same pool (actuators/pumps/
pool.py), the same deck and selection screen, one LinkSupervisor per board --
but each Pico is a SimPumpSet shaped like its pico_firmware circuit, behind a
small delay that stands in for the serial round trip. The 8ch board is wired as
under the 1 Dec patch (5 -> 6, 7 -> 8 share a bridge).

Runs in the trappyscopes CLI, or in a plain Python from the repository root:

	exec(open("scripts/toyexps/pump_deck_test.py").read())     # opens the deck
	select()          # the selection screen (pumps, air, fwd / REV), then the deck
	deck()            # reopen the deck; q / Esc / Exit leave it
	air("8ch", "4ch") # AIR to two ports at once;  air()  = mains
	status()          # one row per column, and the beeps per board
	stop()            # stop every pump
	connect(SIM_BOARDS[:1])   # one board only

Shelves go to a temporary folder, not ~/trappyverse/state.

author: Yatharth Bhasin
date: 02-December-2026
licence: MIT Licence
"""

import tempfile
import time

from rich.console import Console

from actuators.pumps.simulated import SimPump, SimPumpSet
from actuators.pumps.dashboard import Dashboard
from actuators.pumps.supervisor import LinkSupervisor
from actuators.pumps.pool import (PumpBoard, PumpPool, selection_rows, preview,
								  save_selection, load_selection, reverse_sets)
from actuators.pumps.pumpdeck import PumpDeck, open_deck, columns, select_pumps

## The three unified pump circuits: perfusion count, shared bridges, air port.
SIM_CIRCUITS = {
	"8ch_drv8833_pumpctrl":             {"rig": "8ch", "n": 8, "routes": {5: 6, 7: 8}, "air": 9},
	"4ch_drv8833_pumpctrl":             {"rig": "4ch", "n": 4, "routes": {}, "air": 5},
	"2ch_peristat_kitroniks_vx_shield": {"rig": "2ch", "n": 2, "routes": {}, "air": 3},
}
SIM_BOARDS = [("pumps8", "8ch_drv8833_pumpctrl"),     ## mount order
			  ("pumps4", "4ch_drv8833_pumpctrl"),
			  ("pumps2", "2ch_peristat_kitroniks_vx_shield")]
SIM_AIR = ("4ch",)                  ## only that port has a head on it
SIM_SKIP = {}
SIM_REVERSE = {"8ch": "all"}
SIM_LATENCY_S = 0.03
BEEP_MS = 35

## Kept in step with pump_deck_control.py.
SIM_PERFUSION = dict(fast_speed=0.5, slow_min=0.03, slow_max=0.20,
					 pulse_on_s=5, pulse_off_s=55, continuous=False, slow_speed=0.081)
SIM_AIRPUMP = dict(fast_speed=1.0, slow_min=0.45, slow_max=1.0,
				   continuous=True, slow_speed=1.0)
SIM_STATEDIR = tempfile.mkdtemp(prefix="pumpshelves_")
SIM_CONSOLE = Console()


class SimWire:
	"""A SimPumpSet behind a delay, standing in for one serial link."""

	def __init__(self, pumpset, latency_s=SIM_LATENCY_S):
		self.inner, self.latency_s = pumpset, latency_s

	def _wait(self):
		if self.latency_s:
			time.sleep(self.latency_s)

	def __getitem__(self, n):
		return self.inner[n]

	def numbers(self):
		return self.inner.numbers()

	def command(self, line, beep_ms=0):
		self._wait()
		return self.inner.command(line, beep_ms)

	def state(self):
		self._wait()
		return self.inner.state()

	def stop_all(self, beep_ms=0):
		self._wait()
		return self.inner.stop_all(beep_ms)

	def beep(self, ms=35):
		return self.inner.beep(ms)

	def set_reverse(self, n, flag=True):
		self._wait()
		return self.inner.set_reverse(n, flag)

	def is_reversed(self, n):
		return self.inner.is_reversed(n)


def build_sim_board(device, circuit, latency_s=SIM_LATENCY_S, routes=None):
	c = SIM_CIRCUITS[circuit]
	routes = c["routes"] if routes is None else routes
	pumps = {}
	for n in range(1, c["n"] + 1):
		if n not in routes:
			pumps[n] = SimPump(name="pump{}_{}".format(n, c["rig"]),
							   ml_per_min=42.0 + n, **SIM_PERFUSION)
	for a, b in routes.items():
		pumps[a] = pumps[b]
	pumps[c["air"]] = SimPump(name="airpump_{}".format(c["rig"]), ml_per_min=30.0,
							  **SIM_AIRPUMP)
	wire = SimWire(SimPumpSet(pumps, buzzer=True), latency_s)
	return PumpBoard(device, c["rig"], range(1, c["n"] + 1), routes=routes, air=c["air"],
					 pumpset=wire, circuit=circuit, uid="sim-" + device,
					 link=LinkSupervisor(wire, name=device))


## ---------------------------------------------------------------- state
sim_exp = None
BOARDS, POOL, BOARD, DECK = [], None, None, None


def _build(skip, air):
	global POOL, BOARD, DECK
	if DECK is not None:
		DECK.stop()
	POOL = PumpPool(BOARDS, air=tuple(air), skip=skip, beep_ms=BEEP_MS,
					statedir=SIM_STATEDIR)
	BOARD = Dashboard(POOL, roles=POOL.roles(), simulated=True)
	DECK = PumpDeck(POOL, POOL, POOL.numbers(), routes=POOL.routes(), roles=POOL.roles(),
					board=BOARD, on_command=_record, on_marker=mark,
					tags=POOL.tags() if len(BOARDS) > 1 else None)
	return POOL


def connect(boards=None, latency_s=SIM_LATENCY_S):
	global BOARDS
	for b in BOARDS:
		b.link.stop()
	BOARDS = [build_sim_board(d, c, latency_s) for d, c in (boards or SIM_BOARDS)]
	for b in BOARDS:
		b.link.start()                       ## warns: no serial port to arm
	_build(SIM_SKIP, SIM_AIR)
	POOL.set_direction(SIM_REVERSE)
	SIM_CONSOLE.print("[green]Simulated pump boards[/] -- " +
					  preview(BOARDS, SIM_SKIP, SIM_AIR))
	return POOL


def select():
	global SIM_REVERSE
	start = load_selection(BOARDS, SIM_STATEDIR) or (SIM_SKIP, list(SIM_AIR))
	got = select_pumps(selection_rows(BOARDS), skip=start[0], air=start[1],
					   reverse=reverse_sets(BOARDS, SIM_REVERSE),
					   preview=lambda s, a: preview(BOARDS, s, a), title="pumps (sim)")
	if got is None:
		return None
	save_selection(BOARDS, got["skip"], got["air"], SIM_STATEDIR)
	_build(got["skip"], got["air"])
	SIM_REVERSE = got["reverse"]
	POOL.set_direction(SIM_REVERSE)
	return deck()


def deck():
	if DECK is None:
		connect()
	history = open_deck(DECK, title="pumps", banner="SIMULATED")
	SIM_CONSOLE.print("[dim]{} commands sent, {} failed. The simulated pumps keep "
					  "running -- stop() stops them.[/dim]".format(DECK.sent, DECK.failed))
	return history


def air(*boards):
	_build(dict((k, v) for k, v in POOL.skipped.items() if v), boards)
	return [b.label for b in POOL.air]


def status():
	states = POOL.state()
	cols = [t for t, _ in columns(POOL.numbers(), POOL.routes())]
	SIM_CONSOLE.print(BOARD.table(dict((n, states[n]) for n in cols if n in states)))
	SIM_CONSOLE.print("beeps: " + ", ".join("{} {}".format(b.label, b.pumpset.inner.beeps)
											for b in BOARDS))
	return states


def stop():
	ok = POOL.stop_all() if POOL is not None else False
	SIM_CONSOLE.print("[green]Simulated pumps stopped.[/]" if ok else "[red]Not stopped.[/]")
	return ok


## ---------------------------------------------------------------- record
def create_exp():
	"""Optional: record the rehearsal like a real run, marked simulated."""
	global sim_exp
	from expframework.experiment import Experiment
	sim_exp = Experiment.Construct(["pump", "deck", "sim"],
								   user=True, eid=True, date=True, time=True, scopeid=True)
	sim_exp.new_measurementstream("keypress",
								  measurements=["pump", "verb", "value", "applied_speed"])
	sim_exp.attribs["simulated"] = True
	sim_exp.attribs["fluid_moved"] = False
	return sim_exp


def _record(line):
	if sim_exp is None:
		return
	from actuators.pumps import parse_line
	parsed = parse_line(line)
	if parsed is None:
		sim_exp.mstreams["keypress"](pump="all", verb="STOP", value=True, applied_speed=0.0)
		return
	n, verb, value = parsed
	sim_exp.mstreams["keypress"](pump="air" if n == POOL.AIR else n, verb=verb, value=value,
								 applied_speed=DECK.unit_speed(n) if verb == "SPEED" else None)


def mark(name, on):
	name = str(name).upper()
	if name not in ("BLEACH", "AERATION"):
		return False
	if sim_exp is None:
		return True                          ## logged on the deck only
	attribs = {"phase": "start" if on else "end", "source": "deck"}
	if name == "AERATION":
		running = bool(POOL.air and DECK.is_running(POOL.AIR))
		attribs["air_source"] = "+".join(b.label for b in POOL.air) if running else "mains"
	sim_exp.log({"BLEACH": "bleach_clean", "AERATION": "media_aeration"}[name],
				attribs=attribs)
	sim_exp.__save__()
	return True


connect()
deck()
