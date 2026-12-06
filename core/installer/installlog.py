"""
AI Generated (Claude, Anthropic), 2026-12-06 -- a time-stamped copy of every
install run, for inspecting later.

    from core.installer.installlog import install_log
    with install_log():
        ...                      # everything printed here is also logged

Writes ~/trappyverse/logs/install_<YYYY-MM-DD_HHMMSS>.log. The copy is taken at
the file-descriptor level (1 and 2 are pointed at a pipe that a thread copies
to the terminal and to the file), so the output of child processes -- apt, pip,
uv, the profile setup.sh -- is captured too, not only Python's own prints.
Colour codes are stripped from the file; the terminal is unchanged except that
programs which check for a terminal (pip's progress bars, rich's colours) see a
pipe and print plainly. Password prompts from sudo go to /dev/tty, not to
stdout/stderr, so they are never logged. Nested use (do_all() calls ensure())
writes one log, not two.
"""

import contextlib
import os
import re
import socket
import subprocess
import sys
import threading
import time

LOG_DIR = os.path.join(os.path.expanduser("~"), "trappyverse", "logs")
_ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)")
_active = False


def _header(path):
	try:
		repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
		commit = subprocess.run(["git", "-C", repo, "log", "--oneline", "-1"],
								capture_output=True, text=True, timeout=5).stdout.strip()
	except Exception:
		commit = "?"
	return (f"# trappyscopes install log\n"
			f"# started  {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
			f"# host     {socket.gethostname()}\n"
			f"# python   {sys.executable} ({sys.version.split()[0]})\n"
			f"# commit   {commit}\n"
			f"# command  {' '.join(sys.argv)}\n"
			f"# log      {path}\n\n").encode()


@contextlib.contextmanager
def install_log(name="install"):
	"""Tee stdout and stderr (this process and its children) into a new
	time-stamped file under ~/trappyverse/logs. Yields the log path, or None
	when a log is already being written (nested call) or one cannot be made."""
	global _active
	if _active:
		yield None
		return
	try:
		os.makedirs(LOG_DIR, exist_ok=True)
		path = os.path.join(LOG_DIR, f"{name}_{time.strftime('%Y-%m-%d_%H%M%S')}.log")
		log = open(path, "ab", buffering=0)
	except OSError as e:
		print(f"[install log disabled: {e}]")
		yield None
		return

	sys.stdout.flush()
	sys.stderr.flush()
	saved_out, saved_err = os.dup(1), os.dup(2)
	r, w = os.pipe()
	log.write(_header(path))

	def pump():
		while True:
			try:
				chunk = os.read(r, 65536)
			except OSError:
				break
			if not chunk:
				break
			try:
				os.write(saved_out, chunk)
			except OSError:
				pass
			log.write(_ANSI.sub(b"", chunk).replace(b"\r\n", b"\n").replace(b"\r", b"\n"))

	t = threading.Thread(target=pump, daemon=True, name="install-log")
	t.start()
	os.dup2(w, 1)
	os.dup2(w, 2)
	os.close(w)
	## stdout now goes to a pipe: keep Python's own prints in order with the
	## child processes' output (otherwise they are block-buffered).
	line_buffering = getattr(sys.stdout, "line_buffering", None)
	try:
		sys.stdout.reconfigure(line_buffering=True)
	except Exception:
		pass
	_active = True
	status = "finished"
	try:
		yield path
	except BaseException as e:
		status = f"stopped: {type(e).__name__}: {e}"
		raise
	finally:
		try:
			sys.stdout.flush()
			sys.stderr.flush()
		except Exception:
			pass
		try:
			if line_buffering is not None:
				sys.stdout.reconfigure(line_buffering=line_buffering)
		except Exception:
			pass
		os.dup2(saved_out, 1)     # drops this process's ends of the pipe ...
		os.dup2(saved_err, 2)
		t.join(timeout=10)        # ... so the thread drains and sees EOF
		os.close(r)
		os.close(saved_out)
		os.close(saved_err)
		log.write(f"\n# {status} {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n".encode())
		log.close()
		_active = False
		print(f"Install log saved: {path}")
