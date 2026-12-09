"""Touch deck for a pump calibration (calrun.CalibrationRun).

AI Generated -- written by Claude (Anthropic), 2026-12-09.

Same look and feel as the pump deck; fits 80x24.

	 pump   [ P3 pump3_8ch ] [ P4 pump4_8ch ] [ + add ] [ + add ]   tap: next pump
	 speed    .030 .115 .200   .030 .115 .200
	 run 1  [ .030   3.42 ] [ .030   --   ]                         tap: type the mL
	 run 2  [ .115    ...  ] ...
	 run 3  ...
	 fit      2.65/min r².99
	        [ PRIME ][ RUN 1/3 ][ STOP ][ SAVE ][ RESET ][ 120 s ][ Exit ]
	        [7][8][9][4][5][6][1][2][3][0][.][⌫][OK]

The number pad (or the keyboard's digits, . and Backspace) types into the
selected run cell (the cylinder reading: cumulative, never emptied between runs) -- or, with none selected, the first empty one; OK, Enter or
a second tap on the cell stores it and moves to the next empty one. Leaving the deck stops a prime or a run; the volumes stay,
so opening it again carries on.
"""

import time

from .pumpdeck import (_deck_classes, _centred, _paint, QuietTerminal, _quiet,
					   DARK, FLASH, GREEN, RED_DIM)

RUN_TIMES = (60, 120, 180)
KEYPAD = ("7", "8", "9", "4", "5", "6", "1", "2", "3", "0", ".", "⌫", "OK")

SLOT_ON = (20, 70, 120)
CELL_EDIT = (230, 170, 30)
CELL_SET = (35, 60, 45)
CELL_TODO = (90, 35, 35)


def make_cal_view(run, title="pump calibration", run_times=RUN_TIMES):
	(get_app, HSplit, VSplit, Window, WindowAlign, FormattedTextControl,
	 Dimension, Deck, Pad) = _deck_classes()
	import logging as log

	LABEL_W = 6
	CELL = lambda: Dimension(min=6, preferred=16, weight=1)
	TALL = lambda: Dimension(min=1, preferred=3, max=3)
	SLOT_H = lambda: Dimension(min=1, preferred=2, max=2)
	ROW_H = lambda: Dimension(min=1, preferred=2, max=2)     ## a finger-sized cell
	times = list(run_times)
	if run.run_s not in times:
		times = sorted(times + [run.run_s])

	class LivePad(Pad):
		def __init__(self, deck, name, text, colour, tap, height=None, width=None):
			self._text_fn, self._colour_fn = text, colour
			super().__init__(deck, name, tap=tap)
			self.window.height = height if height is not None else TALL()
			self.window.width = width if width is not None else CELL()

		def _text(self):
			lines = str(self.deck.safe(self._text_fn, default="?")).split("\n")
			return _centred(lines, self.window)

		def _style(self):
			if self.pressed:
				return FLASH
			style = self.deck.safe(self._colour_fn, default=_paint(DARK))
			if get_app().layout.current_window is self.window:
				style += " underline"
			return style

		def press(self):
			if self.tap_fn:
				self.deck.call(None, self.tap_fn)

		def _down(self):
			super()._down()
			self.press()

		def _up(self):
			self.deck.pointer = "up"
			self.pressed = False
			if self.deck.held is self:
				self.deck.held = None

	def label(text, height=1):
		holder = []
		win = Window(FormattedTextControl(lambda: _centred([text], holder[0], 1)),
					 width=LABEL_W, height=height, style="#9a9a9a")
		holder.append(win)
		return win

	class CalDeckView(Deck):
		def __init__(self):
			super().__init__(title=title, hold_delay=0.45, tick=0.09, hold_limit=2.5,
							 refresh=0.2, log_lines=2)
			self.run_ = run
			self.edit = None              ## (n, k) being typed
			self.buf = ""
			self._quiet_keys = set()
			run.emit = self.log
			for k in "0123456789.":
				self._key(k, lambda k=k: self.type(k))
			self._key("backspace", lambda: self.type("⌫"))
			## Enter stores a volume being typed; otherwise it presses the
			## focused pad, as everywhere else on the deck. Added straight to
			## _keys: Deck.key() refuses "enter" (navigation).
			self._quiet_keys.add("enter")
			self._keys.append(("enter", self._enter, "enter"))

		## -- logging, as the pump deck ----------------------------------------
		def echo(self, text, level="info"):
			self.history.append({"t": round(time.time() - self._t0, 2),
								 "level": level, "text": str(text)})
			del self.history[:-200]

		def log(self, text, level="info"):
			self.echo(text, level)
			_quiet.on = True
			try:
				(log.warning if level == "error" else log.debug)("caldeck: %s", text)
			finally:
				_quiet.on = False

		def call(self, what, fn, *args):
			if what in self._quiet_keys:          ## a typed digit: no log line
				try:
					fn(*args)
					return True
				except Exception as err:
					self.log(str(err), "error")
					return False
			return super().call(what, fn, *args)

		def _key(self, key, fn):
			self._quiet_keys.add(key)
			self.key(key, fn, help=key)

		def run(self):
			with QuietTerminal(self.echo):
				try:
					return super().run()
				finally:
					if run.phase in ("priming", "running"):
						run.stop()
						self.echo("deck closed: pumps stopped")

		def _enter(self):
			if self.edit is not None:
				return self.commit()
			current = get_app().layout.current_window
			for w in self._widgets:
				if isinstance(w, Pad) and w.window is current:
					return w.press()

		## -- typing a volume ---------------------------------------------------
		def select(self, n, k):
			if (n, k) == self.edit:
				return self.commit()
			if not 0 <= k < run.done:
				raise RuntimeError("run {} is not done yet".format(k + 1))
			self.edit, self.buf = (n, k), ""

		def type(self, key):
			if key == "OK":
				return self.commit()
			if self.edit is None:
				nxt = run.missing()
				if not nxt:
					raise RuntimeError("tap a run cell first")
				self.edit, self.buf = nxt[0], ""
			if key == "⌫":
				self.buf = self.buf[:-1]
			elif key == "." and "." in self.buf:
				return
			elif len(self.buf) < 7:
				self.buf += key

		def commit(self):
			if self.edit is None:
				return
			n, k = self.edit
			if self.buf in ("", "."):
				self.edit = None
				return
			ml = run.set_ml(n, k, float(self.buf))
			self.log("P{} run {}: {:g} mL".format(n, k + 1, ml))
			nxt = run.missing()
			self.edit, self.buf = (nxt[0], "") if nxt else (None, "")

		## -- pads --------------------------------------------------------------
		def _pad(self, name, text, colour, tap, height=None, width=None):
			return self._keep(LivePad(self, name, text, colour, tap, height, width))

		def _slot(self, i):
			def text():
				n = run.slots[i]
				if n is None:
					return "+ add\n" if not run.locked() else "--\n"
				return "P{}\n{}".format(n, run.name(n))

			def colour():
				if run.slots[i] is None:
					return _paint(DARK, bold=False)
				return _paint(SLOT_ON if not run.locked() else (40, 50, 60))

			def tap():
				n = run.cycle_slot(i)
				self.log("slot {}: {}".format(i + 1, "P{} {}".format(n, run.name(n)) if n
											  else "empty"))
			return self._pad("slot {}".format(i + 1), text, colour, tap, height=SLOT_H())

		def _cell(self, i, k):
			def n():
				return run.slots[i]

			def text():
				if n() is None:
					return ""
				speed = "{:.3f}".format(run.speeds(n())[k]).lstrip("0")
				if self.edit == (n(), k):
					return "{} {}▌".format(speed, self.buf)
				ml = run.volume(n(), k)
				if ml is not None:     ## the reading, and what this run moved
					d = run.moved(n(), k)
					return "{} {:.2f}\n+{:.2f}".format(speed, ml, d) if d is not None and k \
						else "{} {:6.2f}".format(speed, ml)
				if run.phase == "running" and k == run.done:
					return "{}  run…".format(speed)
				return "{}   --  ".format(speed)

			def colour():
				if n() is None:
					return _paint(DARK, bold=False)
				if self.edit == (n(), k):
					return _paint(CELL_EDIT)
				if run.volume(n(), k) is not None:
					return _paint(CELL_SET, bold=False)
				if k < run.done:
					return _paint(CELL_TODO)
				return _paint((45, 45, 45), bold=False)

			def tap():
				if n() is not None:
					self.select(n(), k)
			return self._pad("run {} slot {}".format(k + 1, i + 1), text, colour, tap,
							 height=ROW_H())

		def _info(self, i, fn):
			return Window(FormattedTextControl(
				lambda: self.safe(lambda: fn(run.slots[i]) if run.slots[i] else "", "?")),
				width=CELL(), height=1, align=WindowAlign.CENTER, style="#c8c8c8")

		def _actions(self):
			def prime_text():
				return "■ PRIMING" if run.phase == "priming" else "PRIME"

			def run_text():
				if run.phase == "running":
					return "RUN {}/{}\n{:.0f} s".format(run.done + 1, run.runs,
														 run.seconds_left() or 0)
				if run.done >= run.runs:
					return "runs done"
				return "RUN {}/{}".format(run.done + 1, run.runs)

			def ready():
				return run.pumps() and not run.busy() and run.phase != "saved"

			def run_colour():
				if run.phase == "running":
					return _paint(GREEN)
				ok = ready() and run.done < run.runs and not run.missing()
				return _paint((0, 120, 40) if ok else DARK, bold=ok)

			def save_ok():
				return run.done >= 2 and not run.busy() and run.phase != "saved"

			def next_time():
				i = times.index(run.run_s) if run.run_s in times else -1
				run.set_run_s(times[(i + 1) % len(times)])
				self.log("run time {:.0f} s".format(run.run_s))

			W = lambda: Dimension(min=5, preferred=11, weight=1)
			return [
				self._pad("PRIME", prime_text,
						  lambda: _paint((0, 90, 200) if run.phase == "priming"
										 else ((20, 50, 90) if ready() or run.phase == "priming"
											   else DARK)),
						  run.prime, width=W()),
				self._pad("RUN", run_text, run_colour, run.run_next, width=W()),
				self._pad("STOP", lambda: "STOP", lambda: _paint((200, 20, 20)), self._stop,
						  width=W()),
				self._pad("SAVE", lambda: "saved" if run.phase == "saved" else "SAVE",
						  lambda: _paint((170, 120, 0) if save_ok() else DARK, bold=save_ok()),
						  self._save, width=W()),
				self._pad("RESET", lambda: "RESET", lambda: _paint(RED_DIM, bold=False),
						  run.reset, width=W()),
				self._pad("run time", lambda: "{:.0f} s\nper run".format(run.run_s),
						  lambda: _paint((50, 50, 70) if not run.done else DARK, bold=False),
						  next_time, width=W()),
				self._pad("Exit", lambda: "Exit", lambda: _paint((70, 70, 70), bold=False),
						  self._exit, width=W()),
			]

		def _stop(self):
			was = run.phase
			run.stop()
			self.log("STOP ({})".format(was))

		def _save(self):
			if self.edit is not None and self.buf:
				self.commit()
			fits = run.save()
			self.log("saved {} fit(s); bands pushed".format(len(fits)) if fits
					 else "nothing stored", "info" if fits else "error")

		def _keypad(self):
			pads = []
			for key in KEYPAD:
				colour = ((0, 110, 50) if key == "OK" else (80, 40, 40) if key == "⌫"
						  else (45, 45, 60))
				pads.append(self._pad("key " + key, lambda key=key: key,
									  lambda c=colour: _paint(c), lambda key=key: self.type(key),
									  height=Dimension(min=1, preferred=2, max=2),
									  width=Dimension(min=3, preferred=5, weight=1)))
			return pads

		def _build(self):
			slots = range(len(run.slots))
			rows, grid = [], []

			heads = [self._slot(i) for i in slots]
			rows.append(VSplit([label("pump", 2)] + [p.window for p in heads], padding=1))
			grid.append([p.window for p in heads])
			rows.append(VSplit([label("speed")] + [
				self._info(i, lambda n: " ".join("{:.3f}".format(s).lstrip("0")
												 for s in run.speeds(n))) for i in slots],
				padding=1))
			for k in range(run.runs):
				cells = [self._cell(i, k) for i in slots]
				rows.append(VSplit([label("run {}".format(k + 1))] + [c.window for c in cells],
								   padding=1))
				grid.append([c.window for c in cells])

			def fit_text(n):
				rec = run.fit(n)
				if rec is None or not rec["fit"]:
					return "fit: --"
				return "{:.2f}/min r² {:.2f}".format(rec["fit"][0], rec["r2"] or 0)
			rows.append(VSplit([label("fit")] + [self._info(i, fit_text) for i in slots],
							   padding=1))

			acts = self._actions()
			rows.append(Window(height=Dimension(min=0, preferred=1, max=1)))
			rows.append(VSplit([Window(width=LABEL_W)] + [p.window for p in acts], padding=1))
			rows.append(Window(height=Dimension(min=0, preferred=1, max=1)))
			grid.append([p.window for p in acts])
			keys = self._keypad()
			rows.append(VSplit([label("mL", 2)] + [p.window for p in keys], padding=1))
			grid.append([p.window for p in keys])

			header = Window(FormattedTextControl(self._header_text), height=1,
							style="class:header")
			log_lines = Window(FormattedTextControl(self._log_text), height=self.log_lines)
			return HSplit([header] + rows + [Window()] + [log_lines]), grid

		def _header_text(self):
			return " {} · {} · q exits {}".format(self.title, self.safe(run.status, "?"),
												  time.strftime("%H:%M:%S"))

	return CalDeckView()


def open_cal_deck(run, title="pump calibration"):
	"""Run the calibration screen until Exit / q. Pumps stop when it closes."""
	return make_cal_view(run, title=title).run()
