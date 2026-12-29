"""
The pooled pump deck, driving simulated pump boards. Nothing moves.

AI Generated -- written by Claude (Anthropic), 2026-12-02; since 2026-12-09
it runs scripts/pumps/pump_deck_control.py ITSELF against simulated boards,
so the rehearsal and the real run share one code path. Each Pico is a
SimPumpSet laid out like its pico_firmware circuit (actuators/pumps/
simulated.py sim_board), behind a small delay that stands in for the serial
round trip. Every board has a `pumpset` and a `buzzer` of the same name, as
the real ones do.

Runs in the trappyscopes CLI, or in a plain Python from the repository root:

	exec(open("scripts/pumps/pump_deck_test.py").read())     # opens the deck
	select()          # pumps, air, fwd / REV, the test row; then the deck
	clean()           # the same screen, then the cleaning deck
	deck()            # reopen the deck; q / Esc / Exit leave it
	air("8ch", "4ch") # AIR to two ports at once;  air()  = mains
	status()          # one row per pump, and the beeps per board
	stop()            # stop every pump
	connect(sim_boards(SIM_BOARDS[:1]))   # one board only

Everything else in pump_deck_control.py works the same: test(), deep_clean(),
set_safe(), bands(). Shelves go to a temporary folder, not ~/trappyverse/state.

author: Yatharth Bhasin
date: 02-December-2026
licence: MIT Licence
"""

import tempfile
import time

from rich.console import Console

from actuators.pumps.simulated import sim_board
from actuators.pumps.supervisor import LinkSupervisor
from actuators.pumps.pool import PumpBoard

SIM_BOARDS = [("pumps8", "8ch"), ("pumps4", "4ch"), ("pumps2", "2ch")]   ## mount order
SIM_LATENCY_S = 0.03

PUMPS_SIMULATED = True
PUMPS_STATEDIR = tempfile.mkdtemp(prefix="pumpshelves_")


class SimWire:
	"""A SimPumpSet behind a delay, standing in for one serial link."""

	def __init__(self, pumpset, latency_s=SIM_LATENCY_S):
		self.inner, self.latency_s = pumpset, latency_s

	def __getitem__(self, n):
		return self.inner[n]

	def __getattr__(self, verb):
		fn = getattr(self.inner, verb)

		def call(*args):
			if self.latency_s:
				time.sleep(self.latency_s)
			return fn(*args)
		return call


def sim_boards(spec=SIM_BOARDS, latency_s=SIM_LATENCY_S):
	out = []
	for device, rig in spec:
		ps = sim_board(rig, uid="sim-" + device)
		wire = SimWire(ps, latency_s)
		b = PumpBoard.from_info(device, ps.info(), wire)
		b.link = LinkSupervisor(wire, name=device)
		out.append(b)
	return out


exec(open("scripts/pumps/pump_deck_control.py").read())

AIR = ("4ch",)                       ## only that port has a head on it


def status_beeps():
	Console().print("beeps: " + ", ".join("{} {}".format(b.label, b.pumpset.inner.beeps)
										  for b in BOARDS))


connect(sim_boards())
deck()
