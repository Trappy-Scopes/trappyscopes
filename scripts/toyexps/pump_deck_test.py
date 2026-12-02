"""
The 8+1 pump deck, driving simulated pumps. Nothing moves.

AI Generated -- written by Claude (Anthropic), 2026-12-02. The rehearsal twin of
scripts/chambertests/pump_deck_control.py: the same deck (actuators/pumps/
pumpdeck.py) and the same LinkSupervisor, but the board is replaced by SimPumps
built to the 8ch_drv8833_pumpctrl envelope, wired the way that circuit is under
the 1 Dec patch -- pump5 and pump6 are one object (two heads on one bridge), and
so are pump7 and pump8. A small delay on every call stands in for the serial
round trip, so the deck's threading is exercised the way the real link would.

Runs in the trappyscopes CLI, or in a plain Python from the repository root:

	exec(open("scripts/toyexps/pump_deck_test.py").read())     # opens the deck
	deck()            # reopen it later; q / Esc / Exit leave it
	status()          # one row per bridge
	stop()            # stop every pump
	repair()          # the wiring fixed: routes {} -> nine columns

No experiment is made unless you call create_exp() first.

author: Yatharth Bhasin
date: 02-December-2026
licence: MIT Licence
"""

import logging as log
import time

from rich.console import Console

from actuators.pumps.simulated import SimPump, SimPumpSet
from actuators.pumps.dashboard import Dashboard
from actuators.pumps.supervisor import LinkSupervisor
from actuators.pumps.pumpdeck import PumpDeck, open_deck, columns

## Kept in step with ENVELOPE in pump_deck_control.py (pumps 1-8: the 8ch
## firmware defaults; pump 9: the DFR0523).
SIM_PERFUSION = dict(fast_speed=0.12, slow_min=0.03, slow_max=0.20,
					 pulse_on_s=5, pulse_off_s=55, continuous=False, slow_speed=0.083)
SIM_AERATION = dict(fast_speed=1.0, slow_min=0.45, slow_max=1.0,
					continuous=True, slow_speed=1.0)
## Made-up head-to-head spread, ml/min at unit speed 1.0, so the volumes differ.
SIM_ML_PER_MIN = {1: 44.0, 2: 46.5, 3: 43.0, 4: 45.5, 6: 47.0, 8: 42.5, 9: 30.0}
SIM_ROUTES = {5: 6, 7: 8}           ## the 1 Dec wiring patch
SIM_LATENCY_S = 0.03                ## stands in for one raw-REPL round trip
SIM_NUMBERS = tuple(range(1, 10))
SIM_ROLES = {9: "aeration"}
SIM_MARKERS = {"BLEACH": "bleach_clean", "AERATION": "media_aeration"}

SIM_CONSOLE = Console()


class SimWire:
	"""A SimPumpSet behind a delay, standing in for the serial link."""

	def __init__(self, pumpset, latency_s=SIM_LATENCY_S):
		self.inner, self.latency_s = pumpset, latency_s

	def _wait(self):
		if self.latency_s:
			time.sleep(self.latency_s)

	def numbers(self):
		return self.inner.numbers()

	def command(self, line):
		self._wait()
		return self.inner.command(line)

	def state(self):
		self._wait()
		return self.inner.state()

	def stop_all(self):
		self._wait()
		return self.inner.stop_all()


def build_sim_pumpset(routes=SIM_ROUTES):
	"""Eight perfusion SimPumps and the aeration pump, aliased like the circuit:
	every routed number is the SAME object as its target."""
	pumps = {}
	for n in range(1, 9):
		if n not in routes:
			pumps[n] = SimPump(name="pump{}".format(n),
							   ml_per_min=SIM_ML_PER_MIN.get(n, 45.0), **SIM_PERFUSION)
	for src, dst in routes.items():
		pumps[src] = pumps[dst]
	pumps[9] = SimPump(name="pump9", ml_per_min=SIM_ML_PER_MIN[9], **SIM_AERATION)
	return SimPumpSet(pumps)


## ---------------------------------------------------------------- state
sim_exp = None
SIM_SET = None
SIM_LINK = None
SIM_BOARD = None
SIM_DECK = None


def connect(routes=SIM_ROUTES, latency_s=SIM_LATENCY_S):
	global SIM_SET, SIM_LINK, SIM_BOARD, SIM_DECK
	if SIM_LINK is not None:
		SIM_LINK.stop()
	SIM_SET = SimWire(build_sim_pumpset(routes), latency_s)
	SIM_LINK = LinkSupervisor(SIM_SET, name="simpumps")
	SIM_LINK.start()                             ## warns: no serial port to arm
	SIM_BOARD = Dashboard(SIM_SET, roles=SIM_ROLES, simulated=True)
	SIM_DECK = PumpDeck(SIM_LINK, SIM_SET, SIM_NUMBERS, routes=routes, roles=SIM_ROLES,
						board=SIM_BOARD, on_command=_record, on_marker=mark)
	SIM_CONSOLE.print("[green]Simulated 8+1 pumps[/] -- bridges {}{}".format(
		[t for t, _ in columns(SIM_NUMBERS, routes)],
		", shared {}".format(routes) if routes else ""))
	return SIM_SET


def deck():
	if SIM_DECK is None:
		connect()
	history = open_deck(SIM_DECK, title="pumps 8+1", banner="SIMULATED")
	SIM_CONSOLE.print("[dim]{} commands sent, {} failed. The simulated pumps keep "
					  "running -- stop() stops them.[/dim]".format(SIM_DECK.sent,
																   SIM_DECK.failed))
	return history


def repair():
	"""The A channels fixed: no shared bridges, one column per pump."""
	connect(routes={})
	return deck()


def status():
	states = SIM_LINK.state() if SIM_LINK is not None else {}
	shown = dict((t, states[t]) for t in SIM_DECK.targets() if t in states)
	SIM_CONSOLE.print(SIM_BOARD.table(shown))
	return shown


def stop():
	ok = SIM_LINK.stop_all() if SIM_LINK is not None else False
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
	sim_exp.attribs["routes"] = dict(SIM_ROUTES)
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
	sim_exp.mstreams["keypress"](pump=n, verb=verb, value=value,
								 applied_speed=SIM_DECK.unit_speed(n) if verb == "SPEED" else None)


def mark(name, on):
	kind = SIM_MARKERS.get(str(name).upper())
	if sim_exp is None or kind is None:
		return kind is not None              ## logged on the deck only
	sim_exp.log(kind, attribs={"phase": "start" if on else "end", "source": "deck"})
	sim_exp.__save__()
	return True


connect()
deck()
