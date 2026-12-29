"""AI Generated -- tests for actuators/pumps/cleandeck.py (Claude, 2026-12-29).

	PYTHONPATH=. python tests/test_cleandeck.py -v     (from the repository root)
"""

import io
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_pumppool import pool

from actuators.pumps import cleandeck as cd
from actuators.pumps.pool import BuzzerBlink, save_selection, load_selection, selection_rows

cd.STAGGER_S = cd.TICK_GAP_S = 0.0


class Clock:
	t = 100.0

	def __call__(self):
		return self.t


def make(rigs=("4ch",), air=("4ch",), **kw):
	bs, p = pool(rigs=rigs, air=air)
	clock = Clock()
	events = []
	run = cd.CleanRun(p, clock=clock, on_event=lambda w, a: events.append((w, a)), **kw)
	return bs, run, clock, events


def settle(run):
	while run.step_once():
		pass


def tests_on(b):
	return dict((n, p.test_) for n, p in b.pumpset.inner.pumps.items() if p.test_)


class Run(unittest.TestCase):
	def test_start_all_uses_direction_speed_and_air(self):
		bs, run, _, _ = make(reverse={"4ch": [3]})
		run.start_all()
		settle(run)
		self.assertEqual(tests_on(bs[0]), {1: (0.5, 1), 2: (0.5, 1), 3: (0.5, -1),
										   4: (0.5, 1), 5: (1.0, 1)})

	def test_one_pump_off_leaves_timer(self):
		bs, run, clock, _ = make()
		run.start_all()
		settle(run)
		run.toggle(2)
		settle(run)
		self.assertNotIn(2, tests_on(bs[0]))
		self.assertIn(1, tests_on(bs[0]))
		self.assertTrue(run.timing())

	def test_expiry_stops_ticks_and_waits(self):
		bs, run, clock, events = make()
		run.nudge(1, -0.1)
		run.start_all()
		settle(run)
		clock.t += 299
		settle(run)
		self.assertEqual(len(tests_on(bs[0])), 5)
		self.assertEqual(bs[0].pumpset.inner.beeps, 0)
		clock.t += 2
		settle(run)
		self.assertEqual(tests_on(bs[0]), {})
		self.assertEqual(bs[0].pumpset.inner.beeps, cd.TICKS)
		self.assertEqual((run.step(), run.timing(), run.left_s()), (1, False, 300))
		self.assertEqual(run.speed(1), 0.4)                  ## speeds are kept
		clock.t += 1000
		settle(run)
		self.assertEqual(run.step(), 1)                      ## nothing starts by itself
		self.assertEqual(events[-1][0], "step_done")

	def test_pause_resume_and_timer_nudge(self):
		bs, run, clock, _ = make()
		run.start_all()
		clock.t += 100
		run.stop_all()
		settle(run)
		self.assertEqual(tests_on(bs[0]), {})
		clock.t += 500
		self.assertEqual(run.left_s(), 200)
		run.start_all()
		run.nudge_timer(60)
		self.assertEqual((run.left_s(), run.total_s), (260, 360))
		clock.t += 250
		with self.assertRaises(RuntimeError):
			run.nudge_timer(-60)

	def test_steps_go_back_and_forth(self):
		bs, run, clock, _ = make()
		run.start_all()
		settle(run)
		run.tap_step(3)                      ## a later one: the current step is the same
		self.assertTrue(run.timing())
		run.tap_step(0)                      ## finished early
		settle(run)
		self.assertEqual((run.step(), run.timing(), tests_on(bs[0])), (1, False, {}))
		run.tap_step(0)                      ## back again
		self.assertEqual(run.step(), 0)
		for i in (0, 1, 2, 4, 5):
			run.tap_step(i)
		self.assertIsNone(run.step())
		with self.assertRaises(RuntimeError):
			run.start_all()

	def test_failed_stop_is_retried(self):
		bs, run, clock, _ = make()
		run.start_all()
		settle(run)
		bs[0].pumpset.down = True
		run.toggle(1)
		settle(run)
		self.assertTrue(run.failing(1))
		bs[0].pumpset.down = False
		clock.t += 2
		settle(run)
		self.assertFalse(run.failing(1))
		self.assertNotIn(1, tests_on(bs[0]))

	def test_speed_limits(self):
		_, run, _, _ = make()
		self.assertEqual(run.nudge(1, -5), 0.05)
		self.assertEqual(run.nudge(1, 5), 1.0)
		self.assertEqual(run.nudge(run.pool.AIR, -5), 0.5)

	def test_close_stops_everything_or_says_so(self):
		bs, run, _, _ = make()
		run.clock = time.monotonic
		run.start()
		run.start_all()
		time.sleep(0.3)
		self.assertEqual(len(tests_on(bs[0])), 5)
		self.assertEqual(run.close(), [])
		self.assertEqual(tests_on(bs[0]), {})
		bs[0].pumpset.down = True
		self.assertEqual(run.close(), ["P1", "P2", "P3", "P4", "AIR"])


class Selection(unittest.TestCase):
	def test_clean_choice_is_apart(self):
		bs, _ = pool(rigs=("8ch",))
		d = tempfile.mkdtemp()
		save_selection(bs, {}, ["8ch"], d)
		save_selection(bs, {"8ch": [6]}, [], d, prefix="clean_")
		self.assertEqual(load_selection(bs, d), ({}, ["8ch"]))
		self.assertEqual(load_selection(bs, d, prefix="clean_"), ({"8ch": [6]}, []))

	def test_buzzer_blinks_until_stopped(self):
		bs, _ = pool(rigs=("8ch", "2ch"))
		bs[1].pumpset.inner.buzzer = False
		buzz = BuzzerBlink(bs, off_s=0.02)
		buzz.toggle("8ch")
		buzz.toggle("2ch")
		time.sleep(0.2)
		self.assertEqual((buzz.status("8ch"), buzz.status("2ch")), ("on", "no buzzer"))
		self.assertGreater(bs[0].pumpset.inner.beeps, 2)
		buzz.toggle("8ch")
		time.sleep(0.05)
		n = bs[0].pumpset.inner.beeps
		time.sleep(0.1)
		self.assertEqual(bs[0].pumpset.inner.beeps, n)
		buzz.stop()
		self.assertEqual(buzz.status("2ch"), "off")


def screen(fn, keys, rows=24, cols=80):
	from prompt_toolkit.application import create_app_session
	from prompt_toolkit.data_structures import Size
	from prompt_toolkit.input import create_pipe_input
	from prompt_toolkit.output.vt100 import Vt100_Output
	out = io.StringIO()
	with create_pipe_input() as inp, create_app_session(
			input=inp, output=Vt100_Output(out, lambda: Size(rows=rows, columns=cols),
										   term="xterm")):
		inp.send_text(keys)
		got = fn()
	return out.getvalue(), got


class Screen(unittest.TestCase):
	def test_draws_and_taps(self):
		bs, run, _, events = make()
		text, stuck = screen(lambda: cd.open_clean_deck(run), " q")   ## first pad: P1 on
		self.assertNotIn("too small", text)
		for word in ("START", "STOP", "tween", "water", "IPA", "NEXT", "AIR"):
			self.assertIn(word, text)
		self.assertEqual(events[0], ("pump", {"pump": "P1", "on": True, "speed": 0.5}))
		self.assertEqual((stuck, tests_on(bs[0])), ([], {}))

	def test_thirteen_pumps_fit(self):
		_, run, _, _ = make(rigs=("8ch", "4ch"), air=("8ch",))
		text, _ = screen(lambda: cd.open_clean_deck(run), "q")
		self.assertNotIn("too small", text)
		self.assertIn("P12", text)

	def test_selector_buzzer_stops_on_leaving(self):
		from actuators.pumps.pumpdeck import select_pumps
		bs, _ = pool(rigs=("2ch",))
		buzz = BuzzerBlink(bs)
		text, got = screen(lambda: select_pumps(selection_rows(bs), buzz=buzz,
												go_text="CLEAN ▶"), " q")
		self.assertIn("CLEAN", text)
		self.assertIsNone(got)
		self.assertFalse(buzz.is_on("2ch"))


if __name__ == "__main__":
	unittest.main()
