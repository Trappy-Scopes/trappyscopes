"""AI Generated -- tests for actuators/pumps/pool.py (Claude, 2026-12-02;
reworked 2026-12-09 for pump tables: no routes, direction as board state,
pumpset.info(), shelves by pump name, calibrated bands, test runs).

	PYTHONPATH=. python tests/test_pumppool.py -v     (from the repository root)
"""

import os
import tempfile
import threading
import unittest

from actuators.pumps.simulated import SimPump, SimPumpSet, sim_board
from actuators.pumps.supervisor import LinkSupervisor
from actuators.pumps.pool import (PumpBoard, PumpPool, preview, save_selection,
								  load_selection, selection_rows, reverse_sets,
								  board_reverse, FirmwareTooOld, is_pump_circuit,
								  board_shelf, close_shelves)
from actuators.pumps import envelope as env
from actuators.pumps import calibration as cal


class Wire:
	"""A board's pumpset as the link sees it: records calls, can go down."""

	def __init__(self, ps):
		self.inner, self.calls, self.down = ps, [], False

	def __getitem__(self, n):
		return self.inner[n]

	def __getattr__(self, verb):
		fn = getattr(self.inner, verb)

		def call(*args):
			if self.down:
				raise IOError("board gone")
			self.calls.append((verb,) + args)
			return fn(*args)
		return call


def board(rig, device=None, buzzer=True):
	sim = sim_board(rig, uid="u" + rig)
	sim.buzzer = buzzer
	w = Wire(sim)
	b = PumpBoard.from_info(device or "pumps" + rig, sim.info(), w)
	b.link = LinkSupervisor(w, name="t")
	return b


def pool(air=("4ch",), skip=None, beep_ms=35, statedir=None, rigs=("8ch", "4ch", "2ch")):
	bs = [board(r) for r in rigs]
	return bs, PumpPool(bs, air=air, skip=skip, beep_ms=beep_ms, statedir=statedir)


class Numbering(unittest.TestCase):
	def test_series(self):
		bs, p = pool()
		self.assertEqual(p.numbers(), list(range(1, 16)))   ## 8 + 4 + 2 + AIR
		self.assertEqual(p.routes(), {})
		self.assertEqual(p.locate(9), [(bs[1], 1)])
		self.assertEqual(p.locate(14), [(bs[2], 2)])
		self.assertEqual(p.AIR, 15)
		self.assertEqual(p.pump_map()[8]["name"], "pump1_4ch")
		self.assertEqual(p.pump_map()[8]["head"], "sim-head")
		self.assertEqual(p.tags()[9], "4ch·1")

	def test_skip_any_single_pump(self):
		bs, p = pool(skip={"8ch": (5,)}, rigs=("8ch",))
		self.assertEqual(p.numbers(), [1, 2, 3, 4, 5, 6, 7])   ## no bridge pairing
		self.assertEqual(p.locate(5), [(bs[0], 6)])
		self.assertEqual(p.skipped["8ch"], [5])
		self.assertIn("P1-P4 = 8ch 1-4", preview(bs, {"8ch": (5,)}, []))

	def test_mains_has_no_air(self):
		bs, p = pool(air=())
		self.assertNotIn(p.AIR, p.numbers())
		self.assertEqual(p.roles(), {})


class Commands(unittest.TestCase):
	def test_mapped_and_beeped(self):
		bs, p = pool()
		p.command("PUMP 10 POWER ON")
		self.assertIn(("command", "PUMP 2 POWER ON", 35), bs[1].pumpset.calls)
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
		bs[2].pumpset.inner[1].run_test(0.5, -1)             ## a test run
		self.assertTrue(p.stop_all())
		self.assertFalse(any(pp.running() for b in bs for pp in b.pumpset.inner.pumps.values()))

	def test_each_board_beeps(self):
		"""Two boards with the same object names: each buzzer is its own."""
		bs, p = pool(rigs=("8ch", "2ch"))
		p.beep()
		self.assertEqual([b.pumpset.inner.beeps for b in bs], [1, 1])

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
		envl = dict((n, {"fast_speed": 0.5, "slow_min": 0.03, "slow_max": 0.2})
					for n in p.numbers() if n != p.AIR)
		envl[p.AIR] = {"fast_speed": 1.0, "slow_min": 0.45, "slow_max": 1.0}
		applied, missing = env.push(envl, p, p, numbers=[1, 6, 9, p.AIR], emit=lambda *a: None)
		self.assertEqual(missing, {})
		self.assertEqual(bs[1].pumpset.inner[1].fast_speed(), 0.5)
		self.assertEqual(bs[1].pumpset.inner[5].slow_limits(), (0.45, 1.0))
		self.assertFalse(env.diff(envl, p.state(), numbers=[1, 6, 9, p.AIR]))
		self.assertEqual(sum(b.pumpset.inner.beeps for b in bs), 0)


class TestRuns(unittest.TestCase):
	def test_every_mounted_pump_even_skipped(self):
		bs, p = pool(skip={"8ch": (1, 2, 3)}, air=())
		self.assertEqual(p.test_all(0.2, -1, stagger_s=0), [])
		for b in bs:
			for pump in b.pumpset.inner.pumps.values():
				self.assertEqual(pump.state()["test"], (0.2, -1))
		self.assertEqual(p.stop_test(), [])
		self.assertFalse(any(pp.running() for b in bs for pp in b.pumpset.inner.pumps.values()))

	def test_test_keeps_the_mode(self):
		bs, p = pool(rigs=("2ch",), air=())
		p.command("PUMP 1 PULSE ON")
		p.test_all(1.0, +1, stagger_s=0)
		self.assertEqual(bs[0].pumpset.inner[1].mode(), "test")
		p.stop_test()
		self.assertEqual(bs[0].pumpset.inner[1].mode(), "pulse")


class Direction(unittest.TestCase):
	def setUp(self):
		self.d = tempfile.mkdtemp()

	def tearDown(self):
		close_shelves()

	def test_only_on_change_and_shelved(self):
		bs, p = pool(statedir=self.d)
		got = p.set_direction({"8ch": "all"})
		self.assertTrue(got[("8ch", 6)])
		self.assertFalse(got[("4ch", 1)])
		self.assertEqual(board_reverse(bs)["8ch"], list(range(1, 9)))
		bs[0].pumpset.inner[1].fast_on()
		bs[0].pumpset.calls.clear()
		p.set_direction({"8ch": "all"})                       ## already so: no stop
		self.assertTrue(bs[0].pumpset.inner[1].is_fast())
		self.assertFalse([c for c in bs[0].pumpset.calls if c[0] == "set_direction"])
		self.assertEqual(sum(b.pumpset.inner.beeps for b in bs), 0)
		s = board_shelf(bs[0], 5, self.d, bs)
		self.assertTrue(s["reversed"])
		self.assertEqual(s["number"], 5)
		self.assertEqual(s["head"], "sim-head")
		self.assertTrue(os.path.exists(os.path.join(self.d, "pump5_8ch")) or
						any(f.startswith("pump5_8ch") for f in os.listdir(self.d)))

	def test_selection_remembered(self):
		bs, p = pool(rigs=("8ch", "4ch"))
		self.assertIsNone(load_selection(bs, self.d))
		save_selection(bs, {"8ch": [5, 7]}, ["4ch"], self.d)
		skip, air = load_selection(bs, self.d)
		self.assertEqual(skip, {"8ch": [5, 7]})
		self.assertEqual(air, ["4ch"])
		self.assertEqual(PumpPool(bs, air=air, skip=skip).numbers(), list(range(1, 12)))
		self.assertEqual(selection_rows(bs)[0]["cols"][4], (5, "5"))

	def test_same_rig_twice_gets_device_keys(self):
		a, b = board("2ch", device="left"), board("2ch", device="right")
		save_selection([a, b], {"left": [1]}, [], self.d)
		self.assertTrue(any(f.startswith("pump1_2ch__left") for f in os.listdir(self.d)))


class Calibrated(unittest.TestCase):
	def setUp(self):
		self.d = tempfile.mkdtemp()

	def tearDown(self):
		close_shelves()

	def _calibrate(self, b, local, slope, intercept, head=None):
		s = board_shelf(b, local, self.d)
		safe = (0.03, 0.20)
		pts = [(sp, slope * sp + intercept) for sp in cal.run_speeds(safe)]
		cal.add(s, cal.record(pts, 120, head or b.head(local), safe))

	def test_same_percent_same_flow(self):
		bs, p = pool(rigs=("2ch",), air=(), statedir=self.d)
		self._calibrate(bs[0], 1, 10.0, 0.0)          ## 0.3 .. 2.0 mL/min
		self._calibrate(bs[0], 2, 20.0, -0.2)         ## 0.4 .. 3.8 mL/min
		got = p.bands()
		self.assertAlmostEqual(got["flow"][0], 0.4)
		self.assertAlmostEqual(got["flow"][1], 2.0)
		self.assertTrue(got[1]["calibrated"] and got[2]["calibrated"])
		for n, (slope, b0) in ((1, (10.0, 0.0)), (2, (20.0, -0.2))):
			lo, hi = got[n]["band"]
			self.assertAlmostEqual(slope * lo + b0, 0.4, places=3)
			self.assertAlmostEqual(slope * hi + b0, 2.0, places=3)
		self.assertEqual(set(p.fits()), {1, 2})

	def test_uncalibrated_and_stale_head(self):
		bs, p = pool(rigs=("2ch",), air=(), statedir=self.d)
		self._calibrate(bs[0], 1, 10.0, 0.0, head="old-head")
		got = p.bands()
		self.assertFalse(got[1]["calibrated"])
		self.assertEqual(got[1]["band"], (0.03, 0.20))
		self.assertIsNone(got["flow"])


class FakePico:
	"""Evaluates the probe's expressions in a dict standing in for the board's
	globals -- which is what globals() means inside them."""

	def __init__(self, **g):
		self.g = g

	def __call__(self, expr, timeout=10):
		return eval(expr, self.g)

	def emit_proxy(self, obj):
		pico = self

		class P:
			def __getattr__(self, verb):
				return lambda *a: getattr(eval(obj, pico.g), verb)(*a)
		return P()


def kitronik(circuit="2ch_peristat_kitroniks_vx_shield", running=True, api=True, rig="2ch"):
	board_ = type("board", (), {"circuit_id": circuit, "name": "pico_pumps_2ch"})
	g = {"board": board_}
	if running:
		ps = sim_board(rig)
		ps.info_["circuit"] = circuit
		if not api:
			ps = type("OldPumpSet", (), {"state": lambda self: {}})()
		g.update(pumpset=ps)
	return FakePico(**g)


class Probe(unittest.TestCase):
	def test_listed_circuit(self):
		b = PumpBoard.probe("pico_pumps_2ch", kitronik())
		self.assertEqual((b.rig, b.numbers, b.air), ("2ch", [1, 2], 3))
		self.assertEqual(b.pumpset.numbers(), [1, 2, 3])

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


class DeepClean(unittest.TestCase):
	def test_sequence_and_stop(self):
		from actuators.pumps.cleaning import deep_clean
		bs, p = pool(rigs=("2ch",), air=())
		done = deep_clean(p, [1], base=0.5, cycles=2, fwd_s=0, rev_s=0, gap_s=0)
		self.assertEqual(done, 2)
		calls = [c for c in bs[0].pumpset.calls if c[0] in ("run_test", "stop_test")]
		self.assertEqual(calls[0], ("run_test", 1, 0.5, 1))
		self.assertEqual(calls[2], ("run_test", 1, 1.0, -1))     ## 0.5 x 3, clamped
		self.assertEqual(bs[0].pumpset.inner[1].mode(), "idle")
		stop = threading.Event()
		stop.set()
		self.assertEqual(deep_clean(p, [1], cycles=5, stop=stop), 0)


class Screen(unittest.TestCase):
	def test_thirteen_columns_fit_80x24(self):
		import io
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.data_structures import Size
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output.vt100 import Vt100_Output
		from actuators.pumps.pumpdeck import PumpDeck, make_view
		bs, p = pool(rigs=("8ch", "4ch"))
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
		self.assertIn("P12", text)

	def test_selector_start(self):
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output import DummyOutput
		from actuators.pumps.pumpdeck import select_pumps
		bs, p = pool(rigs=("8ch", "4ch"))
		with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
			inp.send_text(" ")                 ## use line, first pad: 8ch 1 -> out
			inp.send_text("\x1b[B")              ## bottom line: START DECK
			inp.send_text(" ")
			got = select_pumps(selection_rows(bs), air=["8ch"])
		self.assertEqual(got, {"skip": {"8ch": [1]}, "air": ["8ch"]})

	def test_selector_direction_row(self):
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output import DummyOutput
		from actuators.pumps.pumpdeck import select_pumps
		bs, p = pool(rigs=("8ch", "4ch"))
		start = reverse_sets(bs, {"8ch": [1, 2, 3, 5, 6, 7, 8, "air"]})
		self.assertEqual(start, {"8ch": [1, 2, 3, 5, 6, 7, 8, 9], "4ch": []})
		with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
			inp.send_text("\x1b[B")              ## dir line
			for _ in range(3):
				inp.send_text("\x1b[C")          ## 8ch 4
			inp.send_text(" ")                   ## 4 -> REV
			inp.send_text("\x1b[D")
			inp.send_text(" ")                   ## 3 -> fwd
			inp.send_text("\x1b[B")              ## bottom line: START DECK
			inp.send_text(" ")
			got = select_pumps(selection_rows(bs), air=["8ch"], reverse=start)
		self.assertEqual(got["reverse"], {"8ch": [1, 2, 4, 5, 6, 7, 8, 9], "4ch": []})
		self.assertEqual(got["skip"], {})
		p.set_direction(got["reverse"])
		inner = bs[0].pumpset.inner
		self.assertEqual(sorted(n for n in inner.pumps if inner[n].direction() < 0),
						 [1, 2, 4, 5, 6, 7, 8, 9])   ## the start spec had "air": 9 too

	def test_selector_single_tests_and_exit_stops(self):
		"""2026-12-10: one test pad per pump cycles fwd -> rev -> off at the
		chosen speed; a new speed re-runs what is running; leaving stops all."""
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output import DummyOutput
		from actuators.pumps.pumpdeck import select_pumps
		bs, p = pool(rigs=("2ch",))
		ones, alls, beeps = [], [], []
		with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
			inp.send_text(" ")                   ## ♪ 2ch
			inp.send_text("\x1b[B\x1b[B")        ## use line, then test line: 2ch 1
			inp.send_text(" ")                   ## fwd at 0.2
			inp.send_text(" ")                   ## rev at 0.2
			inp.send_text("\x1b[B")              ## bottom line: speed 0.1
			inp.send_text("\x1b[C\x1b[C")        ## speed 0.5
			inp.send_text(" ")                   ## running pump follows: rev 0.5
			inp.send_text("q")
			select_pumps(selection_rows(bs), test=lambda a, s: alls.append((a, s)),
						 test_one=lambda *a: ones.append(a), beep=beeps.append)
		self.assertEqual(beeps, ["2ch"])
		self.assertEqual(ones, [("2ch", 1, "fwd", 0.2), ("2ch", 1, "rev", 0.2),
								("2ch", 1, "rev", 0.5)])
		self.assertEqual(alls, [("stop", 0.0)])


if __name__ == "__main__":
	unittest.main()
