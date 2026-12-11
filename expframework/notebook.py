from rich.table import Table
from rich.console import Console
from rich.text import Text
from rich import print

## AI Generated -- the two note types the notebook shows. user_note: written
## by a human. machine_note: written by code (scripts, jobs, the framework).
NOTE_STYLES = {"user_note": "green", "machine_note": "yellow"}


class ExpNotebook:
	"""
	Note: Will only work when inherited by an `Experiment` object.
	A collection of facts from the events list: "user_note" (written by a
	human) and "machine_note" (written by code).
	`notebook` is defined as a property of the experiment.

	## Usage

	+ `exp.notebook` : print the notebook.
	+ `exp.notebook = "new note!"`: add a new note.
	+ `exp < = "new note!"` : add a new note
	+ `exp.write_lines()` : add a multi-line note in a dialog box.
	+ `exp.machine_note("...")` : what scripts call instead of note().
	"""

	def __init__(self):

		self.logs = {}			## Inherited object
		self.note = None		## Inherited object
		self._notebook = None

	def _all_notes(self):
		"""AI Generated -- [(event index, event)] for every note, in order.
		The index is the event's position in logs["events"], as before."""
		return [(i, e) for i, e in enumerate(self.logs.get("events") or [])
				if isinstance(e, dict) and e.get("type") in NOTE_STYLES]

	def _note_author(self, event):
		"""AI Generated -- who wrote a note: its `by` field. Notes written
		before `by` existed fall back to the scope id (machine notes) or to
		the run's user, which is who typed user notes in practice."""
		if event.get("by"):
			return str(event["by"])
		if event.get("type") == "machine_note":
			return str(event.get("scopeid") or "?")
		users = self.logs.get("users")
		if users and isinstance(users[-1], dict) and users[-1].get("user"):
			return str(users[-1]["user"])
		user = self.logs.get("user")
		if isinstance(user, dict):
			user = user.get("user")
		return str(user) if user else "?"

	def _get_notebook(self):
		notes = self._all_notes()

		## AI Generated -- notes wrap instead of being cut off: the narrow
		## columns never wrap and keep their full width, the note column
		## takes the rest of the terminal and wraps (folding a word longer
		## than the column). Line breaks typed into a note are kept.
		table = Table(title="Experiment notebook: user and machine notes")

		table.add_column("Event", justify="right", style="white", no_wrap=True)
		table.add_column("Exp time (s)", justify="right", style="cyan", no_wrap=True)
		table.add_column("By", style="magenta", no_wrap=True)
		table.add_column("Note", justify="left", overflow="fold")

		for index, event in notes:
			exptime = event.get("exptime")
			exptime = f"{exptime:.3f}" if isinstance(exptime, (int, float)) else "?"
			table.add_row(str(index), exptime, self._note_author(event),
						  Text(str(event.get("note", "")),
							   style=NOTE_STYLES[event["type"]]))

		console = Console()
		console.print(table)

	def _set_notebook(self, text):
		ret = self.note(text)
		print(ret)

	def __le__(self, text):
		ret = self.note(text)
		print(ret)


	## The notebook property.
	notebook = property(
		fget=_get_notebook,
		fset=_set_notebook,
		doc="The notebook property."
	)

