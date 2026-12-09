"""AI Generated -- tests for actuators/pumps/calibration.py (Claude, 2026-12-09).

	PYTHONPATH=. python tests/test_pumpcal.py -v
"""

import unittest

from actuators.pumps import calibration as cal


class Fit(unittest.TestCase):
	def test_line(self):
		line = cal.fit([(0.05, 1.0), (0.125, 2.5), (0.2, 4.0)])
		self.assertAlmostEqual(line[0], 20.0)
		self.assertAlmostEqual(line[1], 0.0)
		self.assertAlmostEqual(cal.r_squared([(0.05, 1.0), (0.2, 4.0)], line), 1.0)
		self.assertAlmostEqual(cal.speed_for(line, 3.0), 0.15)

	def test_unfittable(self):
		self.assertIsNone(cal.fit([(0.1, 1.0)]))
		self.assertIsNone(cal.fit([(0.1, 1.0), (0.1, 2.0)]))
		self.assertIsNone(cal.fit([(0.1, 2.0), (0.2, 1.0)]))     ## slower at speed

	def test_points_and_speeds(self):
		self.assertEqual(cal.run_speeds((0.05, 0.2)), [0.05, 0.125, 0.2])
		self.assertEqual(cal.points([(0.1, 4.0), (0.2, None)], 120), [(0.1, 2.0)])


class Common(unittest.TestCase):
	def test_common_range_and_bands(self):
		pumps = {1: ((10.0, 0.0), (0.03, 0.20)),       ## 0.3 .. 2.0
				 2: ((20.0, -0.2), (0.03, 0.20))}      ## 0.4 .. 3.8
		lo, hi = cal.common_range(pumps)
		self.assertAlmostEqual(lo, 0.4)
		self.assertAlmostEqual(hi, 2.0)
		b = cal.bands(pumps)
		self.assertAlmostEqual(b[1][0], 0.04)
		self.assertAlmostEqual(b[2][1], 0.11)
		self.assertAlmostEqual(cal.flow_at_percent((lo, hi), 50), 1.2)

	def test_no_overlap(self):
		pumps = {1: ((1.0, 0.0), (0.03, 0.20)), 2: ((100.0, 0.0), (0.03, 0.20))}
		self.assertIsNone(cal.common_range(pumps))
		self.assertEqual(cal.bands(pumps), {})


class Records(unittest.TestCase):
	def test_latest_and_stale_head(self):
		shelf = {}
		cal.add(shelf, cal.record([(0.05, 1.0), (0.2, 4.0)], 120, "a", (0.05, 0.2)))
		self.assertEqual(cal.latest(shelf, "a")["head"], "a")
		self.assertIsNone(cal.latest(shelf, "b"))
		cal.add(shelf, cal.record([(0.05, 1.0)], 120, "a", (0.05, 0.2)))  ## unfittable
		self.assertIsNotNone(cal.latest(shelf, "a"))
		self.assertEqual(len(shelf["calibration"]), 2)


if __name__ == "__main__":
	unittest.main()
