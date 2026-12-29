"""Touch deck for cleaning the pump tubing, one liquid at a time.

AI Generated -- written by Claude (Anthropic), 2026-12-29. Fits 80x24.

	 mode  [NORMAL] [CYCLE]
	           P1      P2      P3      P4      AIR
	 run /   [ ON  ] [ ON  ] [ OFF ] [ ON  ] [ ON  ]     tap: on / off
	 stop    [0.50 ] [0.50 ] [0.50 ] [0.50 ] [1.00 ]
	 speed   [-][+]  [-][+]  [-][+]  [-][+]  [-][+]
	 [START ALL] [STOP ALL]        [-]  3:42 of 5:00  [+]
	 [1 water] [2 tween 20] [3 water] [4 20% IPA] [5 water] [6 air]   [Exit]

START ALL runs every pump and the timer; STOP ALL stops the pumps and pauses
the timer. At 0:00 the pumps stop, the buzzers tick, the step goes solid and
the next one blinks -- it waits for START ALL, so the liquid can be changed.
Tapping a step marks it done, or not done again; the current step is the first
one not done. If that changes the current step, the pumps stop and the timer
starts over: the wrong liquid is never timed.

Two parts, as the other decks: CleanRun (no screen, testable) and the view.

Pumps are driven by the boards' test runs (run_test / stop_test): the speed is
the unit speed itself, not clamped to the perfusion limits, and nothing is
saved on the board -- a Pico that restarts comes back with the pump off.

THREADS: a tap only changes what is wanted. One worker compares that with what
the boards last accepted and sends the difference, stops before starts, one
pump at a time; a call that fails is tried again until it is taken.
"""

import logging as log
import threading
import time

from .pumpdeck import (_deck_classes, _centred, _paint, _blink_on, QuietTerminal,
					   _quiet, DARK, FLASH, GREEN, RED_DIM)

## No bleach next to the IPA: the two react (chloroform). If bleach comes back,
## keep a water step on both sides of it.
STEPS = ("water", "tween 20", "water", "20% IPA", "water", "air")
TIMER_S = 300
TIMER_STEP_S = 60
SPEED = 0.5
SPEED_STEP = 0.05
AIR_SPEED = 1.0
AIR_MIN = 0.5               ## the DFR0523 barely turns below this
STAGGER_S = 0.15            ## between starts: the supply never sees them all at once
RETRY_S = 1.0
TICKS, TICK_MS, TICK_GAP_S = 6, 120, 0.25


class CleanRun:
	"""What is wanted of each pump, the timer and the steps.

		run = CleanRun(pool, reverse={"8ch": [3]})
		run.start(); run.start_all(); run.toggle(1); run.close()
	"""

	def __init__(self, pool, reverse=None, speeds=None, steps=STEPS, timer_s=TIMER_S,
				 on_event=None, clock=time.monotonic):
		self.pool = pool
		self.reverse = dict((k, set(v)) for k, v in (reverse or {}).items())
		self.steps = list(steps)
		self.done = [False] * len(self.steps)
		self.total_s = float(timer_s)
		self.on_event = on_event            ## fn(what, attribs): the experiment record
		self.emit = lambda text, level="info": None      ## the view sets this
		self.clock = clock
		self._lock = threading.RLock()
		self._speed = dict((n, self._clamp(n, (speeds or {}).get(
			n, AIR_SPEED if self.is_air(n) else SPEED))) for n in pool.numbers())
		self._on = set()
		self._sent = dict((n, 0.0) for n in self.pumps())   ## last speed the board took
		self._bad = {}                      ## n -> when to try again
		self._left = self.total_s           ## while the timer is not running
		self._deadline = None               ## while it is
		self._tick_due = False
		self._halt = threading.Event()
		self._wake = threading.Event()
		self._thread = None

	## ------------------------------------------------------------- reading
	def is_air(self, n):
		return n == self.pool.AIR

	def pumps(self):
		return list(self._speed)

	def label(self, n):
		return "AIR" if self.is_air(n) else "P{}".format(n)

	def is_on(self, n):
		return n in self._on

	def speed(self, n):
		return self._speed[n]

	def failing(self, n):
		return n in self._bad

	def timing(self):
		return self._deadline is not None

	def left_s(self):
		with self._lock:
			if self._deadline is None:
				return self._left
			return max(0.0, self._deadline - self.clock())

	def step(self):
		"""Index of the current step: the first one not done. None when all are."""
		return self.done.index(False) if False in self.done else None

	def _clamp(self, n, speed):
		low = AIR_MIN if self.is_air(n) else SPEED_STEP
		return round(min(1.0, max(low, float(speed))), 3)

	def _event(self, what, **attribs):
		if self.on_event is not None:
			try:
				self.on_event(what, attribs)
			except Exception as err:
				log.warning("clean deck: %s not logged: %s", what, err)

	def _step_info(self, i):
		return {} if i is None else {"step": i + 1, "liquid": self.steps[i]}

	## ------------------------------------------------------------- pumps
	def toggle(self, n):
		"""One pump on or off. The timer is not touched."""
		with self._lock:
			self._on.symmetric_difference_update({n})
			on = n in self._on
		self._wake.set()
		self._event("pump", pump=self.label(n), on=on, speed=self._speed[n])
		return on

	def nudge(self, n, step):
		with self._lock:
			self._speed[n] = self._clamp(n, self._speed[n] + step)
		self._wake.set()
		return self._speed[n]

	def start_all(self):
		"""Every pump, and the timer: from the start, or from where it paused."""
		with self._lock:
			i = self.step()
			if i is None:
				raise RuntimeError("all steps are done -- tap one to do it again")
			self._on = set(self.pumps())
			self._tick_due = False
			if self._deadline is None:
				self._deadline = self.clock() + self._left
		self._wake.set()
		self._event("start", left_s=round(self.left_s()), speeds=dict(
			(self.label(n), s) for n, s in self._speed.items()), **self._step_info(i))

	def stop_all(self, quiet=False):
		"""Every pump off; the timer pauses."""
		with self._lock:
			was = bool(self._on) or self.timing()
			self._left = self.left_s()
			self._deadline = None
			self._on.clear()
		self._wake.set()
		if was and not quiet:
			self._event("stop", left_s=round(self._left), **self._step_info(self.step()))

	## ------------------------------------------------------------- timer, steps
	def nudge_timer(self, step_s):
		with self._lock:
			total = self.total_s + step_s
			left = self.left_s() + step_s
			if total < TIMER_STEP_S or left <= 0:
				raise RuntimeError("the timer cannot go lower")
			self.total_s = total
			if self._deadline is None:
				self._left = left
			else:
				self._deadline += step_s
		return self.total_s

	def tap_step(self, i):
		"""Done <-> not done. Returns the new value."""
		with self._lock:
			before = self.step()
			self.done[i] = not self.done[i]
			moved = self.step() != before
			if moved:
				self.stop_all(quiet=True)
				self._left = self.total_s
			value = self.done[i]
		self._event("step_done" if value else "step_undone", by="tap", **self._step_info(i))
		return value

	def _expire(self):
		with self._lock:
			if self._deadline is None or self.clock() < self._deadline:
				return False
			i = self.step()
			self._on.clear()
			self._deadline = None
			self._left = self.total_s
			if i is not None:
				self.done[i] = True
			self._tick_due = True
			nxt = self.step()
		self._event("step_done", by="timer", seconds=self.total_s, **self._step_info(i))
		self.emit("{} done -- {}".format(
			self.steps[i] if i is not None else "timer",
			"next: {}, then START ALL".format(self.steps[nxt]) if nxt is not None
			else "all steps done"))
		return True

	## ------------------------------------------------------------- worker
	def start(self):
		if self._thread is None or not self._thread.is_alive():
			self._halt.clear()
			self._thread = threading.Thread(target=self._work, name="clean-worker", daemon=True)
			self._thread.start()
		return self

	def _next(self):
		"""(pump, speed) still to send, stops first; None when the boards agree."""
		now = self.clock()
		with self._lock:
			want = dict((n, self._speed[n] if n in self._on else 0.0) for n in self._speed)
		todo = [(n, s) for n, s in want.items()
				if self._sent[n] != s and self._bad.get(n, 0) <= now]
		return min(todo, key=lambda x: x[1] > 0) if todo else None

	def _send(self, n, speed):
		ok = True
		for b, local in self.pool.locate(n):
			if speed > 0:
				d = -1 if local in self.reverse.get(b.label, ()) and not self.is_air(n) else 1
				took, out = b.link.call("run_test", b.pumpset.run_test, local, speed, d)
			else:
				took, out = b.link.call("stop_test", b.pumpset.stop_test, local)
			ok = ok and took and bool(out)
		if ok:
			self._sent[n] = speed
			if self._bad.pop(n, None) is not None:
				self.emit("{} answers again".format(self.label(n)))
		else:
			## it may have been taken: unknown, so whatever is wanted is sent again
			self._sent[n] = None
			if n not in self._bad:
				self.emit("{}: no answer to {} -- trying again".format(
					self.label(n), "start" if speed > 0 else "STOP"), "error")
			self._bad[n] = self.clock() + RETRY_S
		return ok

	def step_once(self):
		"""One pass of the worker. True while there is more to send."""
		self._expire()
		todo = self._next()
		if todo is None:
			if self._tick_due:
				self._tick_due = False
				self._ticks()
			return False
		ok = self._send(*todo)
		if ok and todo[1] > 0:
			self._halt.wait(STAGGER_S)
		return True

	def _ticks(self):
		boards = []
		for n in self.pumps():
			boards += [b for b, _ in self.pool.locate(n) if b not in boards]
		for _ in range(TICKS):
			if self._on or self._halt.is_set():     ## started again: enough
				return
			for b in boards:
				b.link.call("beep", b.pumpset.beep, TICK_MS)
			self._halt.wait(TICK_GAP_S)

	def _work(self):
		while not self._halt.is_set():
			try:
				more = self.step_once()
			except Exception as err:
				log.error("clean worker: %s", err)
				more = False
			if not more:
				self._wake.wait(0.1)
				self._wake.clear()

	def close(self, timeout=8.0):
		"""Stop every pump, wait for the boards to take it, end the worker.
		Returns the labels of pumps that did not confirm."""
		self.stop_all()
		self._halt.set()
		self._wake.set()
		if self._thread is not None:
			self._thread.join(timeout)
		## every pump once more, whatever is believed to be running
		left = self.pumps()
		for attempt in range(3):
			left = [n for n in left if not self._send(n, 0.0)]
			if not left:
				break
			time.sleep(0.3)
		return [self.label(n) for n in left]


## ===================================================================== the screen
def _clock_text(s):
	s = int(s + 0.999)
	return "{}:{:02d}".format(s // 60, s % 60)


def make_clean_view(run, title="clean", banner=""):
	(get_app, HSplit, VSplit, Window, WindowAlign, FormattedTextControl,
	 Dimension, Deck, Pad) = _deck_classes()
	LABEL_W = 7
	CELL = lambda: Dimension(min=3, preferred=9, weight=1)
	NOW = (230, 170, 30)

	class LivePad(Pad):
		"""Fires on press; one with repeat=True goes on while it is held."""

		def __init__(self, deck, name, text, colour, tap, height, width, repeat):
			self._text_fn, self._colour_fn = text, colour
			super().__init__(deck, name, tap=tap, hold=tap if repeat else None)
			self.window.height = height
			self.window.width = width if width is not None else CELL()

		def _text(self):
			return _centred(str(self.deck.safe(self._text_fn, default="?")).split("\n"),
							self.window, self.window.height or 1)

		def _style(self):
			if self.pressed:
				return FLASH
			style = self.deck.safe(self._colour_fn, default=_paint(DARK))
			if get_app().layout.current_window is self.window:
				style += " underline"
			return style

		def press(self):
			self.deck.call(None, self.tap_fn)

		def _down(self):
			super()._down()
			self.press()

		def _up(self):
			self.deck.pointer = "up"
			self.pressed = False
			if self.deck.held is self:
				self.deck.held = None

	def text(fn, width=None, height=1, style="#9a9a9a", align=WindowAlign.CENTER):
		return Window(FormattedTextControl(fn), width=width if width is not None else CELL(),
					  height=height, align=align, style=style)

	class CleanDeckView(Deck):
		def __init__(self):
			super().__init__(title=title, hold_delay=0.45, tick=0.12, hold_limit=4.0,
							 refresh=0.15, log_lines=1)
			run.emit = self.log

		def echo(self, line, level="info"):
			self.history.append({"t": round(time.time() - self._t0, 2),
								 "level": level, "text": str(line)})
			del self.history[:-200]

		def log(self, line, level="info"):
			self.echo(line, level)
			_quiet.on = True
			try:
				(log.warning if level == "error" else log.debug)("cleandeck: %s", line)
			finally:
				_quiet.on = False

		def _pad(self, name, text_fn, colour, tap, height=3, width=None, repeat=False):
			return self._keep(LivePad(self, name, text_fn, colour, tap, height, width, repeat))

		## -- taps ------------------------------------------------------------
		def _toggle(self, n):
			self.log("{} {}".format(run.label(n), "on" if run.toggle(n) else "off"))

		def _nudge(self, n, step):
			self.log("{} speed {:.2f}".format(run.label(n), run.nudge(n, step)))

		def _start(self):
			run.start_all()
			self.log("START ALL: {}".format(run.steps[run.step()]))

		def _stop(self):
			run.stop_all()
			self.log("STOP ALL -- timer paused at {}".format(_clock_text(run.left_s())))

		def _timer(self, s):
			self.log("timer {}".format(_clock_text(run.nudge_timer(s))))

		def _step(self, i):
			done = run.tap_step(i)
			self.log("step {} {} {}".format(i + 1, run.steps[i], "done" if done else "not done"))

		def _cycle_mode(self):
			raise RuntimeError("cycle mode is not on this deck yet")

		## -- layout ----------------------------------------------------------
		def _pump_rows(self):
			tags = run.pool.tags()
			many = len(run.pool.boards) > 1
			heads = [text(run.label(n), style="#7fa0ff bold" if run.is_air(n)
						  else "#d8d8d8 bold") for n in run.pumps()]
			where = [text(tags.get(n, "") if many else "") for n in run.pumps()]
			pads, minus_plus, nudges = [], [], []
			for n in run.pumps():
				def label(n=n):
					word = "NO ANS" if run.failing(n) else "ON" if run.is_on(n) else "OFF"
					return "{}\n{:.2f}".format(word, run.speed(n))

				def colour(n=n):
					if run.failing(n):
						return _paint((230, 120, 0) if _blink_on() else (90, 45, 0))
					return _paint(GREEN if run.is_on(n) else RED_DIM)
				pads.append(self._pad("run " + run.label(n), label, colour,
									  lambda n=n: self._toggle(n), height=4))
				pair = [self._pad("{} {}".format(run.label(n), sign), lambda sign=sign: sign,
								  lambda: _paint((60, 60, 70)),
								  lambda n=n, d=d: self._nudge(n, d), height=2,
								  width=Dimension(min=1, preferred=4, weight=1), repeat=True)
						for sign, d in (("−", -SPEED_STEP), ("+", SPEED_STEP))]
				nudges += pair
				minus_plus.append(VSplit([p.window for p in pair], padding=1, width=CELL()))
			side = lambda t, h=1: text(t, width=LABEL_W, height=h, align=WindowAlign.LEFT)
			rows = [VSplit([side("")] + heads, padding=1),
					VSplit([side("")] + where, padding=1),
					VSplit([side("\n run /\n stop", 4)] + [p.window for p in pads], padding=1),
					VSplit([side(" speed", 2)] + minus_plus, padding=1)]
			return rows, pads, nudges

		def _build(self):
			W = lambda lo, pref: Dimension(min=lo, preferred=pref)
			modes = [self._pad("NORMAL", lambda: "NORMAL", lambda: _paint((20, 110, 200)),
							   lambda: None, height=1, width=W(8, 12)),
					 self._pad("CYCLE", lambda: "CYCLE", lambda: _paint(DARK, bold=False),
							   self._cycle_mode, height=1, width=W(7, 12))]
			rows, pads, nudges = self._pump_rows()

			def timer_text():
				return "\n{}\nof {}".format(_clock_text(run.left_s()), _clock_text(run.total_s))
			timer = Window(FormattedTextControl(timer_text), width=W(9, 13), height=3,
						   align=WindowAlign.CENTER,
						   style=lambda: "#ffffff bold" if run.timing() else "#8a8a8a bold")
			acts = [self._pad("START ALL", lambda: "▶ START ALL",
							  lambda: _paint((0, 70, 25) if run.timing() else GREEN),
							  self._start, width=W(12, 18)),
					self._pad("STOP ALL", lambda: "■ STOP ALL",
							  lambda: _paint((200, 20, 20)), self._stop, width=W(11, 18))]
			less = self._pad("timer −", lambda: "−", lambda: _paint((60, 60, 70)),
							 lambda: self._timer(-TIMER_STEP_S), width=W(3, 6))
			more = self._pad("timer +", lambda: "+", lambda: _paint((60, 60, 70)),
							 lambda: self._timer(TIMER_STEP_S), width=W(3, 6))
			leave = self._pad("Exit", lambda: "Exit", lambda: _paint((70, 70, 70), bold=False),
							  self._exit, width=W(6, 9))
			steps = []
			for i, name in enumerate(run.steps):
				def label(i=i, name=name):
					state = ("done" if run.done[i] else "·" if run.step() != i
							 else "RUNNING" if run.timing() else "NEXT")
					return "{}\n{}\n{}".format(i + 1, name, state)

				def colour(i=i):
					if run.done[i]:
						return _paint((0, 110, 60))
					if run.step() == i:
						return _paint(NOW if _blink_on() else (80, 58, 8))
					return _paint((45, 45, 45), bold=False)
				steps.append(self._pad("step {}".format(i + 1), label, colour,
									   lambda i=i: self._step(i), height=3))

			body = [VSplit([text(" mode", width=LABEL_W, align=WindowAlign.LEFT)] +
						   [p.window for p in modes] + [Window()], padding=1),
					Window(height=1)] + rows + [
					Window(height=1),
					VSplit([Window(width=1)] + [p.window for p in acts] + [Window()] +
						   [less.window, timer, more.window] + [Window(), leave.window], padding=1),
					text(" steps · tap = done / not done", width=Dimension(),
						 align=WindowAlign.LEFT),
					VSplit([Window(width=1)] + [p.window for p in steps] + [Window(width=1)],
						   padding=1)]
			header = Window(FormattedTextControl(self._header_text), height=1, style="class:header")
			log_line = Window(FormattedTextControl(self._log_text), height=1)
			grid = [[p.window for p in row] for row in
					(pads, nudges, acts + [less, more, leave], steps, modes)]
			return HSplit([header] + body + [Window(), log_line]), grid

		def _header_text(self):
			return " {}{} · NO CHIP CONNECTED! · q exits and stops the pumps".format(
				title, " · " + banner if banner else "")

	return CleanDeckView()


def open_clean_deck(run, title="clean", banner=""):
	"""The cleaning screen until Exit / q. Every pump is stopped when it closes,
	however it closes. Returns the labels of pumps that did not confirm the stop."""
	try:
		view = make_clean_view(run, title=title, banner=banner)
		run.start()
		with QuietTerminal(view.echo):
			view.run()
	finally:
		stuck = run.close()
	return stuck
