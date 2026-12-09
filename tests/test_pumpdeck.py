"""AI Generated -- tests for actuators/pumps/pumpdeck.py (Claude, 2026-12-02).

	PYTHONPATH=. python tests/test_pumpdeck.py -v     (from the repository root)

Simulated pumps only; the screen test runs prompt_toolkit headless.
"""

import time
import unittest

from actuators.pumps.simulated import SimPump, SimPumpSet
from actuators.pumps.supervisor import LinkSupervisor
from actuators.pumps.pumpdeck import PumpDeck, columns, make_view

PERF = dict(fast_speed=0.12, slow_min=0.03, slow_max=0.20, slow_speed=0.083)


def rig(routes=None, latency_s=0.0):
	routes = {5: 6, 7: 8} if routes is None else routes
	pumps = {}
	for n in range(1, 9):
		if n not in routes:
			pumps[n] = SimPump(name="pump{}".format(n), **PERF)
	for a, b in routes.items():
		pumps[a] = pumps[b]
	pumps[9] = SimPump(name="pump9", fast_speed=1.0, slow_min=0.45, slow_max=1.0,
					   continuous=True, slow_speed=1.0)
	ps = SimPumpSet(pumps)

	class Wire:
		def command(self, line):
			time.sleep(latency_s)
			return ps.command(line)

		def state(self):
			time.sleep(latency_s)
			return ps.state()

		def stop_all(self):
			return ps.stop_all()

		def numbers(self):
			return ps.numbers()

	wire = Wire()
	link = LinkSupervisor(wire, name="test")
	ctl = PumpDeck(link, wire, range(1, 10), routes=routes, roles={9: "aeration"},
				   state_s=0.05)
	return ps, link, ctl


def settle(ctl, timeout=3.0):
	deadline = time.monotonic() + timeout
	while ctl.pending() and time.monotonic() < deadline:
		time.sleep(0.01)
	time.sleep(0.15)                 ## one more poll


class Columns(unittest.TestCase):
	def test_patched(self):
		self.assertEqual(columns(range(1, 10), {5: 6, 7: 8}),
						 [(1, [1]), (2, [2]), (3, [3]), (4, [4]), (6, [5, 6]),
						  (8, [7, 8]), (9, [9])])

	def test_repaired(self):
		self.assertEqual([t for t, _ in columns(range(1, 10), {})], list(range(1, 10)))


class Controller(unittest.TestCase):
	def setUp(self):
		self.ps, self.link, self.ctl = rig()
		self.ctl.start()

	def tearDown(self):
		self.ctl.stop()

	def test_labels(self):
		self.assertEqual([self.ctl.label(t) for t in self.ctl.targets()],
						 ["P1", "P2", "P3", "P4", "P5+6", "P7+8", "AIR"])

	def test_power_goes_to_the_bridge(self):
		self.ctl.toggle_power(6)
		settle(self.ctl)
		self.assertTrue(self.ps[6].is_fast())
		self.assertTrue(self.ps[5].is_fast())          ## same head pair
		self.assertTrue(self.ctl.is_fast(6))
		self.ctl.toggle_power(6)
		settle(self.ctl)
		self.assertFalse(self.ps[6].is_fast())

	def test_pulse_and_speed_steps(self):
		start = self.ctl.percent(1)
		self.ctl.toggle_pulse(1)
		self.ctl.speed_up(1)
		self.ctl.speed_up(1)
		self.assertEqual(self.ctl.percent(1), start + 10)   ## intent, before the board
		settle(self.ctl)
		self.assertTrue(self.ps[1].is_pulse())
		self.assertEqual(self.ps[1].percent(), start + 10)

	def test_limits(self):
		for _ in range(40):
			self.ctl.speed_down(2)
		settle(self.ctl)
		self.assertEqual(self.ps[2].percent(), 5)
		self.assertEqual(self.ctl.speed_down(2), 5)         ## nothing more to send

	def test_stop_all_wins(self):
		self.ctl.toggle_power(1)
		self.ctl.toggle_pulse(3)
		self.ctl.stop_all()
		settle(self.ctl)
		self.assertFalse(any(self.ps[n].running() for n in range(1, 10)))

	def test_marker_calls_back(self):
		seen = []
		self.ctl.on_marker = lambda name, on: seen.append((name, on)) or True
		self.ctl.toggle_marker("BLEACH")
		self.ctl.toggle_marker("BLEACH")
		settle(self.ctl)
		self.assertEqual(seen, [("BLEACH", True), ("BLEACH", False)])


class SlowLink(unittest.TestCase):
	def test_held_speed_merges(self):
		ps, link, ctl = rig(latency_s=0.05)
		sent = []
		ctl.on_command = sent.append
		ctl.start()
		try:
			start = ctl.percent(4)
			for _ in range(10):                        ## a held pad on a slow link
				ctl.speed_up(4)
			settle(ctl)
			self.assertEqual(ps[4].percent(), start + 50)
			self.assertLess(len(sent), 10)             ## merged, not replayed
		finally:
			ctl.stop()


class Screen(unittest.TestCase):
	def test_opens_taps_and_quits(self):
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output import DummyOutput
		ps, link, ctl = rig()
		ctl.start()
		try:
			with create_pipe_input() as inp, \
					create_app_session(input=inp, output=DummyOutput()):
				view = make_view(ctl, banner="TEST")
				inp.send_text(" ")                     ## focused pad: POWER P1
				inp.send_text("q")
				view.run()
			settle(ctl)
			self.assertTrue(ps[1].is_fast())
		finally:
			ctl.stop()

	def _render(self, rows, cols):
		"""Run the screen in a virtual terminal of rows x cols; return its output."""
		import io
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.data_structures import Size
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output.vt100 import Vt100_Output
		ps, link, ctl = rig()
		ctl.start()
		out = io.StringIO()
		try:
			with create_pipe_input() as inp, create_app_session(
					input=inp, output=Vt100_Output(out, lambda: Size(rows=rows, columns=cols),
												   term="xterm")):
				view = make_view(ctl, banner="TEST")
				inp.send_text("q")
				view.run()
		finally:
			ctl.stop()
		return out.getvalue()

	def test_fits_80x24(self):
		text = self._render(24, 80)
		self.assertNotIn("too small", text)
		self.assertIn("P5+6", text)
		self.assertIn("STOP ALL", text)

	def test_shrinks_to_50x10(self):
		self.assertNotIn("too small", self._render(10, 50))

	def test_prints_go_to_the_log_strip_not_the_terminal(self):
		import io, logging, sys
		from prompt_toolkit.application import create_app_session
		from prompt_toolkit.data_structures import Size
		from prompt_toolkit.input import create_pipe_input
		from prompt_toolkit.output.vt100 import Vt100_Output
		terminal = io.StringIO()                 ## what would scroll on screen
		noisy = logging.getLogger("test.noisy")
		handler = logging.StreamHandler(terminal)
		noisy.addHandler(handler)
		ps, link, ctl = rig()
		real = ctl.toggle_power

		def toggle_and_chatter(t):
			print("NOISE-PRINT")
			noisy.warning("NOISE-LOG")
			return real(t)

		ctl.toggle_power = toggle_and_chatter
		ctl.start()
		saved = sys.stdout
		sys.stdout = terminal
		try:
			with create_pipe_input() as inp, create_app_session(
					input=inp, output=Vt100_Output(io.StringIO(),
												   lambda: Size(rows=24, columns=80),
												   term="xterm")):
				view = make_view(ctl)
				inp.send_text(" ")               ## POWER P1, which chatters
				inp.send_text("q")
				view.run()
			print("after")                       ## the terminal is handed back
			noisy.warning("after-log")
		finally:
			sys.stdout = saved
			noisy.removeHandler(handler)
			ctl.stop()
		self.assertNotIn("NOISE", terminal.getvalue())
		self.assertIn("after", terminal.getvalue())
		self.assertIn("after-log", terminal.getvalue())
		shown = [e["text"] for e in view.history]
		self.assertIn("NOISE-PRINT", shown)
		self.assertIn("NOISE-LOG", shown)

	def test_nine_columns_fit_80x24(self):
		ps, link, ctl = rig(routes={})
		root, _ = make_view(ctl)._build()
		self.assertLessEqual(root.preferred_width(80).min, 80)
		self.assertLessEqual(root.preferred_height(80, 24).preferred, 24)


class PulseCount(unittest.TestCase):
	"""2026-12-09: the PULSE pad shows pulses since the last clr; clr is
	display-only and logged as "PUMP n COUNT <board cycles>"."""

	def test_clear_is_display_only_and_logged(self):
		ps, link, ctl = rig(routes={})
		sent = []
		ctl.on_command = sent.append
		ctl._states = {1: {"cycles": 7}}
		self.assertEqual(ctl.pulses(1), 7)
		ctl.clear_pulses(1)
		self.assertEqual(ctl.pulses(1), 0)
		self.assertEqual(sent, ["PUMP 1 COUNT 7"])
		ctl._states = {1: {"cycles": 10}}
		self.assertEqual(ctl.pulses(1), 3)
		self.assertEqual(ps[1].cycles_, 0)            ## nothing sent to the board
		ctl._states = {1: {"cycles": 1}}              ## board rebooted
		self.assertEqual(ctl.pulses(1), 1)
		from actuators.pumps import parse_line
		self.assertEqual(parse_line("PUMP 1 COUNT 7"), (1, "COUNT", 7))

	def test_flow_shown_when_calibrated(self):
		ps, link, ctl = rig(routes={})
		ctl.flow = lambda t, pct: 0.5 + pct / 100.0 if t == 1 else None
		ctl._states = {1: {"percent": 50}, 2: {"percent": 50}}
		self.assertAlmostEqual(ctl.ml_min(1), 1.0)
		self.assertIsNone(ctl.ml_min(2))


if __name__ == "__main__":
	unittest.main()
