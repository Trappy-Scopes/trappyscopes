"""AI Generated -- tests for the calibration engine and its touch deck
(actuators/pumps/calrun.py, caldeck.py). Claude, 2026-12-09.

	PYTHONPATH=. python tests/test_calrun.py -v     (from the repository root)
"""

import io
import tempfile
import time
import unittest

from actuators.pumps.simulated import sim_board
from actuators.pumps.supervisor import LinkSupervisor
from actuators.pumps.pool import PumpBoard, PumpPool, close_shelves
from actuators.pumps.calrun import CalibrationRun
from actuators.pumps import calibration as cal


class Wire:
	def __init__(self, ps):
		self.inner = ps

	def __getitem__(self, n):
		return self.inner[n]

	def __getattr__(self, verb):
		return getattr(self.inner, verb)


def make_pool(statedir, rigs=("8ch", "2ch")):
	bs = []
	for r in rigs:
		sim = sim_board(r, uid="u" + r)
		w = Wire(sim)
		b = PumpBoard.from_info("pumps" + r, sim.info(), w)
		b.link = LinkSupervisor(w, name="t")
		bs.append(b)
	return bs, PumpPool(bs, air=(), statedir=statedir)


class FakeExp:
	def __init__(self):
		self.attribs, self.mstreams, self.events, self.closed = {}, {}, [], False

	def new_measurementstream(self, name, measurements=()):
		rows = []
		self.mstreams[name] = lambda **kw: rows.append(kw)
		self.mstreams[name].rows = rows

	def log(self, ev, attribs=None):
		self.events.append(ev)

	def close(self):
		self.closed = True


def wait(run, timeout=10):
	end = time.time() + timeout
	while run.busy() and time.time() < end:
		time.sleep(0.02)


class Engine(unittest.TestCase):
	def setUp(self):
		self.d = tempfile.mkdtemp()
		self.bs, self.pool = make_pool(self.d)
		self.exps, self.stored = [], []
		self.run = CalibrationRun(self.pool, run_s=0.3, stagger_s=0.0, sim=True,
								  make_exp=lambda: self.exps.append(FakeExp()) or self.exps[-1],
								  after_store=lambda: self.stored.append(1) or {"ok": 1},
								  emit=lambda *a, **k: None)

	def tearDown(self):
		self.run.close()
		close_shelves()

	def pump(self, n):
		b, l = self.pool.locate(n)[0]
		return b.pumpset.inner[l]

	def test_slots(self):
		r = self.run
		self.assertEqual(r.cycle_slot(0), 1)
		self.assertEqual(r.cycle_slot(1), 2)
		self.assertEqual(r.cycle_slot(0), 3)          ## 2 is taken by slot 2
		with self.assertRaises(ValueError):
			r.set_slot(2, 2)
		r.set_slot(0, None)
		self.assertEqual(r.pumps(), [2])

	def test_full_calibration(self):
		r = self.run
		r.toggle_pump(9); r.toggle_pump(1)           ## 2ch pump 1 and 8ch pump 1
		self.assertEqual(r.pumps(), [1, 9])          ## number order, not tap order
		r.prime()
		time.sleep(0.1)
		self.assertEqual(self.pump(1).mode(), "test")
		with self.assertRaises(RuntimeError):
			r.toggle_pump(3)                          ## locked once primed
		r.prime()                                     ## toggles off
		wait(r)
		self.assertEqual(self.pump(1).mode(), "idle")
		for k in range(3):
			r.run_next()
			self.assertEqual(r.phase, "running")
			wait(r)
			self.assertEqual(r.done, k + 1)
			self.assertEqual(r.missing(), [])        ## sim fills the volumes
		self.assertEqual(self.pump(9).mode(), "idle")
		self.assertTrue(r.reviewing())
		fits = r.accept()
		self.assertEqual(sorted(fits), [1, 9])
		self.assertEqual(r.phase, "saved")
		self.assertEqual(self.stored, [1])
		exp = self.exps[0]
		self.assertTrue(exp.closed)
		rows = exp.mstreams["runs"].rows
		self.assertEqual(len(rows), 6)
		p1 = [row for row in rows if row["pump"] == 1]
		self.assertAlmostEqual(p1[1]["ml"], p1[1]["reading_ml"] - p1[0]["reading_ml"])
		self.assertTrue(p1[0]["reading_ml"] < p1[1]["reading_ml"] < p1[2]["reading_ml"])
		self.assertEqual(exp.attribs["bands"], {"ok": 1})
		self.assertTrue(exp.attribs["accepted"])
		with self.assertRaises(RuntimeError):
			r.set_ml(1, 0, 9.0)                      ## closed after accepting
		b, l = self.pool.locate(1)[0]
		self.assertIsNotNone(cal.latest(self.pool.shelf(b, l), b.head(l)))

	def test_reject_stores_nothing(self):
		r = self.run
		r.toggle_pump(2)
		for _ in range(3):
			r.run_next(); wait(r)
		self.assertTrue(r.reviewing())
		r.reject("bad tubing")
		self.assertEqual(r.phase, "rejected")
		self.assertFalse(self.exps[0].attribs["accepted"])
		self.assertTrue(self.exps[0].closed)
		self.assertEqual(self.stored, [])
		b, l = self.pool.locate(2)[0]
		self.assertIsNone(cal.latest(self.pool.shelf(b, l), b.head(l)))
		r.reset()
		self.assertEqual((r.phase, r.pumps()), ("setup", [2]))   ## pumps kept for a retry

	def test_max_pumps(self):
		r = self.run
		for n in (1, 2, 3, 4):
			r.toggle_pump(n)
		with self.assertRaises(ValueError):
			r.toggle_pump(5)
		r.toggle_pump(2)
		self.assertEqual(r.pumps(), [1, 3, 4])

	def test_stop_discards_run(self):
		r = self.run
		r.set_slot(0, 2)
		r.set_run_s(5)
		r.run_next()
		time.sleep(0.1)
		r.stop()
		wait(r)
		self.assertEqual(r.done, 0)
		self.assertEqual(self.pump(2).mode(), "idle")
		self.assertIn("run_aborted", self.exps[0].events)

	def test_volumes_gate_next_run(self):
		r = self.run
		r.sim = False
		r.set_slot(0, 2)
		r.run_next(); wait(r)
		with self.assertRaises(RuntimeError):
			r.run_next()                             ## run 1 volume not typed
		with self.assertRaises(ValueError):
			r.set_ml(2, 1, 3.0)                      ## run 2 not done
		r.set_ml(2, 0, 1.0)
		with self.assertRaises(RuntimeError):
			r.set_run_s(60)                          ## fixed after run 1
		with self.assertRaises(RuntimeError):
			r.accept()                               ## one run is no fit
		r.run_next(); wait(r)
		with self.assertRaises(ValueError):
			r.set_ml(2, 1, 0.5)                      ## readings add up: not below run 1
		r.set_ml(2, 1, 4.0)
		self.assertEqual(r.moved(2, 1), 3.0)         ## run 2 alone moved 4.0 - 1.0
		with self.assertRaises(ValueError):
			r.set_ml(2, 0, 4.5)                      ## nor above the next reading
		rec = r.fit(2)
		ml_min = [f for _, f in rec["points"]]
		self.assertAlmostEqual(ml_min[0], 1.0 / r.last_run_s * 60)
		self.assertAlmostEqual(ml_min[1], 3.0 / r.last_run_s * 60)
		r.reset()
		self.assertTrue(self.exps[0].closed)
		self.assertEqual((r.done, r.phase, r.locked()), (0, "setup", False))


class Screen(unittest.TestCase):
	"""The deck draws at 80x24 and drives the engine from pads and keys."""

	def _screen(self, run, keys, snap_at=None):
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output.vt100 import Vt100_Output
		from prompt_toolkit.data_structures import Size
		from actuators.pumps.caldeck import make_cal_view
		out = io.StringIO()
		with create_pipe_input() as inp, create_app_session(
				input=inp, output=Vt100_Output(out, lambda: Size(rows=24, columns=80),
											   term="xterm")):
			view = make_cal_view(run)
			inp.send_text(keys + "q")
			view.run()
		return view, out.getvalue()

	def test_sequential_readings_then_review(self):
		d = tempfile.mkdtemp()
		bs, pool = make_pool(d)
		run = CalibrationRun(pool, run_s=0.2, stagger_s=0.0, sim=False,
							 emit=lambda *a, **k: None)
		try:
			run.toggle_pump(2); run.toggle_pump(1)
			run.run_next(); wait(run)
			## no tapping: the readings are asked for in turn, P1 then P2
			view, txt = self._screen(run, "0.5\r0.4\r")
			self.assertEqual((run.volume(1, 0), run.volume(2, 0)), (0.5, 0.4))
			for word in ("Collected volume (mL)", "PRIME", "RUN 2/3", "pump1_8ch"):
				self.assertIn(word, txt)
			self.assertNotIn("fit", txt.lower().replace("fitted", ""))
			for k, (a, b) in ((1, (1.5, 1.4)), (2, (3.0, 2.9))):
				run.run_next(); wait(run)
				run.set_ml(1, k, a); run.set_ml(2, k, b)
			self.assertTrue(run.reviewing())
			view, txt = self._screen(run, "")
			for word in ("Review", "ACCEPT", "REJECT", "slope"):
				self.assertIn(word, txt)
		finally:
			run.close()
			close_shelves()


if __name__ == "__main__":
	unittest.main()
