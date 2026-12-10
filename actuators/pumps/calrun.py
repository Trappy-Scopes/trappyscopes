"""One free-flow calibration of up to four pumps, run step by step.

AI Generated -- written by Claude (Anthropic), 2026-12-09.

The procedure behind scripts/pumps/pump_calibration.py, without any screen,
so the touch deck (caldeck.py) and the typed calibrate() share it:

	run = CalibrationRun(POOL, make_exp=..., after_store=...)
	run.toggle_pump(3)            # pool pump 3 in (pumps stay in number order)
	run.prime()                   # all selected at prime speed ...
	run.prime()                   # ... until called again
	run.run_next()                # run 1: RUN_S at the bottom of each safe range
	run.set_ml(3, 0, 3.4)         # pump 3's cylinder reading after run 1
	...                           # runs 2 and 3: middle, top
	run.reviewing()               # True: every run done and read
	run.accept()                  # fit, store on the shelves, push the bands
	run.reject()                  # ... or store nothing

Every action returns at once: the link calls, the staggered starts and the
timed run happen on a worker thread. stop() ends whatever is going on; a run
cut short is discarded and can be run again.

Volumes are CYLINDER READINGS, cumulative: empty the cylinders once after
priming, then read them after each run without emptying. Run k moved
reading[k] - reading[k-1] (run 1: reading[0]). 9 Dec 2026, at Yatharth's
request -- that is how the volumes are read at the bench.

One experiment per calibration: made on the first prime or run, closed by
accept(), reject() or reset(); attribs["accepted"] says which.
"""

import logging as log
import threading
import time

from . import calibration as cal

PHASES = ("setup", "priming", "running", "idle", "saved")


class CalibrationRun:
	def __init__(self, pool, runs=3, run_s=120.0, prime_speed=1.0, stagger_s=0.15,
				 end_beep_ms=600, max_pumps=4, sim=False, make_exp=None,
				 after_store=None, emit=None, note=""):
		self.pool = pool
		self.runs, self.run_s = int(runs), float(run_s)
		self.prime_speed, self.stagger_s = float(prime_speed), float(stagger_s)
		self.end_beep_ms, self.max_pumps = int(end_beep_ms), int(max_pumps)
		self.sim, self.note = bool(sim), note
		self.make_exp, self.after_store = make_exp, after_store
		self.emit = emit or (lambda text, level="info": print(text))
		self.slots = [None] * self.max_pumps
		self.exp = None
		self._abort = threading.Event()
		self._thread = None
		self.reset(quiet=True)

	## -- state ------------------------------------------------------------------
	def reset(self, quiet=False):
		"""Stop, forget the readings and fits, unlock the pumps (kept chosen)."""
		self.stop()
		self.join()
		self._close_exp()
		self.phase = "setup"
		self.done = 0                     ## runs completed
		self.ml = {}                      ## n -> [cylinder reading after each run]
		self._sim0 = {}                   ## sim: pumped volume at the start of run 1
		self.fits = {}                    ## n -> calibration record (after save)
		self.dirs = {}
		self.t_end = None
		self.last_run_s = self.run_s
		if not quiet:
			self.emit("reset: pick pumps, then PRIME")

	def locked(self):
		return self.phase != "setup" or self.done > 0

	def busy(self):
		return self._thread is not None and self._thread.is_alive()

	def join(self, timeout=None):
		t = self._thread
		if t is not None and t is not threading.current_thread():
			t.join(timeout)

	def seconds_left(self):
		if self.phase != "running" or self.t_end is None:
			return None
		return max(0.0, self.t_end - time.monotonic())

	def status(self):
		if self.phase == "priming":
			return "PRIMING at {:g} -- stop when the tubes are full".format(self.prime_speed)
		if self.phase == "running":
			left = self.seconds_left()
			return "run {}/{} · {:.0f} s left".format(self.done + 1, self.runs, left or 0)
		if self.phase == "saved":
			return "accepted and stored -- NEW to calibrate again"
		if self.phase == "rejected":
			return "rejected -- nothing stored; NEW to calibrate again"
		if self.reviewing():
			return "review the fits -- ACCEPT stores them, REJECT discards"
		missing = self.missing()
		if self.done and missing:
			return "type run {} readings".format(missing[0][1] + 1)
		if self.done >= self.runs:
			return "all {} runs done -- review".format(self.runs)
		if not self.pumps():
			return "pick up to {} pumps".format(self.max_pumps)
		if self.done == 0:
			return "empty the cylinders, then run 1 ({:.0f} s)".format(self.run_s)
		return "ready for run {}/{} ({:.0f} s) -- do not empty".format(
			self.done + 1, self.runs, self.run_s)

	## -- the pumps --------------------------------------------------------------
	def choices(self):
		"""Pool numbers that can be calibrated: every perfusion pump."""
		return sorted(self.pool._map)

	def pumps(self):
		return sorted(n for n in self.slots if n is not None)

	def reviewing(self):
		"""Every run done and every reading typed: time to accept or reject."""
		return (self.done >= self.runs and not self.missing() and not self.busy()
				and self.phase not in ("saved", "rejected"))

	def set_slot(self, i, n):
		if self.locked():
			raise RuntimeError("pumps are fixed during a calibration -- RESET first")
		if n is not None and n not in self.choices():
			raise ValueError("pump {} is not a perfusion pump in the pool".format(n))
		if n is not None and n in self.slots and self.slots[i] != n:
			raise ValueError("pump {} is already in slot {}".format(n, self.slots.index(n) + 1))
		self.slots[i] = n

	def toggle_pump(self, n):
		"""Pump n in or out of the calibration; the pumps stay in number order."""
		if self.locked():
			raise RuntimeError("pumps are fixed during a calibration -- REJECT/RESET first")
		pumps = self.pumps()
		if n in pumps:
			pumps.remove(n)
		else:
			if n not in self.choices():
				raise ValueError("pump {} is not a perfusion pump in the pool".format(n))
			if len(pumps) >= self.max_pumps:
				raise ValueError("at most {} pumps at a time".format(self.max_pumps))
			pumps.append(n)
		pumps.sort()
		self.slots = pumps + [None] * (self.max_pumps - len(pumps))
		return n in self.slots

	def cycle_slot(self, i):
		"""Next free pump in slot i; after the last one the slot is emptied."""
		if self.locked():
			raise RuntimeError("pumps are fixed during a calibration -- RESET first")
		free = [n for n in self.choices() if n not in self.slots or n == self.slots[i]]
		cur = self.slots[i]
		nxt = [n for n in free if cur is None or n > cur]
		self.slots[i] = nxt[0] if nxt else None
		return self.slots[i]

	def where(self, n):
		return self.pool.locate(n)[0]

	def name(self, n):
		b, l = self.where(n)
		return b.name(l)

	def head(self, n):
		b, l = self.where(n)
		return b.head(l)

	def safe(self, n):
		b, l = self.where(n)
		return self.pool.safe(b, l)

	def speeds(self, n):
		return cal.run_speeds(self.safe(n), self.runs)

	def volume(self, n, k):
		"""The cylinder reading typed after run k (cumulative), or None."""
		return (self.ml.get(n) or [None] * self.runs)[k]

	def moved(self, n, k):
		"""mL pump n moved in run k alone: this reading minus the last one."""
		now = self.volume(n, k)
		if now is None:
			return None
		if k == 0:
			return now
		prev = self.volume(n, k - 1)
		return None if prev is None else now - prev

	def set_run_s(self, seconds):
		"""Length of each timed run; fixed once the first run is done."""
		if self.done or self.phase == "running":
			raise RuntimeError("run time is fixed once run 1 is done -- RESET first")
		self.run_s = self.last_run_s = float(seconds)
		return self.run_s

	def missing(self):
		"""[(n, k)] volumes still to type, for the runs done."""
		return [(n, k) for k in range(self.done) for n in self.pumps()
				if self.volume(n, k) is None]

	def set_ml(self, n, k, ml):
		if self.phase in ("saved", "rejected"):
			raise RuntimeError("this calibration is closed -- NEW to start another")
		if n not in self.pumps():
			raise ValueError("pump {} is not being calibrated".format(n))
		if not 0 <= k < self.done:
			raise ValueError("run {} has not been done yet".format(k + 1))
		ml = None if ml is None else float(ml)
		if ml is not None and ml < 0:
			raise ValueError("a volume cannot be negative")
		row = self.ml.setdefault(n, [None] * self.runs)
		if ml is not None:   ## cumulative: never below the reading before
			prev = [v for v in row[:k] if v is not None]
			after = [v for v in row[k + 1:self.done] if v is not None]
			if prev and ml < prev[-1]:
				raise ValueError("P{} run {}: {:g} mL is below run {}'s reading {:g} -- "
								 "readings add up, the cylinder is not emptied".format(
									 n, k + 1, ml, k, prev[-1]))
			if after and ml > after[0]:
				raise ValueError("P{} run {}: {:g} mL is above the next run's reading "
								 "{:g}".format(n, k + 1, ml, after[0]))
		row[k] = ml
		return ml

	def fit(self, n):
		"""The live fit from the volumes typed so far: record dict or None."""
		pts = cal.points([(s, self.moved(n, k)) for k, s in enumerate(self.speeds(n))
						  if k < self.done], self.last_run_s)
		if len(pts) < 2:
			return None
		return cal.record(pts, self.last_run_s, self.head(n), self.safe(n), note=self.note)

	## -- actions -----------------------------------------------------------------
	def prime(self):
		"""Toggle priming: every selected pump at prime speed until called again."""
		if self.phase == "priming":
			return self.stop()
		self._ready("prime")
		self._go("priming", self._prime_body)

	def run_next(self, run_s=None):
		"""Start the next timed run; it stops by itself and beeps."""
		self._ready("run")
		if self.done >= self.runs:
			raise RuntimeError("all {} runs are done -- ACCEPT or REJECT".format(self.runs))
		if self.missing():
			n, k = self.missing()[0]
			raise RuntimeError("type run {} volume for P{} first".format(k + 1, n))
		run_s = self.run_s if run_s is None else float(run_s)
		if self.done and run_s != self.last_run_s:
			raise RuntimeError("run time changed mid-calibration ({:.0f} s before) "
							   "-- RESET to change it".format(self.last_run_s))
		self.run_s = self.last_run_s = run_s
		self._go("running", self._run_body)

	def stop(self):
		"""End a prime or a run now. A run cut short is not counted."""
		self._abort.set()

	def save(self):
		"""Fit every pump with two or more volumes, store, push the bands."""
		if self.busy():
			raise RuntimeError("wait for the run to finish (or STOP)")
		if self.done < 2:
			raise RuntimeError("at least two runs are needed for a fit")
		out = {}
		for n in self.pumps():
			rec = self.fit(n)
			if rec is None or not rec["fit"]:
				self.emit("P{}: not enough volumes for a fit -- not stored".format(n), "error")
				continue
			b, l = self.where(n)
			shelf = self.pool.shelf(b, l)
			if shelf is None:
				self.emit("P{}: no shelf -- fit not stored".format(n), "error")
			else:
				cal.add(shelf, rec)
				try:
					shelf.sync()
				except Exception:
					pass
			out[n] = rec
			self.emit("P{} {}: {:.2f} mL/min per unit speed, r² {:.3f}".format(
				n, self.name(n), rec["fit"][0], rec["r2"] or 0))
		self.fits = out
		if self.exp is not None:
			for n in self.pumps():
				for k, s in enumerate(self.speeds(n)[:self.done]):
					ml = self.moved(n, k)
					self.exp.mstreams["runs"](
						pump=n, name=self.name(n), head=self.head(n), run=k + 1, speed=s,
						duration_s=self.last_run_s, reading_ml=self.volume(n, k), ml=ml,
						ml_per_min=None if ml is None else ml / self.last_run_s * 60.0)
			self.exp.attribs["fits"] = dict((str(n), {"name": self.name(n),
				"fit": list(r["fit"]), "r2": r["r2"], "points": [list(p) for p in r["points"]]})
				for n, r in out.items())
		if out and self.after_store is not None:
			try:
				bands = self.after_store()
				if self.exp is not None and bands is not None:
					self.exp.attribs["bands"] = bands
			except Exception as err:
				self.emit("bands not pushed: {}".format(err), "error")
		if self.exp is not None:
			self.exp.attribs["accepted"] = True
		self._close_exp()
		self.phase = "saved"
		return out

	accept = save

	def reject(self, why=""):
		"""Discard this calibration: nothing stored, the record says rejected."""
		if self.busy():
			raise RuntimeError("wait for the run to finish (or STOP)")
		self._log("rejected", {"why": why, "readings": dict(
			(str(n), self.ml.get(n)) for n in self.pumps())})
		if self.exp is not None:
			self.exp.attribs["accepted"] = False
			self.exp.attribs["readings"] = dict((str(n), self.ml.get(n)) for n in self.pumps())
		self._close_exp()
		self.phase = "rejected"
		self.emit("calibration rejected -- nothing stored")

	def close(self):
		"""Stop the pumps and wait for the worker; volumes are kept."""
		self.stop()
		self.join(5.0)

	## -- the worker ----------------------------------------------------------------
	def _ready(self, what):
		if self.busy():
			raise RuntimeError("busy -- STOP first")
		if not self.pumps():
			raise RuntimeError("pick at least one pump before {}".format(what))
		if self.phase in ("saved", "rejected"):
			raise RuntimeError("this calibration is closed -- NEW to start another")

	def _go(self, phase, body):
		if not self.locked():
			self.dirs = dict((n, self._dir(n)) for n in self.pumps())
		self._ensure_exp()
		self._abort.clear()
		self.phase = phase
		self._thread = threading.Thread(target=self._guard, args=(body,), daemon=True,
										name="pump-calibration")
		self._thread.start()

	def _guard(self, body):
		try:
			body()
		except Exception as err:
			log.exception("calibration worker")
			self.emit("calibration: {}".format(err), "error")
			self._stop_pumps()
			self.phase = "idle" if self.done else "setup"

	def _dir(self, n):
		b, l = self.where(n)
		ok, st = b.link.call("state", b.pumpset.state)
		st = dict((int(k), v) for k, v in (st or {}).items()) if ok else {}
		return int((st.get(l) or {}).get("dir", 1) or 1)

	def _start_pumps(self, speeds):
		for i, n in enumerate(self.pumps()):
			if i and self._abort.wait(self.stagger_s):
				return False
			b, l = self.where(n)
			ok, _ = b.link.call("run_test", b.pumpset.run_test, l, speeds[n],
								self.dirs.get(n, 1))
			if not ok:
				self.emit("P{} did not start".format(n), "error")
		return not self._abort.is_set()

	def _stop_pumps(self):
		for i, n in enumerate(self.pumps()):
			if i:
				time.sleep(self.stagger_s)
			b, l = self.where(n)
			b.link.call("stop_test", b.pumpset.stop_test, l)

	def _beep(self, ms):
		seen = {}
		for n in self.pumps():
			b, _ = self.where(n)
			seen[id(b)] = b
		for b in seen.values():
			b.link.call("beep", b.pumpset.beep, ms)

	def _sim_volume(self, n):
		b, l = self.where(n)
		try:
			return float(b.pumpset.inner[l].volume_ml())
		except Exception:
			return None

	def _prime_body(self):
		self.emit("priming at {:g}".format(self.prime_speed))
		self._start_pumps(dict((n, self.prime_speed) for n in self.pumps()))
		self._abort.wait()
		self._stop_pumps()
		self._log("prime", {"pumps": self.pumps(), "speed": self.prime_speed})
		self.phase = "idle" if self.done else "setup"
		self.emit("prime stopped")

	def _run_body(self):
		k = self.done
		step = dict((n, self.speeds(n)[k]) for n in self.pumps())
		if self.sim and k == 0:
			self._sim0 = dict((n, self._sim_volume(n)) for n in self.pumps())
		self.emit("run {}/{} started ({:.0f} s)".format(k + 1, self.runs, self.run_s))
		self.t_end = time.monotonic() + self.run_s
		started = self._start_pumps(step)
		self.t_end = time.monotonic() + self.run_s   ## from the last start
		aborted = (not started) or self._abort.wait(self.run_s)
		self._stop_pumps()
		self._beep(self.end_beep_ms)
		self.t_end = None
		if aborted:
			self._log("run_aborted", {"run": k + 1})
			self.emit("run {} stopped early -- not counted; run it again".format(k + 1), "error")
			self.phase = "idle" if self.done else "setup"
			return
		for n in self.pumps():
			self.ml.setdefault(n, [None] * self.runs)
			if self.sim and self._sim0.get(n) is not None:   ## the reading, cumulative
				self.ml[n][k] = round(self._sim_volume(n) - self._sim0[n], 3)
		self.done = k + 1
		self._log("run", {"run": k + 1, "speeds": dict((str(n), s) for n, s in step.items()),
						  "duration_s": self.run_s})
		self.phase = "idle"
		self.emit("run {} done -- type each cylinder's reading (do not empty)".format(k + 1))

	## -- the record -----------------------------------------------------------------
	def _ensure_exp(self):
		if self.exp is not None or self.make_exp is None:
			return
		try:
			self.exp = self.make_exp()
		except Exception as err:
			self.emit("no experiment record: {}".format(err), "error")
			return
		self.exp.new_measurementstream("runs", measurements=[
			"pump", "name", "head", "run", "speed", "duration_s", "reading_ml", "ml",
			"ml_per_min"])
		self.exp.attribs.update({
			"simulated": self.sim, "run_s": self.run_s, "runs": self.runs, "note": self.note,
			"pumps": [{"pump": n, "name": self.name(n), "head": self.head(n),
					   "safe": list(self.safe(n)), "dir": self.dirs.get(n, 1),
					   "speeds": self.speeds(n)} for n in self.pumps()]})

	def _log(self, event, attribs):
		if self.exp is not None:
			try:
				self.exp.log(event, attribs=attribs)
			except Exception:
				pass

	def _close_exp(self):
		if self.exp is None:
			return
		try:
			self.exp.attribs["completed_runs"] = self.done
			self.exp.close()
		except Exception as err:
			self.emit("closing the calibration record: {}".format(err), "error")
		self.exp = None
