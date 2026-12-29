"""Clean the pump tubing from a touch deck, in timed steps. REAL PUMPS.

AI Generated -- written by Claude (Anthropic), 2026-12-29.

Adds clean() on top of scripts/pumps/pump_deck_control.py, which it loads and
does not change. NO CHIP CONNECTED.

	exec(open("scripts/pumps/pump_cleaning.py").read())
	create_exp()      # optional: records each cleaning step
	connect()         # if not connected yet (the deck script's)
	clean()           # choose pumps, air and direction; then the cleaning deck

The deck (actuators/pumps/cleandeck.py): one on/off pad per pump, air included,
START ALL / STOP ALL, a timer, and the steps in CLEAN_STEPS. At 0:00 the pumps
stop, the buzzers tick, and the next step waits for START ALL. Leaving the deck
stops every pump.

With PUMPS_SIMULATED = True before the exec it rehearses on simulated boards.

author: Yatharth Bhasin
date: 29-December-2026
licence: MIT Licence
"""

import threading

from actuators.pumps.cleandeck import CleanRun, open_clean_deck
from actuators.pumps.pool import BuzzerBlink

## ---------------------------------------------------------------- settings
## The steps in order, and the timer each one starts with. Never put bleach
## next to the IPA (they react): keep a water step on both sides of it.
CLEAN_STEPS = ("water", "tween 20", "water", "20% IPA", "water", "air")
CLEAN_TIMER_S = 300

## Load the deck's control script once (connect(), POOL, BOARDS ...), unless
## this namespace already has it -- e.g. the deck is open in this CLI.
if "POOL" not in globals():
	if globals().get("PUMPS_SIMULATED"):
		exec(open("scripts/pumps/pump_deck_test.py").read().replace("\ndeck()\n", "\n"))
	else:
		exec(open("scripts/pumps/pump_deck_control.py").read())


def _clean_choose():
	"""The selection screen, starting from the last cleaning choice, else the
	perfusion one, else what the pool has now. None when it was left."""
	start = (load_selection(BOARDS, STATEDIR, prefix="clean_")
			 or load_selection(BOARDS, STATEDIR)
			 or (dict((k, v) for k, v in POOL.skipped.items() if v),
				 [b.label for b in POOL.air]))
	start_rev = reverse_sets(BOARDS, REVERSE) if REVERSE is not None else board_reverse(BOARDS)
	try:
		return select_pumps(selection_rows(BOARDS), skip=start[0], air=start[1],
							reverse=start_rev, test=test, test_speeds=TEST_SPEEDS,
							test_one=test_one, buzz=BuzzerBlink(BOARDS),
							preview=lambda s, a: preview(BOARDS, s, a),
							title="clean", go_text="CLEAN ▶")
	finally:
		test("stop")                         ## whatever happened on the screen


def _worker_idle(timeout_s=30):
	"""Wait until the deck script's worker has done all that is queued."""
	done = threading.Event()
	_WORK.put((done.set, ()))
	return done.wait(timeout_s)


def _stop_modes(pool):
	"""POWER and PULSE off on the pumps about to be cleaned, or stopping one in the
	cleaning deck would bring its perfusion back. Returns the pumps that failed."""
	bad = []
	for n in pool.numbers():
		for b, local in pool.locate(n):
			ok, st = b.link.call("state", b.pumpset.state)
			st = dict((int(k), v) for k, v in (st or {}).items()).get(local) if ok else None
			if st is None:
				bad.append("{} {}".format(b.label, local))
				continue
			for verb, on in (("POWER", st.get("fast")), ("PULSE", st.get("pulse"))):
				if not on:
					continue
				ok, _ = b.link.call("command", b.pumpset.command,
									"PUMP {} {} OFF".format(local, verb), 0)
				if ok:
					emit("[yellow]{} {}: {} was on -- switched off for cleaning.[/]".format(
							b.label, local, verb))
				else:
					bad.append("{} {}".format(b.label, local))
	return bad


def _log_clean(what, attribs):
	if exp is None:
		return
	exp.log("pump_clean", attribs=dict(attribs, action=what))
	if what in ("step_done", "stop"):
		exp.__save__()


def clean():
	"""Choose pumps, air and direction, then the cleaning deck.

	The pumps chosen here are remembered apart from select()'s; the direction is
	the pump's own and is shared. The perfusion deck keeps its pumps, but a pump
	that was running is switched off and stays off. Leaving stops every pump."""
	if not BOARDS:
		emit("[red]Run connect() first.[/]")
		return None
	got = _clean_choose()
	if got is None:
		emit("[dim]Selection left; nothing changed.[/dim]")
		return None
	save_selection(BOARDS, got["skip"], got["air"], STATEDIR, prefix="clean_")
	pool = PumpPool(BOARDS, air=tuple(got["air"]), skip=got["skip"], beep_ms=BEEP_MS,
					statedir=None)
	if not pool.numbers():
		emit("[red]No pumps chosen.[/]")
		return None
	if not _worker_idle():                   ## the selection's STOP TESTS must be out
		emit("[red]The pumps are still busy (a deep_clean()? stop_clean() ends it) "
			 "-- not cleaning.[/]")
		return None
	set_direction(got["reverse"])
	bad = _stop_modes(pool)
	if bad:
		emit("[red]No answer from {} -- not cleaning. See link().[/]".format(", ".join(bad)))
		return None
	run = CleanRun(pool, reverse=got["reverse"], steps=CLEAN_STEPS,
				   timer_s=CLEAN_TIMER_S, on_event=_log_clean)
	stuck = open_clean_deck(run, banner="SIMULATED" if SIMULATED else "REAL PUMPS")
	if stuck:
		emit("[bold red]{} did not confirm the stop[/] -- panic(), or pull the "
			 "supply.".format(", ".join(stuck)))
	else:
		emit("[green]Cleaning deck closed; its pumps are stopped.[/]")
	return run


emit("[bold]pump_cleaning[/bold] -- NO CHIP CONNECTED. connect() -> clean()")
