"""AI Generated -- tests for actuators/pumps/pool.py (Claude, 2026-12-02).

	PYTHONPATH=. python tests/test_pumppool.py -v     (from the repository root)
"""

import os
import shelve
import tempfile
import time
import unittest

from actuators.pumps.simulated import SimPump, SimPumpSet
from actuators.pumps.supervisor import LinkSupervisor
from actuators.pumps.pool import (PumpBoard, PumpPool, preview, save_selection,
								  load_selection, selection_rows, reverse_sets,
								  FirmwareTooOld, is_pump_circuit)
from actuators.pumps import envelope as env

CIRC = {"8ch": (8, {5: 6, 7: 8}, 9), "4ch": (4, {}, 5), "2ch": (2, {}, 3)}


class Wire:
	def __init__(self, ps):
		self.inner, self.calls, self.down = ps, [], False

	def _go(self, what):
		if self.down:
			raise IOError("board gone")
		self.calls.append(what)

	def __getitem__(self, n):
		return self.inner[n]

	def command(self, line, beep_ms=0):
		self._go(("command", line))
		return self.inner.command(line, beep_ms)

	def state(self):
		self._go("state")
		return self.inner.state()

	def stop_all(self, beep_ms=0):
		self._go("stop_all")
		return self.inner.stop_all(beep_ms)

	def set_reverse(self, n, flag=True):
		self._go(("set_reverse", n, flag))
		return self.inner.set_reverse(n, flag)

	def is_reversed(self, n):
		return self.inner.is_reversed(n)


def board(rig, device=None, buzzer=True):
	n, routes, air = CIRC[rig]
	pumps = {}
	for i in range(1, n + 1):
		if i not in routes:
			pumps[i] = SimPump(name="pump{}_{}".format(i, rig))
	for a, b in routes.items():
		pumps[a] = pumps[b]
	pumps[air] = SimPump(name="airpump_" + rig, continuous=True)
	w = Wire(SimPumpSet(pumps, buzzer=buzzer))
	return PumpBoard(device or "pumps" + rig, rig, range(1, n + 1), routes=routes, air=air,
					 pumpset=w, uid="u" + rig, link=LinkSupervisor(w, name="t"))


def pool(air=("4ch",), skip=None, beep_ms=35, statedir=None, rigs=("8ch", "4ch", "2ch")):
	bs = [board(r) for r in rigs]
	return bs, PumpPool(bs, air=air, skip=skip, beep_ms=beep_ms, statedir=statedir)


class Numbering(unittest.TestCase):
	def test_series(self):
		bs, p = pool()
		self.assertEqual(p.numbers(), list(range(1, 16)))
		self.assertEqual(p.routes(), {5: 6, 7: 8})
		self.assertEqual(p.locate(9), [(bs[1], 1)])
		self.assertEqual(p.locate(14), [(bs[2], 2)])
		self.assertEqual(p.AIR, 15)
		self.assertEqual(p.pump_map()[8]["uid"], "pump1_4ch_u4ch")

	def test_skip_tomorrow(self):
		bs, p = pool(skip={"8ch": (5, 6, 7, 8)}, rigs=("8ch", "4ch"))
		self.assertEqual(p.numbers(), list(range(1, 10)))     ## P1-P8 + AIR
		self.assertEqual(p.locate(5), [(bs[1], 1)])
		self.assertEqual(p.routes(), {})
		self.assertIn("P1-P4 = 8ch 1-4", preview(bs, {"8ch": (5, 6, 7, 8)}, ["4ch"]))

	def test_skipping_one_head_drops_its_bridge(self):
		bs, p = pool(skip={"8ch": (5,)}, rigs=("8ch",))
		self.assertEqual(p.numbers(), [1, 2, 3, 4, 5, 6])     ## 1-4, 7+8 -> 5, 6
		self.assertEqual(p.skipped["8ch"], [5, 6])

	def test_mains_has_no_air(self):
		bs, p = pool(air=())
		self.assertNotIn(p.AIR, p.numbers())
		self.assertEqual(p.roles(), {})


class Commands(unittest.TestCase):
	def test_routed_and_beeped(self):
		bs, p = pool()
		p.command("PUMP 10 POWER ON")
		self.assertIn(("command", "PUMP 2 POWER ON"), bs[1].pumpset.calls)
		self.assertTrue(bs[1].pumpset.inner[2].is_fast())
		self.assertEqual([b.pumpset.inner.beeps for b in bs], [0, 1, 0])

	def test_air_to_every_selected_port_only(self):
		bs, p = pool(air=("8ch", "2ch"))
		p.command("PUMP {} POWER ON".format(p.AIR))
		self.assertTrue(bs[0].pumpset.inner[9].is_fast())
		self.assertTrue(bs[2].pumpset.inner[3].is_fast())
		self.assertFalse(bs[1].pumpset.inner[5].is_fast())
		self.assertEqual([b.pumpset.inner.beeps for b in bs], [1, 0, 1])

	def test_stop_all_every_board(self):
		bs, p = pool()
		for n in (1, 9, 13):
			p.command("PUMP {} POWER ON".format(n))
		bs[1].pumpset.inner[5].fast_on()                     ## an unused air port
		self.assertTrue(p.stop_all())
		self.assertFalse(any(pp.running() for b in bs for pp in b.pumpset.inner.pumps.values()))

	def test_silent_and_no_buzzer(self):
		bs, p = pool(beep_ms=0)
		p.command("PUMP 1 POWER ON")
		self.assertEqual(bs[0].pumpset.inner.beeps, 0)
		b = board("2ch", buzzer=False)
		PumpPool([b]).command("PUMP 1 POWER ON")
		self.assertTrue(b.pumpset.inner[1].is_fast())

	def test_one_board_down(self):
		bs, p = pool()
		bs[1].pumpset.down = True
		ok, _ = p.call("command", p.command, "PUMP 10 POWER ON")
		self.assertFalse(ok)
		ok, _ = p.call("command", p.command, "PUMP 1 POWER ON")
		self.assertTrue(ok)
		p.state()
		self.assertIn("4ch", p.summary())

	def test_envelope_push(self):
		bs, p = pool(air=("4ch",))
		envl = dict((n, {"fast_speed": 0.5, "slow_min": 0.03, "slow_max": 0.2,
						 "slow_speed": 0.081}) for n in p.numbers() if n != p.AIR)
		envl[p.AIR] = {"fast_speed": 1.0, "slow_min": 0.45, "slow_max": 1.0, "slow_speed": 1.0}
		applied, missing = env.push(envl, p, p, numbers=[1, 6, 9, p.AIR], emit=lambda *a: None)
		self.assertEqual(missing, {})
		self.assertEqual(bs[1].pumpset.inner[1].fast_speed(), 0.5)
		self.assertEqual(bs[1].pumpset.inner[5].slow_limits(), (0.45, 1.0))
		self.assertFalse(env.diff(envl, p.state(), numbers=[1, 6, 9, p.AIR]))
		self.assertEqual(sum(b.pumpset.inner.beeps for b in bs), 0)


class Direction(unittest.TestCase):
	def test_only_on_change_and_shelved(self):
		d = tempfile.mkdtemp()
		bs, p = pool(statedir=d)
		got = p.set_direction({"8ch": "all"})
		self.assertTrue(got[("8ch", 6)])
		self.assertFalse(got[("4ch", 1)])
		bs[0].pumpset.inner[1].fast_on()
		bs[0].pumpset.calls.clear()
		p.set_direction({"8ch": "all"})                       ## already so: no stop
		self.assertTrue(bs[0].pumpset.inner[1].is_fast())
		self.assertFalse([c for c in bs[0].pumpset.calls if c[0] == "set_reverse"])
		self.assertEqual(sum(b.pumpset.inner.beeps for b in bs), 0)
		with shelve.open(os.path.join(d, "pump5_8ch_u8ch"), flag="r") as s:
			self.assertTrue(s["reversed"])
			self.assertEqual(s["number"], 5)

	def test_selection_remembered(self):
		d = tempfile.mkdtemp()
		bs, p = pool(rigs=("8ch", "4ch"))
		self.assertIsNone(load_selection(bs, d))
		save_selection(bs, {"8ch": [5, 6, 7, 8]}, ["4ch"], d)
		skip, air = load_selection(bs, d)
		self.assertEqual(skip, {"8ch": [6, 8]})              ## bridge targets
		self.assertEqual(air, ["4ch"])
		self.assertEqual(PumpPool(bs, air=air, skip=skip).numbers(), list(range(1, 10)))
		self.assertEqual(selection_rows(bs)[0]["cols"][4], (6, "5+6"))


class FakePico:
	"""Evaluates the probe's expressions in a dict standing in for the board's
	globals -- which is what globals() means inside them."""

	def __init__(self, **g):
		self.g = g

	def __call__(self, expr, timeout=10):
		return eval(expr, self.g)


def kitronik(circuit="2ch_peristat_kitroniks_vx_shield", running=True, api=True, rig="2ch"):
	board = type("board", (), {"circuit_id": circuit, "name": "pico_pumps_2ch"})
	g = {"board": board}
	if running:
		ps = SimPumpSet({1: SimPump(name="pump1_" + rig), 2: SimPump(name="pump2_" + rig),
						 3: SimPump(name="airpump_" + rig)})
		g.update(pumpset=ps, routes=lambda: {})
		if api:
			g["set_reverse"] = ps.set_reverse
			g["RIG"] = rig
	return FakePico(**g)


class Probe(unittest.TestCase):
	"""2026-12-03: a pump board is any board with a pumpset."""

	def test_listed_circuit(self):
		b = PumpBoard.probe("pico_pumps_2ch", kitronik())
		self.assertEqual((b.rig, b.numbers, b.air), ("2ch", [1, 2], 3))

	def test_unlisted_circuit_still_joins(self):
		b = PumpBoard.probe("pico_pumps_2ch", kitronik(circuit="kitronik_rebuild_v3"))
		self.assertEqual((b.rig, b.numbers, b.air, b.circuit),
						 ("2ch", [1, 2], 3, "kitronik_rebuild_v3"))

	def test_circuit_not_running_is_not_too_old(self):
		self.assertIsNone(PumpBoard.probe("pico_pumps_2ch", kitronik(running=False)))

	def test_no_board_module(self):
		self.assertIsNone(PumpBoard.probe("x", FakePico()))

	def test_old_firmware(self):
		with self.assertRaises(FirmwareTooOld):
			PumpBoard.probe("pico_pumps_2ch", kitronik(api=False))

	def test_pump_circuit_names(self):
		self.assertTrue(is_pump_circuit("2ch_peristat_kitroniks_vx_shield"))
		self.assertTrue(is_pump_circuit("8ch_drv8833_pumpctrl"))
		self.assertFalse(is_pump_circuit("pimoroni_rgb_sparkly_rainbows_cntlr"))
		self.assertFalse(is_pump_circuit(None))


class Screen(unittest.TestCase):
	def test_thirteen_columns_fit_80x24(self):
		import io
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.data_structures import Size
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output.vt100 import Vt100_Output
		from actuators.pumps.pumpdeck import PumpDeck, make_view
		bs, p = pool()
		ctl = PumpDeck(p, p, p.numbers(), routes=p.routes(), roles=p.roles(), tags=p.tags())
		self.assertEqual(len(ctl.targets()), 13)
		out = io.StringIO()
		with create_pipe_input() as inp, create_app_session(
				input=inp, output=Vt100_Output(out, lambda: Size(rows=24, columns=80),
											   term="xterm")):
			view = make_view(ctl)
			inp.send_text("q")
			view.run()
		text = out.getvalue()
		self.assertNotIn("too small", text)
		self.assertIn("AIR", text)
		self.assertIn("P13", text)

	def test_selector_start(self):
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output import DummyOutput
		from actuators.pumps.pumpdeck import select_pumps
		bs, p = pool(rigs=("8ch", "4ch"))
		with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
			inp.send_text(" ")                 ## first pad: 8ch 1 -> excluded
			for _ in range(2):
				inp.send_text("\x1b[B")          ## down to the bottom row
			for _ in range(3):
				inp.send_text("\x1b[C")          ## right to START DECK
			inp.send_text(" ")
			got = select_pumps(selection_rows(bs), air=["8ch"])
		self.assertEqual(got, {"skip": {"8ch": [1]}, "air": ["8ch"]})

	def test_selector_direction_row(self):
		"""2026-12-03: a fwd / REV row under each board; the result feeds
		set_direction() as it is."""
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output import DummyOutput
		from actuators.pumps.pumpdeck import select_pumps
		bs, p = pool(rigs=("8ch", "4ch"))
		start = reverse_sets(bs, {"8ch": [1, 2, 3, 5, 6, 7, 8, "air"]})
		self.assertEqual(start, {"8ch": [1, 2, 3, 6, 8, 9], "4ch": []})
		with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
			inp.send_text("\x1b[B")              ## 8ch dir row
			for _ in range(3):
				inp.send_text("\x1b[C")          ## 8ch 4
			inp.send_text(" ")                   ## 4 -> REV
			inp.send_text("\x1b[D")
			inp.send_text(" ")                   ## 3 -> fwd
			for _ in range(3):
				inp.send_text("\x1b[B")          ## past 4ch and its dir row to the bottom
			for _ in range(5):
				inp.send_text("\x1b[D")          ## ALL ON
			for _ in range(3):
				inp.send_text("\x1b[C")          ## START DECK
			inp.send_text(" ")
			got = select_pumps(selection_rows(bs), air=["8ch"], reverse=start)
		self.assertEqual(got["reverse"], {"8ch": [1, 2, 4, 6, 8, 9], "4ch": []})
		self.assertEqual(got["skip"], {})
		p.set_direction(got["reverse"])
		inner = bs[0].pumpset.inner
		self.assertEqual(sorted(n for n in inner.pumps if inner.is_reversed(n)),
						 [1, 2, 4, 5, 6, 7, 8, 9])


if __name__ == "__main__":
	unittest.main()
