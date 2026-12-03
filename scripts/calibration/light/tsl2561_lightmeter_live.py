"""
Live light-meter panel for lux1 (TSL2561): raw counts -> PFD, plotted in the terminal.
AI Generated (Claude, Anthropic), 2026-12-03, with Yatharth.

    create_exp()      optional: a standalone experiment that records the stream
    start()           connect lux1, sample, and open the panel (blocks until q)
    stream(seconds)   the same without the panel, for logging or tests
    stop()            stop sampling; closes the experiment only if create_exp() made it

Recording follows the open experiment: with none open the panel only displays; with one
open (this script's or another's) it writes to that experiment's `lightmeter` stream.

The conversion is in tsl2561_pfd.py (one formula for red, green, blue, any wavelength
and white). The TSL2561 reads at most ~10-15 Hz (13.7 ms integration plus the serial round
trip); a shorter period just runs as fast as the sensor allows and the panel shows the rate.
"""

import collections
import shutil
import threading
import time
import logging as log

from expframework.experiment import Experiment
from hive.assembly import ScopeAssembly
from hive.processorgroups.micropython import SerialMPDevice
from scripts.calibration.light import tsl2561_pfd as P

__description__ = "Live lux1 light meter: counts, PFD (red/green/blue/white/any wavelength), terminal plot."

SETTINGS = {
	"board": "lux1",
	"period_s": 0.02,          ## asked for 50 Hz; the sensor caps it (see the docstring)
	"gain": 16,
	"integration_ms": 101,
	"light": "white",          ## red | green | blue | white | wavelength
	"wavelength_nm": 550,
	"white_spectrum": None,    ## CSV of wavelength_nm,relative_power; None = CIE LED-B3
	"discards": 2,             ## readings dropped after a gain/integration change
	"window_s": 60,
	"display": "pfd",          ## pfd | ch0 | ch1 | ch1/ch0
	"save_every_s": 30,
}
STREAM = "lightmeter"
SERIAL_TIMEOUT_S = 5

_meter = None                  ## proxy of the Pico's `lightmeter`
_sampler = None
_own_exp = None                ## the experiment create_exp() made, if any


## ---------------------------------------------------------------- experiment
def create_exp():
	"""A standalone experiment for the light meter. Optional: without it nothing is saved."""
	global exp, _own_exp
	exp = Experiment.Construct(["light", "lightmeter", "live"])
	exp.params.update(SETTINGS)
	_own_exp = exp
	return exp


def _settings():
	cur = Experiment.current
	params = getattr(cur, "params", None) or {}
	return {k: params.get(k, v) for k, v in SETTINGS.items()}


## ---------------------------------------------------------------- connection
def connect(board=None):
	"""The `lightmeter` proxy of the Pico whose board.name is `board`."""
	global _meter
	scope = ScopeAssembly.current
	board = board or _settings()["board"]
	have = scope.devices.get("lightmeter") if scope else None
	if have is not None and (getattr(have, "config", {}) or {}).get("board") == board:
		_meter = have
		return _meter
	if scope:                                  ## never probe a port the scope already holds
		for d in scope.devices.values():
			if isinstance(d, SerialMPDevice) and d.connected and d.port not in SerialMPDevice.exclusion_list:
				SerialMPDevice.exclusion_list.append(d.port)
	dev = SerialMPDevice(name=board, search_name=board, connect="autoconnect", exec_main=True, handshake=False)
	if not dev.connected:
		raise RuntimeError(f"{board} not found on USB. Plugged in, and board.py says name = {board!r}?")
	ser = getattr(dev.device, "serial", None)  ## main's serial calls have no timeout of their own
	if ser is not None:
		ser.timeout = ser.write_timeout = SERIAL_TIMEOUT_S
	proxy = dev.emit_proxy("lightmeter")
	proxy.config = dev.device_config("lightmeter")
	if not str(proxy.config.get("chip", "")).startswith("TSL2561"):
		raise RuntimeError(f"{board}: not a TSL2561 light meter: {proxy.config}")
	if scope:
		if "lightmeter" not in scope.devices:
			scope.add_device("lightmeter", proxy, description=f"{board}: TSL2561 light meter.")
		if board not in scope.devices:
			scope.add_device(board, dev, description="Pico: TSL2561 light meter.")
	_meter = proxy
	return _meter


## ---------------------------------------------------------------- sampler
class Sampler(threading.Thread):
	"""Reads the meter on a fixed slot grid; never raises; the UI only queues changes."""

	def __init__(self, meter, settings):
		super().__init__(name="lightmeter-sampler", daemon=True)
		self.meter, self.s = meter, dict(settings)
		self.stop_ev, self.lock = threading.Event(), threading.Lock()
		self.buf = collections.deque()
		self.last, self.state, self.errors, self.paused = None, "starting", 0, False
		self.pending, self.discard, self.rate = (self.s["gain"], self.s["integration_ms"]), 0, 0.0
		self.spectrum = P.load_spectrum(self.s["white_spectrum"])
		self.ppfd_per_lux = P.ppfd_per_lux(self.spectrum)
		self.k = 0.0
		self.exp, self.ms, self._saved = None, None, time.monotonic()
		self._recompute()

	## -- called from the UI: quick, no Pico traffic
	def set(self, key, value):
		with self.lock:
			self.s[key] = value
			if key in ("gain", "integration_ms"):
				self.pending = (self.s["gain"], self.s["integration_ms"])
			if key in ("light", "wavelength_nm", "gain", "integration_ms"):
				self._recompute()
		if self.exp is not None:
			self.exp.log("lightmeter_setting", attribs={key: value})

	def _recompute(self):
		rec = (getattr(self.meter, "config", {}) or {}).get("record")
		self.k = P.pfd_per_count(self.s["light"], self.s["gain"], self.s["integration_ms"],
								 self.s["wavelength_nm"], self.spectrum, rec)

	def record_to(self, exp):
		"""Write into exp's `lightmeter` stream (made if missing); None = display only."""
		self.exp = exp
		if exp is None:
			return
		ms = exp.mstreams.get(STREAM) or exp.new_measurementstream(
			STREAM, monitors=["gain", "integration_ms", "light", "wavelength_nm", "spectrum"],
			measurements=["ch0", "ch1", "saturated", "pfd", "lux", "pfd_lux"])
		ms.auto_update_explogs = ms.auto_update_df = ms.auto_update_tables = False
		self.ms = ms

	## -- the thread
	def run(self):
		nxt = time.monotonic()
		stamps = collections.deque(maxlen=20)
		while not self.stop_ev.is_set():
			if self.pending:
				self._configure()
				continue
			if self.paused:
				self.state = "paused"
				self.stop_ev.wait(0.1)
				continue
			now = time.monotonic()
			if nxt > now:
				self.stop_ev.wait(nxt - now)
			nxt = max(nxt + self.s["period_s"], time.monotonic())    ## late slots are skipped
			try:
				r = self.meter.read()
				ch0, ch1, sat = int(r["ch0"]), int(r["ch1"]), bool(r["saturated"])
			except Exception as e:
				self.errors += 1
				self.state = f"error: {e}"[:60]
				log.warning(f"lightmeter read failed: {e}")
				self.stop_ev.wait(0.5)
				continue
			if self.discard:
				self.discard -= 1
				self.state = "warming up"
				continue
			self.state = "streaming"
			stamps.append(time.monotonic())
			if len(stamps) > 1:
				self.rate = (len(stamps) - 1) / (stamps[-1] - stamps[0])
			self._take(ch0, ch1, sat)
		self.state = "stopped"

	def _configure(self):
		with self.lock:
			gain, integ = self.pending
			self.pending = None
		self.state = "configuring"
		try:
			self.meter.configure(gain, integ)
			self.discard = self.s["discards"]
		except Exception as e:
			self.errors += 1
			self.state = f"configure failed: {e}"[:60]
			self.stop_ev.wait(0.5)

	def _take(self, ch0, ch1, sat):
		s = self.s
		lux = P.lux(ch0, ch1, s["gain"], s["integration_ms"])
		row = {"t": time.time(), "ch0": ch0, "ch1": ch1, "saturated": sat,
			   "pfd": ch0 * self.k, "lux": lux, "pfd_lux": lux * self.ppfd_per_lux}
		self.last = row
		self.buf.append(row)
		while self.buf and row["t"] - self.buf[0]["t"] > s["window_s"]:
			self.buf.popleft()
		if self.ms is not None:
			reading = self.ms(gain=s["gain"], integration_ms=s["integration_ms"], light=s["light"],
							  wavelength_nm=s["wavelength_nm"], spectrum=s["white_spectrum"] or "CIE LED-B3",
							  ch0=ch0, ch1=ch1, saturated=sat, pfd=row["pfd"], lux=lux, pfd_lux=row["pfd_lux"])
			self.exp.logs["results"].append(dict(reading))
			if time.monotonic() - self._saved > s["save_every_s"]:
				self.save()

	def save(self):
		self._saved = time.monotonic()
		if self.exp is not None:
			try:
				self.exp.__save__()
			except Exception as e:
				log.warning(f"lightmeter: save failed: {e}")

	def halt(self, timeout=3):
		self.stop_ev.set()
		self.join(timeout)


## ---------------------------------------------------------------- panel
def _colour_of(ratio):
	return "red" if ratio > 0.1 else ("green" if ratio > 0.025 else "blue")


def _series(s):
	key = s.s["display"]
	if key == "ch1/ch0":
		return [r["ch1"] / r["ch0"] if r["ch0"] else 0 for r in s.buf]
	return [r[key] for r in s.buf]


def _plot(s, height):
	import plotext as plt
	from prompt_toolkit.formatted_text import ANSI
	rows = list(s.buf)
	if len(rows) < 2:
		return ANSI(" waiting for readings...")
	t0 = rows[-1]["t"]
	plt.clf()
	plt.plot([r["t"] - t0 for r in rows], _series(s), marker="braille")
	units = {"pfd": "PFD (umol/m2/s)", "ch0": "ch0 counts", "ch1": "ch1 counts", "ch1/ch0": "ch1/ch0"}
	plt.title(f"{units[s.s['display']]}  ({s.s['light']})")
	plt.xlabel("seconds")
	plt.plotsize(shutil.get_terminal_size().columns - 2, height)
	plt.theme("clear")
	return ANSI(plt.build())


def _panel(s):
	from core.idioms.deck import Deck
	from prompt_toolkit.layout.containers import Window
	from prompt_toolkit.layout.controls import FormattedTextControl

	class LightDeck(Deck):
		def _build(self):
			root, grid = super()._build()
			root.children.insert(1, Window(FormattedTextControl(lambda: _plot(s, 16)), height=17))
			return root, grid

	rec = s.exp.name if s.exp is not None else "not recording (no experiment open)"
	d = LightDeck(title=f"lux1 light meter · {rec}", status=lambda: f"{s.state} · {s.rate:.1f} Hz · errors {s.errors}")
	g = lambda k: (lambda: s.s[k])
	d.choice("gain", [1, 16], g("gain"), lambda v: s.set("gain", v))
	d.row_break()
	d.choice("integration ms", [13.7, 101, 402], g("integration_ms"), lambda v: s.set("integration_ms", v))
	d.row_break()
	d.choice("light", ["red", "green", "blue", "white", "wavelength"], g("light"), lambda v: s.set("light", v))
	d.row_break()
	d.choice("display", ["pfd", "ch0", "ch1", "ch1/ch0"], g("display"), lambda v: s.set("display", v))
	last = lambda k, f="{:.4g}": (lambda: f.format(s.last[k]) if s.last else "-")
	ratio = lambda: (lambda r: f"{r:.3f} ({_colour_of(r)}-like)")(s.last["ch1"] / s.last["ch0"]) if s.last and s.last["ch0"] else "-"
	d.panel("reading", [d.readout("ch0", last("ch0", "{}")), d.readout("ch1", last("ch1", "{}")),
						d.readout("PFD", last("pfd")), d.readout("sat", last("saturated", "{}")),
						d.readout("ch1/ch0", ratio)])
	d.panel("white check", [d.readout("lux", last("lux", "{:.1f}")), d.readout("PFD_lux", last("pfd_lux")),
							d.readout("ratio", lambda: f"{s.last['pfd'] / s.last['pfd_lux']:.2f}" if s.last and s.last["pfd_lux"] else "-"),
							d.readout("white", lambda: s.s["white_spectrum"] or "CIE LED-B3")])
	d.panel("settings", [d.field("λ nm", g("wavelength_nm"), lambda v: s.set("wavelength_nm", v), min=300, max=1100),
						 d.field("period s", g("period_s"), lambda v: s.set("period_s", v), min=0.0),
						 d.readout("sensor", lambda: "{board} {chip}".format(**s.meter.config))])
	d.button("pause/resume", lambda: setattr(s, "paused", not s.paused))
	d.button("mark", lambda: s.exp.note(f"mark: PFD {s.last['pfd']:.4g}") if s.exp is not None and s.last else None)
	d.button("clear plot", lambda: s.buf.clear())
	return d


## ---------------------------------------------------------------- entry points
def _begin():
	global _sampler
	meter = _meter or connect()
	if _sampler is None or not _sampler.is_alive():
		_sampler = Sampler(meter, _settings())
		_sampler.record_to(Experiment.current)
		_sampler.start()
	return _sampler


def start():
	"""Connect, sample and open the panel. Blocks until the panel is closed (q)."""
	s = _begin()
	from actuators.pumps.pumpdeck import QuietTerminal
	d = _panel(s)
	try:
		with QuietTerminal(lambda line, level="info": d.log(line.rstrip(), level)):
			d.run()
	finally:
		_finish()


def stream(seconds):
	"""Sample (and record, if an experiment is open) for `seconds`, without the panel."""
	s = _begin()
	try:
		time.sleep(seconds)
	finally:
		_finish()
	return s


def _finish():
	global _sampler
	s = _sampler
	if s is None:
		return
	s.halt()
	if s.exp is not None:
		try:
			s.exp.logs.update(ScopeAssembly.current.get_config())
		except Exception as e:
			log.warning(f"lightmeter: get_config failed: {e}")
		s.save()
	_sampler = None


def stop():
	"""Stop sampling; close the experiment only if create_exp() made it."""
	global _own_exp
	_finish()
	if _own_exp is not None and Experiment.current is _own_exp:
		_own_exp.close()
	_own_exp = None
