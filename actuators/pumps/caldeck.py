"""Touch deck for a pump calibration (calrun.CalibrationRun).

AI Generated -- written by Claude (Anthropic), 2026-12-09; laid out again
2026-12-10 after the first review. Fits 80x24.

	 pump calibration · run 2/3 · 87 s left
	 pumps  [1][2][3][4][5][6][7][8][9][10]...    tap: in / out, up to 4

	 ┌ Collected volume (mL) -- measuring-cylinder reading, cumulative ┐
	 │            P1 pump1_8ch   P2 pump2_8ch   P9 pump1_2ch           │
	 │ run 1          3.42           3.10           2.95               │
	 │ run 2          5.8▌            --             --                │
	 │ run 3           --             --             --                │
	 └─────────────────────────────────────────────────────────────────┘
	 ▶ run 2 · P1 pump1_8ch: cylinder reading in mL, Enter for the next
	   [PRIME] [RUN 3/3] [STOP] [RESET] [120 s] [Exit]

Readings are typed on the keyboard, one after another: after a run the
prompt line asks for each pump's reading in turn (digits, ., Backspace,
Enter). Tapping a value types over that one instead.

When every run is done and read, the panel turns into the review: each pump's
three points (mL/min vs speed) and its fitted line. ACCEPT stores the fits and
pushes the bands; REJECT stores nothing; EDIT shows the readings again.

Leaving the deck stops a prime or a run; the readings stay, so opening it
again carries on.
"""

import time

from .pumpdeck import (_deck_classes, _centred, _paint, QuietTerminal, _quiet,
					   DARK, FLASH, GREEN, RED_DIM)
from . import calibration as cal

RUN_TIMES = (60, 120, 180)

PANEL = "bg:#14283a"
CELL_EDIT = (230, 170, 30)


def make_cal_view(run, title="pump calibration", run_times=RUN_TIMES):
	(get_app, HSplit, VSplit, Window, WindowAlign, FormattedTextControl,
	 Dimension, Deck, Pad) = _deck_classes()
	from prompt_toolkit.filters import Condition
	from prompt_toolkit.layout.containers import ConditionalContainer
	from prompt_toolkit.widgets import Frame
	import logging as log

	LABEL_W = 7
	COL = lambda: Dimension(min=8, preferred=16, weight=1)
	times = list(run_times)
	if run.run_s not in times:
		times = sorted(times + [run.run_s])

	class LivePad(Pad):
		def __init__(self, deck, name, text, colour, tap, height=3, width=None):
			self._text_fn, self._colour_fn = text, colour
			super().__init__(deck, name, tap=tap)
			self.window.height = height
			self.window.width = width if width is not None else COL()

		def _text(self):
			lines = str(self.deck.safe(self._text_fn, default="?")).split("\n")
			return _centred(lines, self.window, self.window.height or 1)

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

	def text(fn, width=None, height=1, style="", align=WindowAlign.CENTER):
		return Window(FormattedTextControl(fn), width=width if width is not None else COL(),
					  height=height, align=align, style=style)

	class CalDeckView(Deck):
		def __init__(self):
			super().__init__(title=title, hold_delay=0.45, tick=0.09, hold_limit=2.5,
							 refresh=0.2, log_lines=1)
			self.edit = None              ## (n, k) typed over by a tap; else the next missing
			self.buf = ""
			self.show_table = False       ## EDIT in review: the readings instead of the plots
			self._quiet_keys = set()
			run.emit = self.log
			for k in "0123456789.":
				self._key(k, lambda k=k: self.type(k))
			self._key("backspace", lambda: self.type("⌫"))
			## Enter stores a reading; Deck.key() refuses "enter" (navigation)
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
			if what in self._quiet_keys:          ## a typed key: no log line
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

		## -- typing readings, one after another ---------------------------------
		def target(self):
			"""The reading being typed: a tapped one, else the next missing."""
			if self.edit is not None:
				return self.edit
			if run.phase in ("saved", "rejected") or self.reviewing():
				return None
			nxt = run.missing()
			return nxt[0] if nxt else None

		def reviewing(self):
			return run.reviewing() and not self.show_table

		def type(self, key):
			if self.target() is None:
				raise RuntimeError("nothing to type now")
			if key == "⌫":
				self.buf = self.buf[:-1]
			elif key == "." and "." in self.buf:
				return
			elif len(self.buf) < 7:
				self.buf += key

		def _enter(self):
			if self.target() is not None and self.buf:
				return self.commit()
			current = get_app().layout.current_window
			for w in self._widgets:
				if isinstance(w, Pad) and w.window is current:
					return w.press()

		def commit(self):
			at = self.target()
			if at is None or self.buf in ("", "."):
				return
			n, k = at
			ml = run.set_ml(n, k, float(self.buf))
			self.log("run {} P{}: {:g} mL".format(k + 1, n, ml))
			self.edit, self.buf = None, ""

		def tap_cell(self, n, k):
			if not 0 <= k < run.done:
				raise RuntimeError("run {} is not done yet".format(k + 1))
			if run.phase in ("saved", "rejected"):
				raise RuntimeError("this calibration is closed -- NEW to start another")
			self.edit, self.buf = (n, k), ""

		def prompt(self):
			at = self.target()
			if at is not None:
				n, k = at
				return [("bg:#e6a81e #000000 bold",
						 " ▶ run {} · P{} {}: type the cylinder reading in mL, Enter = next "
						 .format(k + 1, n, run.name(n))),
						("", "  " + self.buf + "▌")]
			if run.phase == "running":
				return [("#9a9a9a", " run {} running -- readings are asked for when it ends"
						 .format(run.done + 1))]
			if self.reviewing():
				return [("bg:#1f5f8b #ffffff bold",
						 " review: ACCEPT stores the fits · REJECT stores nothing · "
						 "EDIT to fix a reading ")]
			if run.phase == "setup" and not run.done:
				return [("#9a9a9a", " pick pumps, PRIME, empty the cylinders, then RUN 1 -- "
						 "do not empty them again")]
			return [("#9a9a9a", " " + run.status())]

		## -- the panels -----------------------------------------------------------
		def _pad(self, name, text_fn, colour, tap, height=3, width=None):
			return self._keep(LivePad(self, name, text_fn, colour, tap, height, width))

		def _picker(self):
			pads = []
			for n in run.choices():
				def colour(n=n):
					on = n in run.pumps()
					if run.locked():
						return _paint((30, 80, 130) if on else (30, 30, 30), bold=on)
					return _paint((20, 110, 200) if on else (55, 55, 55), bold=on)

				def tap(n=n):
					on = run.toggle_pump(n)
					self.log("P{} {} ({})".format(n, "in" if on else "out",
												  ", ".join("P{}".format(p) for p in run.pumps())
												  or "none"))
				pads.append(self._pad("pick P{}".format(n), lambda n=n: str(n), colour, tap,
									  height=2, width=Dimension(min=3, preferred=5, weight=1)))
			return pads

		def _table(self):
			def head(i):
				def fn():
					p = run.pumps()
					return "P{} {}".format(p[i], run.name(p[i])) if i < len(p) else ""
				return text(fn, style="#d8d8d8 bold")

			def cell(i, k):
				def n():
					p = run.pumps()
					return p[i] if i < len(p) else None

				def txt():
					if n() is None:
						return ""
					if self.target() == (n(), k):
						return "{}▌".format(self.buf)
					ml = run.volume(n(), k)
					if ml is not None:
						return "{:.2f}".format(ml)
					if run.phase == "running" and k == run.done:
						return "running…"
					return "--"

				def colour():
					if n() is None:
						return PANEL
					if self.target() == (n(), k):
						return _paint(CELL_EDIT)
					if run.volume(n(), k) is not None:
						return PANEL + " #ffffff bold"
					return PANEL + " #7a8a9a"

				def tap():
					if n() is not None:
						self.tap_cell(n(), k)
				return self._pad("run {} P{}".format(k + 1, i), txt, colour, tap, height=1)

			slots = range(run.max_pumps)
			rows = [VSplit([text("", width=LABEL_W)] + [head(i) for i in slots], padding=1)]
			for k in range(run.runs):
				rows.append(VSplit([text(" run {}".format(k + 1), width=LABEL_W,
										 align=WindowAlign.LEFT, style="#c8d8e8")] +
								   [cell(i, k).window for i in slots], padding=1))
			return Frame(HSplit(rows, style=PANEL),
						 title="Collected volume (mL) -- measuring-cylinder reading, cumulative",
						 style=PANEL)

		def _plots(self):
			def plot(i):
				def fn():
					p = run.pumps()
					if i >= len(p):
						return ""
					n = p[i]
					rec = run.fit(n)
					pts = rec["points"] if rec else []
					line = rec["fit"] if rec else None
					sub = ("slope {:.2f} · r² {:.3f}".format(line[0], rec["r2"] or 0)
						   if line else "no fit")
					w = {1: 60, 2: 36, 3: 24}.get(len(p), 18)
					return "\n".join(["P{} {}".format(n, run.name(n)), sub] + cal.text_plot(
						pts, line, width=w, height=7, x_range=run.safe(n)))
				return ConditionalContainer(
					text(fn, height=11, align=WindowAlign.LEFT),
					filter=Condition(lambda i=i: i < len(run.pumps())))
			body = VSplit([plot(i) for i in range(run.max_pumps)], padding=2)
			return Frame(body, title="Review: mL/min vs speed · o = runs · ··· = fit")

		def _actions(self):
			review = lambda: run.reviewing()
			closed = lambda: run.phase in ("saved", "rejected")

			def p1():
				if closed():
					return "accepted" if run.phase == "saved" else "rejected"
				if review():
					return "ACCEPT"
				return "■ PRIMING" if run.phase == "priming" else "PRIME"

			def p1_colour():
				if closed():
					return _paint(DARK, bold=False)
				if review():
					return _paint((0, 140, 60))
				return _paint((0, 90, 200) if run.phase == "priming" else (20, 50, 90))

			def p1_tap():
				if closed():
					return
				if review():
					fits = run.accept()
					self.show_table = False
					return self.log("accepted: {} fit(s) stored, bands pushed".format(len(fits)))
				run.prime()

			def p2():
				if closed():
					return "NEW"
				if review():
					return "REJECT"
				if run.phase == "running":
					return "RUN {}/{}\n{:.0f} s".format(run.done + 1, run.runs,
														 run.seconds_left() or 0)
				return "RUN {}/{}".format(min(run.done + 1, run.runs), run.runs)

			def p2_colour():
				if closed():
					return _paint((20, 50, 90))
				if review():
					return _paint((160, 30, 30))
				if run.phase == "running":
					return _paint(GREEN)
				ok = (run.pumps() and not run.busy() and run.done < run.runs
					  and not run.missing())
				return _paint((0, 120, 40) if ok else DARK, bold=bool(ok))

			def p2_tap():
				if closed():
					self.edit, self.buf, self.show_table = None, "", False
					return run.reset()
				if review():
					self.show_table = False
					return run.reject()
				run.run_next()

			def p3():
				return "STOP"

			def p4():
				if run.reviewing():
					return "PLOTS" if self.show_table else "EDIT\nreadings"
				return "RESET"

			def p4_tap():
				if run.reviewing():
					self.show_table = not self.show_table
					return
				self.edit, self.buf, self.show_table = None, "", False
				run.reset()

			def next_time():
				i = times.index(run.run_s) if run.run_s in times else -1
				run.set_run_s(times[(i + 1) % len(times)])
				self.log("run time {:.0f} s".format(run.run_s))

			W = lambda: Dimension(min=6, preferred=11, weight=1)
			return [
				self._pad("act1", p1, p1_colour, p1_tap, width=W()),
				self._pad("act2", p2, p2_colour, p2_tap, width=W()),
				self._pad("STOP", p3, lambda: _paint((200, 20, 20)), self._stop, width=W()),
				self._pad("act4", p4, lambda: _paint(
					(60, 60, 110) if run.reviewing() else RED_DIM, bold=False), p4_tap, width=W()),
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

		def _build(self):
			picks = self._picker()
			acts = self._actions()
			show_plots = Condition(lambda: self.reviewing() or run.phase == "saved")
			body = [
				VSplit([text(" pumps", width=LABEL_W, align=WindowAlign.LEFT,
							 style="#9a9a9a")] + [p.window for p in picks], padding=1),
				text(lambda: " tap pumps in / out, up to {}".format(run.max_pumps)
					 if not run.locked() else "", width=None, style="#7a7a7a",
					 align=WindowAlign.LEFT),
				ConditionalContainer(self._table(), filter=~show_plots),
				ConditionalContainer(self._plots(), filter=show_plots),
				Window(FormattedTextControl(self.prompt), height=1),
				Window(height=Dimension(min=0, max=1)),
				VSplit([p.window for p in acts], padding=1),
			]
			header = Window(FormattedTextControl(self._header_text), height=1,
							style="class:header")
			log_line = Window(FormattedTextControl(self._log_text), height=self.log_lines)
			grid = [[p.window for p in picks], [p.window for p in acts]]
			return HSplit([header] + body + [Window()] + [log_line]), grid

		def _header_text(self):
			return " {} · {} · q exits {}".format(self.title, self.safe(run.status, "?"),
												  time.strftime("%H:%M:%S"))

	return CalDeckView()


def open_cal_deck(run, title="pump calibration"):
	"""Run the calibration screen until Exit / q. Pumps stop when it closes."""
	return make_cal_view(run, title=title).run()
