"""Several pump Picos driven as one pump set -- the pool behind the deck.

AI Generated -- written by Claude (Anthropic), 2026-12-02; reworked 2026-12-09
for pico_firmware's pump tables (pumprig, 76b6ea8): no channel aliasing, the
direction is pump state on the board, every board describes itself through
pumpset.info(), and each pump has its own shelf, keyed by its name.

Each pump Pico numbers its own pumps from 1, with the air pump (a DFR0523)
last. The pool lines the boards up in mount order -- the order of devices: in
trappyconfig.yaml -- and numbers their perfusion pumps 1..n across all of them,
leaving out any listed in `skip` (the select() screen's choice). The air pumps
are not numbered: every board has an air port, but only those named in `air`
have a head on them, and AIR commands go to all of those at once. None named
means the air pump runs from mains.

    pool = PumpPool([PumpBoard.probe("pumps8", dev8), PumpBoard.probe("pumps2", dev2)],
                    air=("8ch",), skip={"8ch": (5, 6)})
    pool.command("PUMP 7 POWER ON")      -> "PUMP 1 POWER ON" on the 2ch board
    pool.pump_map()                      -> who is who

The pool has the PumpSet surface (command, state, stop_all, numbers, pool[n])
and the LinkSupervisor surface (call, state, fresh, summary), so PumpDeck and
envelope.push take it for both. Each board keeps its own LinkSupervisor, so a
board that stops answering never blocks the others. Every command also beeps
on the board that took it, in the same round trip.

SHELVES -- one per pump, named after the pump (pump3_8ch, airpump_2ch; the
firmware's RIG makes the names unique), in hive.physical.shelf_dir(), the same
file the pump's tree proxy opens as its params. It holds what the board does
not: device, circuit, uid, head, driver, the safe range, selection,
direction, and the calibration history (actuators/pumps/calibration.py).
"""

import datetime
import logging as log
import os
import shelve
import threading
import time

from . import calibration as cal
from .supervisor import LinkSupervisor

PUMP_CIRCUITS = ("2ch_peristat_kitroniks_vx_shield",
				 "4ch_drv8833_pumpctrl",
				 "8ch_drv8833_pumpctrl")
BEEP_MS = 35
TEST_STAGGER_S = 0.15        ## between test starts: no four heads starting at once
SAFE = (0.03, 0.20)          ## a perfusion head's safe range until its shelf says otherwise
AIR_SAFE = (0.45, 1.0)       ## the DFR0523's working band (torque floor near 0.5)


def _default_statedir():
	try:
		from hive.physical import shelf_dir
		return shelf_dir()
	except Exception:
		return os.path.join(os.path.expanduser("~"), "trappyverse", "state")


STATEDIR = _default_statedir()


class FirmwareTooOld(RuntimeError):
	pass


def _pick(board, table, default=()):
	"""A {device or rig: value} entry for this board; the device name wins."""
	table = table or {}
	for key in (board.device, board.label, board.rig):
		if key in table:
			return table[key]
	return default


class PumpBoard:
	"""One pump Pico: its numbering, air port, pump descriptions and its own link."""

	def __init__(self, device, rig, numbers, air=None, pumpset=None,
				 circuit=None, uid=None, link=None, info=None, node=None):
		self.device = str(device)
		self.rig = str(rig)
		self.label = self.rig                ## the pool renames on a clash
		self.circuit = circuit
		self.uid = str(uid or device)
		self.numbers = sorted(int(n) for n in numbers)   ## perfusion pumps
		self.air = None if air is None else int(air)
		self.pumpset = pumpset
		self.info = dict((int(k), dict(v)) for k, v in (info or {}).items())
		self.node = node                     ## scope.tree[device], when mounted
		self.link = link if link is not None else LinkSupervisor(pumpset, name=self.device)

	def locals(self):
		"""Every pump on the board, the air port included."""
		return self.numbers + ([self.air] if self.air is not None else [])

	def name(self, local):
		"""The firmware's module-level name: pump3_4ch, airpump_8ch."""
		got = self.info.get(local, {}).get("name")
		if got:
			return got
		if local == self.air:
			return "airpump_{}".format(self.rig)
		return "pump{}_{}".format(local, self.rig)

	def head(self, local):
		return self.info.get(local, {}).get("head", "unknown")

	def proxy(self, local):
		"""The pump's tree proxy (scope.tree[device][name]), or None."""
		if not isinstance(self.node, dict):
			return None
		return self.node.get(self.name(local))

	@classmethod
	def from_info(cls, name, info, pumpset, node=None):
		"""A board from a pumpset.info() answer."""
		pumps = dict((int(k), dict(v)) for k, v in (info.get("pumps") or {}).items())
		air = [n for n, p in pumps.items() if p.get("role") == "air"
			   or str(p.get("name", "")).startswith("airpump")]
		air = air[0] if air else None
		rig = info.get("rig") or _rig_of(dict((n, p.get("name", "")) for n, p in pumps.items())) \
			or str(name)
		return cls(name, rig, [n for n in pumps if n != air], air=air, pumpset=pumpset,
				   circuit=info.get("circuit"), uid=info.get("uid"), info=pumps, node=node)

	@classmethod
	def probe(cls, name, device, node=None, circuits=PUMP_CIRCUITS):
		"""Read one Pico. None if it has no pumps right now; FirmwareTooOld if
		its pumpset predates pumpset.info() (pico_firmware 76b6ea8).

		A pump board is any board with a `pumpset` -- whatever its circuit id.
		`circuits` is kept for callers; it does not gate."""
		from .remote import RemotePumpSet
		head = device('{"pumps": "pumpset" in globals(), '
					  '"info": hasattr(globals().get("pumpset"), "info"), '
					  '"circuit": getattr(globals().get("board"), "circuit_id", None)}')
		if not isinstance(head, dict) or not head.get("pumps"):
			return None
		if not head.get("info"):
			raise FirmwareTooOld("{} runs {} with a pumpset older than pumpset.info() -- "
								 "sync pico_firmware (76b6ea8 or later) to it".format(
									 name, head.get("circuit")))
		remote = RemotePumpSet(device=device)
		info = remote.info()
		board = cls.from_info(name, info, remote, node=node)
		remote._numbers = board.locals()
		return board


def _rig_of(names):
	"""'2ch' from pump names like pump1_2ch / airpump_2ch; None for bare names."""
	for nm in names.values():
		if "_" in str(nm):
			return str(nm).split("_", 1)[1]
	return None


def is_pump_circuit(circuit_id):
	"""A circuit id that builds pumps: one of PUMP_CIRCUITS, or any id naming a
	pump or peristaltic circuit. Used before running a board's main.py."""
	cid = str(circuit_id or "").lower()
	return bool(cid) and (cid in PUMP_CIRCUITS or "pump" in cid or "peristat" in cid)


## ===================================================================== shelves
_OPEN = {}                   ## path -> open Shelf, one handle per file per process
_OPEN_LOCK = threading.Lock()


def shelf_key(board, local, boards=()):
	"""The pump's shelf name: its own name, plus the device when two boards
	of the same rig are mounted (their pump names would collide)."""
	same = [b for b in boards if b.rig == board.rig]
	name = board.name(local)
	return name if len(same) <= 1 else "{}__{}".format(name, board.device)


def board_shelf(board, local, statedir=STATEDIR, boards=()):
	"""The open shelf for one pump (a dict-like that persists), or None.

	The pump's tree proxy opens the same file as its params; when the pool
	uses the default folder it shares that handle instead of opening a second
	one (gdbm refuses a second writer)."""
	if not statedir:
		return None
	key = shelf_key(board, local, boards)
	proxy = board.proxy(local)
	if (proxy is not None and key == board.name(local) and statedir == STATEDIR
			and not getattr(proxy, "shelf_blocked", False)):
		try:
			if proxy.params is None:
				from hive.physical import PhysicalObject
				proxy.params = PhysicalObject(key, persistent=True)
			return proxy.params.attribs
		except Exception as err:
			log.debug("pump shelf %s via its proxy: %s", key, err)
	path = os.path.join(statedir, key)
	with _OPEN_LOCK:
		got = _OPEN.get(path)
		if got is None:
			try:
				os.makedirs(statedir, exist_ok=True)
				got = _OPEN[path] = shelve.open(path)
			except Exception as err:
				log.warning("pump shelf %s: %s", key, err)
				return None
		return got


def _sync(shelf):
	try:
		shelf.sync()
	except Exception:
		pass


def close_shelves():
	"""Close the shelves this process opened itself (not the proxies' ones)."""
	with _OPEN_LOCK:
		for s in _OPEN.values():
			try:
				s.close()
			except Exception:
				pass
		_OPEN.clear()


def describe(board, local, statedir=STATEDIR, boards=(), **extra):
	"""Write who the pump is onto its shelf. A different head than last time
	marks the old calibration stale (calibration.latest() skips it)."""
	s = board_shelf(board, local, statedir, boards)
	if s is None:
		return None
	head = board.head(local)
	if s.get("head") not in (None, head):
		log.warning("%s: head changed %s -> %s -- calibrate it again",
					board.name(local), s.get("head"), head)
		s["head_changed"] = datetime.datetime.now().isoformat(timespec="seconds")
	p = board.info.get(local, {})
	s.update({"name": board.name(local), "kind": "pump", "device": board.device,
			  "circuit": board.circuit, "pico_uid": board.uid, "rig": board.rig,
			  "local": local, "head": head, "driver": p.get("driver"),
			  "role": "air" if local == board.air else "pump",
			  "updated": datetime.datetime.now().isoformat(timespec="seconds")})
	if "safe" not in s:
		s["safe"] = AIR_SAFE if local == board.air else SAFE
	s.update(extra)
	_sync(s)
	return s


## ===================================================================== the pool
class _PoolPump:
	"""pool[n]: one pump's methods through its board's supervisor -- to every
	selected air port for AIR. Raises if a board refused, so pool.call() and
	envelope.push() count it as not taken."""

	def __init__(self, pool, n):
		self._pool, self._n = pool, n

	def __getattr__(self, method):
		if method.startswith("_"):
			raise AttributeError(method)

		def run(*args):
			first, failed = None, []
			for b, local in self._pool.locate(self._n):
				ok, out = b.link.call("pump{}.{}".format(local, method),
									  getattr(b.pumpset[local], method), *args)
				if not ok:
					failed.append(b.label)
				elif first is None:
					first = out
			if failed:
				raise RuntimeError("{} not taken by {}".format(method, ", ".join(failed)))
			return first
		return run


class PumpPool:
	"""The boards as one pump set, numbered 1..n in mount order."""

	def __init__(self, boards, air=(), skip=None, beep_ms=BEEP_MS, statedir=STATEDIR):
		self.boards = list(boards)
		self.beep_ms = int(beep_ms or 0)
		self.statedir = statedir
		self._lock = threading.Lock()
		self.test_abort = threading.Event()  ## set by a STOP while test_all starts pumps
		rigs = [b.rig for b in self.boards]
		for b in self.boards:
			b.label = b.device if rigs.count(b.rig) > 1 else b.rig

		self._map, self.skipped = {}, {}
		n = 0
		for b in self.boards:
			gone = set(int(x) for x in _pick(b, skip))
			self.skipped[b.label] = sorted(gone)
			for local in b.numbers:
				if local not in gone:
					n += 1
					self._map[n] = (b, local)
		self.n = n
		self.AIR = n + 1                     ## the AIR column's number; never on the wire
		self.air = []
		self.set_air(*air)

	## ------------------------------------------------------------ the map
	def set_air(self, *keys):
		"""Boards whose air port has a head; AIR goes to all of them. () = mains.
		Returns the keys that matched no board."""
		keys = set(str(k) for k in keys)
		self.air = [b for b in self.boards if b.air is not None
					and (b.device in keys or b.rig in keys or b.label in keys)]
		known = set()
		for b in self.boards:
			known |= {b.device, b.rig, b.label}
		return sorted(keys - known)

	def locate(self, n):
		"""[(board, local)] behind pool number n."""
		n = int(n)
		if n == self.AIR:
			return [(b, b.air) for b in self.air]
		hit = self._map.get(n)
		return [hit] if hit else []

	def numbers(self):
		return sorted(self._map) + ([self.AIR] if self.air else [])

	def routes(self):
		"""No channel shares a bridge any more (9 Dec 2026). Kept for the deck."""
		return {}

	def roles(self):
		return {self.AIR: "aeration"} if self.air else {}

	def tags(self):
		"""Second header line per column: board · local number."""
		out = dict((g, "{}·{}".format(b.label, l)) for g, (b, l) in self._map.items())
		if self.air:
			out[self.AIR] = "+".join(b.label for b in self.air)
		return out

	def uid(self, board, local):
		return "{}_{}".format(board.name(local), board.uid)

	def pump_map(self):
		"""[{pump, board, device, local, name, head, uid}] -- YAML-safe."""
		rows = [{"pump": g, "board": b.label, "device": b.device, "local": l,
				 "name": b.name(l), "head": b.head(l), "uid": self.uid(b, l)}
				for g, (b, l) in sorted(self._map.items())]
		for b in self.boards:
			if b.air is not None:
				rows.append({"pump": "air" if b in self.air else "unused",
							 "board": b.label, "device": b.device, "local": b.air,
							 "name": b.name(b.air), "head": b.head(b.air),
							 "uid": self.uid(b, b.air)})
		return rows

	## ------------------------------------------------------------ PumpSet surface
	def __getitem__(self, n):
		return _PoolPump(self, n)

	def get(self, n):
		return self[n] if n in self.numbers() else None

	def command(self, line):
		"""One wire line in pool numbers, sent to the board(s) behind it."""
		parts = str(line).split()
		if len(parts) != 4 or parts[0].upper() != "PUMP":
			raise ValueError("not a pump line: {!r}".format(line))
		where = self.locate(parts[1])
		if not where:
			raise KeyError("no pump {} in the pool".format(parts[1]))
		first, failed = None, []
		for b, local in where:
			ok, st = b.link.call("command", b.pumpset.command,
								 " ".join(["PUMP", str(local)] + parts[2:]), self.beep_ms)
			if not ok:
				failed.append(b.label)
			elif first is None:
				first = st
		if failed:
			raise RuntimeError("{} not taken by {}".format(line, ", ".join(failed)))
		return first

	def commands(self, lines):
		return [self.command(ln) for ln in (lines or [])]

	def stop_all(self):
		"""Every pump on every board -- skipped, unused air ports and test runs too."""
		ok = True
		for b in self.boards:
			done, _ = b.link.call("stop_all", b.pumpset.stop_all, self.beep_ms)
			ok = ok and done
		return ok

	def beep(self, ms=None):
		"""Every board's buzzer once."""
		return [b.link.call("beep", b.pumpset.beep, int(ms or self.beep_ms or 35))[0]
				for b in self.boards]

	## ------------------------------------------------------------ supervisor surface
	def call(self, what, fn, *args, **kw):
		try:
			return True, fn(*args, **kw)
		except Exception as err:
			log.warning("pool %s failed: %s", what, err)
			return False, None

	def state(self, max_age_s=None):
		out = {}
		for b in self.boards:
			st = b.link.state(max_age_s) or {}
			st = dict((int(k), v) for k, v in st.items())
			for g, (bb, local) in self._map.items():
				if bb is b and local in st:
					out[g] = st[local]
			if self.air and b is self.air[0] and b.air in st:
				out[self.AIR] = st[b.air]
		return out

	def board_states(self):
		"""{(label, local): state} for every pump on every board, unselected too."""
		out = {}
		for b in self.boards:
			for local, st in (b.link.state() or {}).items():
				out[(b.label, int(local))] = st
		return out

	def age(self):
		return min([b.link.age() for b in self.boards] or [float("inf")])

	def fresh(self, max_age_s=3.0):
		"""Any board fresh: the deck keeps drawing the live ones; summary() names
		the stale one."""
		return any(b.link.fresh(max_age_s) for b in self.boards)

	def summary(self):
		bad = ["{}: {}".format(b.label, b.link.summary()) for b in self.boards
			   if not b.link.summary().startswith("link ok") or not b.link.fresh(3.0)]
		if bad:
			return " · ".join(bad)
		return "{} board{} ok".format(len(self.boards), "s" if len(self.boards) != 1 else "")

	def health(self):
		return {"repair_thread": all(b.link.alive() for b in self.boards),
				"boards": dict((b.label, b.link.health()) for b in self.boards)}

	def incidents(self, n=None):
		out = []
		for b in self.boards:
			for inc in b.link.incidents():
				inc = dict(inc)
				inc["where"] = "{} {}".format(b.label, inc.get("where", ""))
				out.append(inc)
		out.sort(key=lambda i: i.get("t", 0))
		return out if n is None else out[-n:]

	def start(self):
		for b in self.boards:
			b.link.start()
		return self

	def stop(self):
		for b in self.boards:
			b.link.stop()

	def resume(self):
		return all([b.link.resume() for b in self.boards])

	## ------------------------------------------------------------ test runs
	def test_all(self, speed, direction=+1, stagger_s=TEST_STAGGER_S):
		"""Test-run EVERY mounted pump -- skipped and air ports included -- at
		`speed` in `direction` (+1 / -1), started one after another so the
		supply never sees every head start at once. Never saved on the board.
		test_abort.set() (a STOP) ends the start sequence early; whoever
		queues the next test clears it. Returns the (label, local) pairs that
		did not take it."""
		failed = []
		first = True
		for b in self.boards:
			for local in b.locals():
				if not first and stagger_s:
					time.sleep(stagger_s)
				first = False
				if self.test_abort.is_set():  ## a STOP came in: start nothing more
					return failed
				ok, _ = b.link.call("run_test", b.pumpset.run_test, local, speed, direction)
				if not ok:
					failed.append((b.label, local))
		return failed

	def stop_test(self):
		failed = []
		for b in self.boards:
			ok, _ = b.link.call("stop_test", b.pumpset.stop_test, None)
			if not ok:
				failed.append(b.label)
		return failed

	## ------------------------------------------------------------ direction
	def set_direction(self, reverse):
		"""reverse: {rig, device or label: "all" | [local numbers, "air"]}.

		Turns round only where the board differs (that stops the pump), and
		writes the direction on every pump's shelf. The board keeps it across
		a power cycle. Returns {(board label, local): reversed or None}.
		"""
		with self._lock:
			report = {}
			for b in self.boards:
				want = _reversed(b, reverse)
				ok, states = b.link.call("state", b.pumpset.state)
				states = dict((int(k), v) for k, v in (states or {}).items()) if ok else {}
				for local in b.locals():
					d = -1 if local in want else +1
					cur = (states.get(local) or {}).get("dir")
					if cur is None or int(cur) != d:
						done, cur = b.link.call("set_direction", b.pumpset.set_direction,
												local, d)
						cur = cur if done else None
					report[(b.label, local)] = None if cur is None else int(cur) < 0
					self.shelve(b, local, reversed=report[(b.label, local)])
			return report

	## ------------------------------------------------------------ shelves
	def shelf(self, board, local):
		return board_shelf(board, local, self.statedir, self.boards)

	def shelve(self, board, local, **fields):
		"""Describe the pump on its shelf, plus `fields`."""
		if not self.statedir:
			return None
		number = "skipped"
		for g, (bb, l) in self._map.items():
			if bb is board and l == local:
				number = g
		if local == board.air:
			number = "air" if board in self.air else "unused"
		return describe(board, local, self.statedir, self.boards, number=number, **fields)

	def describe_all(self):
		for b in self.boards:
			for local in b.locals():
				self.shelve(b, local)

	def safe(self, board, local):
		s = self.shelf(board, local)
		default = AIR_SAFE if local == board.air else SAFE
		try:
			return tuple(s.get("safe", default)) if s is not None else default
		except Exception:
			return default

	def set_safe(self, board, local, low, high):
		"""Change a pump's safe range on its shelf (the board gets it at the
		next push of bands)."""
		s = self.shelf(board, local)
		if s is None:
			return None
		lo, hi = sorted((float(low), float(high)))
		s["safe"] = (lo, hi)
		_sync(s)
		return s["safe"]

	def calibration(self, board, local):
		return cal.latest(self.shelf(board, local), board.head(local))

	def fits(self):
		"""{pool number: (slope, intercept)} for every calibrated pump in use."""
		out = {}
		for g, (b, l) in self._map.items():
			rec = self.calibration(b, l)
			if rec and rec.get("fit"):
				out[g] = tuple(rec["fit"])
		return out

	def bands(self):
		"""{pool number: {"band": (lo, hi), "calibrated": bool}} plus the
		common flow range under key "flow" (None when the pumps in use share
		no calibrated range).

		Calibrated pumps get the speeds for the common flow range of all
		calibrated pumps in the pool, so the same % gives the same mL/min.
		Everything else keeps its safe range."""
		fits, out = {}, {}
		for g, (b, l) in self._map.items():
			safe = self.safe(b, l)
			rec = self.calibration(b, l)
			out[g] = {"band": safe, "calibrated": False}
			if rec and rec.get("fit"):
				fits[g] = (tuple(rec["fit"]), safe)
		common = cal.common_range(fits) if fits else None
		if fits and common is None:
			log.warning("calibrated pumps %s share no flow range inside their safe "
						"ranges -- using the safe ranges", sorted(fits))
		for g, band in cal.bands(fits, common).items():
			out[g] = {"band": band, "calibrated": True}
		if self.air:
			b = self.air[0]
			out[self.AIR] = {"band": self.safe(b, b.air), "calibrated": False}
		out["flow"] = common
		return out


def _reversed(board, reverse):
	"""Local numbers a REVERSE spec turns round on this board; its air port too
	when the spec lists "air"."""
	spec = _pick(board, reverse)
	if spec == "all":
		return set(board.numbers)
	want = set(int(x) for x in spec if str(x) != "air")
	if "air" in [str(x) for x in spec] and board.air is not None:
		want.add(board.air)
	return want


## ===================================================================== buzzer
class BuzzerBlink:
	"""Boards' buzzers beeping on and off until told to stop: a wiring check.
	AI Generated (Claude, Anthropic), 2026-12-29.

		buzz = BuzzerBlink(boards)
		buzz.toggle("8ch");  buzz.status("8ch")   ## "on", "off", or what is wrong
		buzz.stop()

	One thread per blinking board; each beep is one short call on its link."""

	def __init__(self, boards, on_ms=150, off_s=0.35):
		self.boards = dict((b.label, b) for b in boards)
		self.on_ms, self.off_s = int(on_ms), off_s
		self._halts = {}
		self._said = {}

	def toggle(self, label):
		if self.is_on(label):
			self._halts.pop(label).set()
			return False
		halt = self._halts[label] = threading.Event()
		self._said[label] = "on"
		threading.Thread(target=self._run, args=(self.boards[label], halt),
						 name="buzzer-" + label, daemon=True).start()
		return True

	def is_on(self, label):
		return label in self._halts

	def status(self, label):
		return self._said.get(label, "on") if self.is_on(label) else "off"

	def stop(self):
		for label in list(self._halts):
			self._halts.pop(label).set()

	def _run(self, b, halt):
		while not halt.is_set():
			ok, beeped = b.link.call("beep", b.pumpset.beep, self.on_ms)
			self._said[b.label] = ("no answer" if not ok else
								   "on" if beeped else "no buzzer")
			halt.wait(self.off_s)


## ===================================================================== selection
def reverse_sets(boards, reverse):
	"""{board label: [local numbers reversed]} for a REVERSE spec. What the
	selection screen starts from, and the shape it hands back -- which
	PumpPool.set_direction() takes as it is."""
	return dict((b.label, sorted(_reversed(b, reverse))) for b in boards)


def board_reverse(boards):
	"""{board label: [local numbers reversed]} as the boards report it now --
	the direction survives on the board, so this is the starting point."""
	out = {}
	for b in boards:
		ok, st = b.link.call("state", b.pumpset.state)
		st = dict((int(k), v) for k, v in (st or {}).items()) if ok else {}
		out[b.label] = sorted(l for l, s in st.items() if int((s or {}).get("dir", 1)) < 0
							  and l in b.numbers)
	return out


def selection_rows(boards):
	"""Rows for pumpdeck.select_pumps(): one per board, a pad per pump."""
	return [{"label": b.label, "cols": [(n, str(n)) for n in b.numbers],
			 "air": b.air is not None} for b in boards]


def preview(boards, skip, air):
	"""'P1-P4 = 8ch 1-4 · P5-P6 = 2ch 1-2 · AIR -> 8ch' for a would-be pool."""
	pool = PumpPool(boards, air=tuple(air), skip=skip, statedir=None)
	parts, run = [], []
	for g, (b, l) in sorted(pool._map.items()):
		if run and run[-1][1] is b and run[-1][2] == l - 1 and run[-1][0] == g - 1:
			run[-1] = (g, b, l, run[-1][3], run[-1][4])
		else:
			run.append((g, b, l, g, l))
	for g, b, l, g0, l0 in run:
		parts.append("P{} = {} {}".format(g0, b.label, l0) if g == g0 else
					 "P{}-P{} = {} {}-{}".format(g0, g, b.label, l0, l))
	parts.append("AIR -> " + "+".join(b.label for b in pool.air) if pool.air else "AIR: mains")
	return " · ".join(parts) if pool._map else "no pumps"


def save_selection(boards, skip, air, statedir=STATEDIR, prefix=""):
	"""Remember the choice on each pump's own shelf. prefix="clean_" keeps the
	cleaning deck's choice apart from the perfusion one."""
	if not statedir:
		return
	for b in boards:
		gone = set(skip.get(b.label, ()))
		for local in b.locals():
			s = board_shelf(b, local, statedir, boards)
			if s is None:
				continue
			if local == b.air:
				s[prefix + "air_head"] = b.label in air
			else:
				s[prefix + "selected"] = local not in gone
			_sync(s)


def load_selection(boards, statedir=STATEDIR, prefix=""):
	"""(skip, air) remembered on the shelves, or None if nothing was saved."""
	if not statedir:
		return None
	skip, air, seen = {}, [], False
	for b in boards:
		for local in b.locals():
			s = board_shelf(b, local, statedir, boards)
			if s is None:
				continue
			try:
				if local == b.air and prefix + "air_head" in s:
					seen = True
					if s[prefix + "air_head"]:
						air.append(b.label)
				elif local != b.air and prefix + "selected" in s:
					seen = True
					if not s[prefix + "selected"]:
						skip.setdefault(b.label, set()).add(local)
			except Exception:
				continue
	return (dict((k, sorted(v)) for k, v in skip.items()), air) if seen else None
