"""Several pump Picos driven as one pump set -- the pool behind the deck.

AI Generated -- written by Claude (Anthropic), 2026-12-02.

Each pump Pico runs one of pico_firmware's unified pump circuits (2ch Kitronik,
4ch / 8ch DRV8833, 44e4266 or later) and numbers its own pumps from 1, with the
air pump (a DFR0523) last. The pool lines the boards up in mount order -- the
order of devices: in trappyconfig.yaml -- and numbers their perfusion pumps
1..n across all of them, leaving out any listed in `skip` (a board waiting for a
wiring fix). The air pumps are not numbered: every board has an air port, but
only those named in `air` have a head on them, and AIR commands go to all of
those at once. None named means the air pump runs from mains.

    pool = PumpPool([PumpBoard.probe("pumps8", dev8), PumpBoard.probe("pumps4", dev4)],
                    air=("8ch",), skip={"8ch": (5, 6, 7, 8)})
    pool.command("PUMP 6 POWER ON")      -> "PUMP 2 POWER ON" on the 4ch board
    pool.pump_map()                      -> who is who

The pool has the PumpSet surface (command, state, stop_all, numbers, pool[n])
and the LinkSupervisor surface (call, state, fresh, summary), so PumpDeck and
envelope.push take it for both. Each board keeps its own LinkSupervisor, so a
board that stops answering never blocks the others. Every command also beeps
on the board that took it, in the same round trip.
"""

import datetime
import logging as log
import os
import shelve
import threading

from .supervisor import LinkSupervisor

PUMP_CIRCUITS = ("2ch_peristat_kitroniks_vx_shield",
				 "4ch_drv8833_pumpctrl",
				 "8ch_drv8833_pumpctrl")
BEEP_MS = 35
STATEDIR = os.path.join(os.path.expanduser("~"), "trappyverse", "state")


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
	"""One pump Pico: its numbering, routing, air port and its own link."""

	def __init__(self, device, rig, numbers, routes=None, air=None, pumpset=None,
				 circuit=None, uid=None, link=None):
		self.device = str(device)
		self.rig = str(rig)
		self.label = self.rig                ## the pool renames on a clash
		self.circuit = circuit
		self.uid = str(uid or device)
		self.numbers = sorted(int(n) for n in numbers)   ## perfusion, aliases included
		self.routes = dict((int(a), int(b)) for a, b in (routes or {}).items())
		self.air = None if air is None else int(air)
		self.pumpset = pumpset
		self.link = link if link is not None else LinkSupervisor(pumpset, name=self.device)

	def target(self, local):
		return self.routes.get(local, local)

	def name(self, local):
		"""The firmware's module-level name: pump3_4ch, airpump_8ch."""
		if local == self.air:
			return "airpump_{}".format(self.rig)
		return "pump{}_{}".format(local, self.rig)

	@classmethod
	def probe(cls, name, device, circuits=PUMP_CIRCUITS):
		"""Read one Pico. None if it has no pumps right now; FirmwareTooOld if
		its pumps lack the unified pump API.

		A pump board is any board with a `pumpset` -- whatever its circuit id.
		2026-12-03: the probe used to accept only PUMP_CIRCUITS (dropping any
		other board silently), and called a board whose circuit had not run
		"too old". `circuits` is kept for callers; it no longer gates.
		AI Generated (Claude)."""
		from .remote import RemotePumpSet
		head = device('{"circuit": getattr(globals().get("board"), "circuit_id", None), '
					  '"rig": globals().get("RIG"), "api": "set_reverse" in globals(), '
					  '"pumps": "pumpset" in globals()}')
		if not isinstance(head, dict) or not head.get("pumps"):
			return None
		if not head.get("api"):
			raise FirmwareTooOld("{} runs {} without the unified pump API -- sync "
								 "pico_firmware (44e4266 or later) to it".format(
									 name, head.get("circuit")))
		info = device('{"uid": getattr(globals().get("Handshake"), "uuid", None), '
					  '"routes": routes(), '
					  '"names": dict((n, p.name) for n, p in pumpset.pumps.items())}')
		names = dict((int(k), str(v)) for k, v in info["names"].items())
		air = [n for n, nm in names.items() if nm.startswith("airpump")]
		air = air[0] if air else None
		rig = head.get("rig") or _rig_of(names) or str(name)
		return cls(name, rig, [n for n in names if n != air],
				   routes=info.get("routes"), air=air,
				   pumpset=RemotePumpSet(numbers=sorted(names), device=device),
				   circuit=head.get("circuit"), uid=info.get("uid"))


def _rig_of(names):
	"""'2ch' from pump names like pump1_2ch / airpump_2ch; None for bare names."""
	for nm in names.values():
		if "_" in nm:
			return nm.split("_", 1)[1]
	return None


def is_pump_circuit(circuit_id):
	"""A circuit id that builds pumps: one of PUMP_CIRCUITS, or any id naming a
	pump or peristaltic circuit. Used before running a board's main.py."""
	cid = str(circuit_id or "").lower()
	return bool(cid) and (cid in PUMP_CIRCUITS or "pump" in cid or "peristat" in cid)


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
		rigs = [b.rig for b in self.boards]
		for b in self.boards:
			b.label = b.device if rigs.count(b.rig) > 1 else b.rig

		## Numbering: skipped pumps take no number. A shared bridge is skipped
		## whole when any of its heads is.
		self._map, self._routes, self.skipped = {}, {}, {}
		n = 0
		for b in self.boards:
			gone = set(int(x) for x in _pick(b, skip))
			gone |= set(h for h in b.numbers if b.target(h) in set(b.target(g) for g in gone))
			self.skipped[b.label] = sorted(gone)
			g_of = {}
			for local in b.numbers:
				if local not in gone:
					n += 1
					g_of[local] = n
					self._map[n] = (b, local)
			for a, t in b.routes.items():
				if a in g_of and t in g_of:
					self._routes[g_of[a]] = g_of[t]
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
		return dict(self._routes)

	def roles(self):
		return {self.AIR: "aeration"} if self.air else {}

	def tags(self):
		out = dict((g, b.label) for g, (b, _) in self._map.items())
		if self.air:
			out[self.AIR] = "+".join(b.label for b in self.air)
		return out

	def uid(self, board, local):
		return "{}_{}".format(board.name(local), board.uid)

	def pump_map(self):
		"""[{pump, board, device, local, uid}] -- YAML-safe, for the record."""
		rows = [{"pump": g, "board": b.label, "device": b.device, "local": l,
				 "uid": self.uid(b, l)} for g, (b, l) in sorted(self._map.items())]
		for b in self.boards:
			if b.air is not None:
				rows.append({"pump": "air" if b in self.air else "unused",
							 "board": b.label, "device": b.device, "local": b.air,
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
		"""Every pump on every board -- skipped and unused air ports too."""
		ok = True
		for b in self.boards:
			done, _ = b.link.call("stop_all", b.pumpset.stop_all, self.beep_ms)
			ok = ok and done
		return ok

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

	## ------------------------------------------------------------ direction
	def set_direction(self, reverse):
		"""reverse: {rig or device: "all" | [local numbers, "air"]}.

		set_reverse() only where the board differs -- it stops the pump. Writes
		every pump's shelf. Returns {(board label, local target): reversed}.
		"""
		with self._lock:
			report = {}
			for b in self.boards:
				want = _reversed(b, reverse)
				now = {}
				for t in sorted(set(b.target(n) for n in b.numbers)) + (
						[b.air] if b.air is not None else []):
					ok, cur = b.link.call("is_reversed", b.pumpset.is_reversed, t)
					if ok and bool(cur) != (t in want):
						ok, cur = b.link.call("set_reverse", b.pumpset.set_reverse,
											  t, t in want)
					now[t] = bool(cur) if ok else None
					report[(b.label, t)] = now[t]
				self._shelve(b, now)
			return report

	def _shelve(self, board, now):
		"""Each pump's own shelf, keyed by its uid; created if it is missing."""
		if not self.statedir:
			return
		g_of = dict(((bb, l), g) for g, (bb, l) in self._map.items())
		stamp = datetime.datetime.now().isoformat(timespec="seconds")
		try:
			os.makedirs(self.statedir, exist_ok=True)
		except OSError as err:
			log.warning("pump shelves: %s", err)
			return
		for local in board.numbers + ([board.air] if board.air is not None else []):
			uid = self.uid(board, local)
			if local == board.air:
				number = "air" if board in self.air else "unused"
			else:
				number = g_of.get((board, local), "skipped")
			try:
				with shelve.open(os.path.join(self.statedir, uid)) as s:
					s.update({"name": uid, "kind": "pump", "pump": board.name(local),
							  "pico_uid": board.uid, "rig": board.rig,
							  "device": board.device, "circuit": board.circuit,
							  "local": local, "number": number,
							  "reversed": now.get(board.target(local)),
							  "updated": stamp})
			except Exception as err:
				log.warning("pump shelf %s: %s", uid, err)


def _reversed(board, reverse):
	"""Local targets a REVERSE spec turns round on this board; its air port too
	when the spec lists "air"."""
	spec = _pick(board, reverse)
	if spec == "all":
		return set(board.target(n) for n in board.numbers)
	want = set(board.target(int(x)) for x in spec if str(x) != "air")
	if "air" in [str(x) for x in spec] and board.air is not None:
		want.add(board.air)
	return want


## ===================================================================== selection
def reverse_sets(boards, reverse):
	"""{board label: [local targets reversed]} for a REVERSE spec. What the
	selection screen starts from, and the shape it hands back -- which
	PumpPool.set_direction() takes as it is. AI Generated (Claude), 2026-12-03."""
	return dict((b.label, sorted(_reversed(b, reverse))) for b in boards)


def selection_rows(boards):
	"""Rows for pumpdeck.select_pumps(): one per board, a pad per channel."""
	rows = []
	for b in boards:
		cols = {}
		for n in b.numbers:
			cols.setdefault(b.target(n), []).append(n)
		rows.append({"label": b.label,
					 "cols": [(t, "+".join(map(str, sorted(h)))) for t, h in sorted(cols.items())],
					 "air": b.air is not None})
	return rows


def preview(boards, skip, air):
	"""'P1-P4 = 8ch 1-4 · P5-P8 = 4ch 1-4 · AIR -> 4ch' for a would-be pool."""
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


def save_selection(boards, skip, air, statedir=STATEDIR):
	"""Remember the choice on each pump's own shelf (created if missing)."""
	if not statedir:
		return
	os.makedirs(statedir, exist_ok=True)
	for b in boards:
		gone = set(skip.get(b.label, ()))
		for local in b.numbers + ([b.air] if b.air is not None else []):
			uid = "{}_{}".format(b.name(local), b.uid)
			try:
				with shelve.open(os.path.join(statedir, uid)) as s:
					s["name"] = uid
					if local == b.air:
						s["air_head"] = b.label in air
					else:
						s["selected"] = b.target(local) not in gone
			except Exception as err:
				log.warning("pump shelf %s: %s", uid, err)


def load_selection(boards, statedir=STATEDIR):
	"""(skip, air) remembered on the shelves, or None if nothing was saved."""
	if not statedir:
		return None
	skip, air, seen = {}, [], False
	for b in boards:
		for local in b.numbers + ([b.air] if b.air is not None else []):
			path = os.path.join(statedir, "{}_{}".format(b.name(local), b.uid))
			try:
				with shelve.open(path, flag="r") as s:
					if local == b.air and "air_head" in s:
						seen = True
						if s["air_head"]:
							air.append(b.label)
					elif "selected" in s:
						seen = True
						if not s["selected"]:
							skip.setdefault(b.label, set()).add(b.target(local))
			except Exception:
				continue
	return (dict((k, sorted(v)) for k, v in skip.items()), air) if seen else None
