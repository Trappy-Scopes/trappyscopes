"""
An implementation of the FIM image browser for the terminal
"""

import subprocess
import sys
from collections.abc import Iterable

def fim(filenames):
	"""Show images in the terminal. Close with q or Ctrl+C.

	fim has no handler for Ctrl+C: the signal kills it before it can give the console back, which
	stays in graphics mode without echo. So while fim runs, the terminal does not turn Ctrl+C into a
	signal; fim gets it as a key, bound to its own quit. AI generated (Claude), 2026-12."""
	if isinstance(filenames, str) or not isinstance(filenames, Iterable):
		filenames = [filenames]
	filenames = [str(filename) for filename in filenames]
	if not filenames:
		print("fim: no images to show.")
		return

	saved = None
	try:
		import termios
		saved = termios.tcgetattr(sys.stdin)
		quiet = termios.tcgetattr(sys.stdin)
		quiet[3] &= ~termios.ISIG
		termios.tcsetattr(sys.stdin, termios.TCSADRAIN, quiet)
	except Exception:
		pass          ## no terminal (e.g. a notebook): nothing to set

	process = None
	try:
		process = subprocess.Popen(["fim", "-a", "-c", 'bind "C-c" "quit";', *filenames])
		process.wait()
	except FileNotFoundError:
		print("fim is not installed: sudo apt install fim")
	except KeyboardInterrupt:          ## an interrupt from elsewhere, e.g. kill -INT
		pass
	finally:
		if process is not None and process.poll() is None:
			process.terminate()
			try:
				process.wait(timeout=2)
			except subprocess.TimeoutExpired:
				process.kill()
				process.wait()
		if process is not None and process.returncode != 0:
			__text_console__()
		if saved is not None:
			termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)


def __text_console__():
	"""Take a Linux console out of graphics mode, if fim ended without doing so."""
	try:
		import fcntl
		KDSETMODE, KD_TEXT = 0x4B3A, 0x00
		fcntl.ioctl(sys.stdin, KDSETMODE, KD_TEXT)
	except Exception:
		pass          ## not a Linux console (ssh, tmux): it has no graphics mode
