"""AI Generated -- tests for the device trees in hive/assembly.py (Claude, 2026-12-09).

Two fake Picos that both expose `pumpset` and `buzzer` must both stay in the
tree, neither may be promoted, unique names must be, mount order must not
matter, a re-run handshake must refresh in place, and a clashing child must
get no shelf.

	PYTHONPATH=. python tests/test_assembly_tree.py -v
"""

import os
import tempfile
import unittest

os.environ["HOME"] = tempfile.mkdtemp()          ## shelves land here

from hive.assembly import ScopeAssembly, DeviceNode
from hive.processorgroups.abstractprocessorgroup import ProcessorGroup
from hive.physical import PhysicalObject, shelf_exists


class FakePico(ProcessorGroup):
	"""Just enough of a MicropythonDevice: children from a handshake."""

	def __init__(self, name, objects):
		super().__init__(name)
		self.objects = list(objects)
		self.children = {}
		self.sent = []

	def __call__(self, command, timeout=10):
		self.sent.append(command)
		return None

	def close(self):
		pass

	def handshake(self):
		self.children = {o: self.emit_proxy(o) for o in self.objects}
		for proxy in self.children.values():
			proxy.config = {}
		key = self.__dict__.get("scope_key")
		scope = ScopeAssembly.current
		if scope is not None and key is not None and scope.devices.get(key) is self:
			scope.add_device(key, self)


def pico(name, objects):
	p = FakePico(name, objects)
	p.handshake()                        ## as the constructor does
	return p


class TreeTest(unittest.TestCase):

	def mount(self, order):
		scope = ScopeAssembly("t")
		picos = {"pico_8ch": pico("pico_8ch", ["pumpset", "buzzer", "pump1_8ch"]),
				 "pico_2ch": pico("pico_2ch", ["pumpset", "buzzer", "pump1_2ch"])}
		for name in order:
			scope.add_device(name, picos[name])
		return scope, picos

	def test_both_boards_in_tree_none_promoted(self):
		scope, picos = self.mount(["pico_8ch", "pico_2ch"])
		self.assertIsInstance(scope.tree["pico_8ch"], DeviceNode)
		self.assertIs(scope.tree["pico_2ch"].device, picos["pico_2ch"])
		self.assertIn("pumpset", scope.tree["pico_8ch"])
		self.assertIn("pumpset", scope.tree["pico_2ch"])
		self.assertNotIn("pumpset", scope.devices)
		self.assertFalse(hasattr(scope, "buzzer"))
		self.assertEqual(scope.pump1_8ch.obj, "pump1_8ch")
		self.assertEqual(scope["pico_2ch/pumpset"].device, picos["pico_2ch"])
		self.assertIs(scope.pico_2ch, picos["pico_2ch"])

	def test_order_independent(self):
		a, _ = self.mount(["pico_8ch", "pico_2ch"])
		b, _ = self.mount(["pico_2ch", "pico_8ch"])
		self.assertEqual(sorted(a.devices), sorted(b.devices))

	def test_single_board_promotes(self):
		scope, picos = self.mount(["pico_2ch"])
		self.assertIs(scope.pumpset, scope.tree["pico_2ch"]["pumpset"])
		scope.add_device("pico_8ch", picos["pico_8ch"])   ## a clash arrives later
		self.assertNotIn("pumpset", scope.devices)
		self.assertFalse(hasattr(scope, "pumpset"))

	def test_alias(self):
		scope, _ = self.mount(["pico_8ch", "pico_2ch"])
		ps = scope.alias("pumpset_2ch", "pico_2ch", "pumpset")
		self.assertIs(scope.pumpset_2ch, ps)
		self.assertIs(scope.devices["pumpset_2ch"], ps)
		with self.assertRaises(ValueError):
			scope.alias("tree", "pico_2ch", "pumpset")
		with self.assertRaises(KeyError):
			scope.alias("x", "pico_2ch", "nothing")

	def test_rehandshake_refreshes(self):
		scope, picos = self.mount(["pico_8ch", "pico_2ch"])
		p = picos["pico_2ch"]
		p.objects = ["pumpset", "buzzer", "pump1_2ch", "lightmeter"]
		p.handshake()
		self.assertIn("lightmeter", scope.tree["pico_2ch"])
		self.assertIs(scope.lightmeter, scope.tree["pico_2ch"]["lightmeter"])
		p.objects = ["pumpset", "buzzer"]
		p.handshake()
		self.assertNotIn("lightmeter", scope.devices)
		self.assertNotIn("pump1_2ch", scope.devices)

	def test_reserved_and_top_level_win(self):
		scope = ScopeAssembly("t")
		scope.add_device("tree", object())            ## a top-level device named tree
		self.assertIsInstance(scope.tree, dict)
		scope.add_device("lit", object())
		scope.add_device("pico", pico("pico", ["lit", "open", "beacon"]))
		self.assertNotIsInstance(scope.lit, ProcessorGroup.Proxy)
		self.assertTrue(callable(scope.open))
		self.assertEqual(scope.beacon.obj, "beacon")

	def test_shelf_blocked_on_clash(self):
		name = "pumpset"
		PhysicalObject(name, persistent=True).__close__()
		self.assertTrue(shelf_exists(name))
		scope, _ = self.mount(["pico_8ch", "pico_2ch"])
		for dev in ("pico_8ch", "pico_2ch"):
			proxy = scope.tree[dev][name]
			self.assertTrue(proxy.shelf_blocked)
			self.assertIsNone(proxy.params)
			self.assertIsNone(proxy.make_persist())
		single, _ = self.mount(["pico_2ch"])
		self.assertIsNotNone(single.pumpset.params)       ## re-attached by name

	def test_get_config_has_tree_and_close_walks_children(self):
		scope, _ = self.mount(["pico_8ch", "pico_2ch"])
		cfg = scope.get_config()
		self.assertIn("pumpset", cfg["tree"]["pico_2ch"])
		paths = [p for p, _ in scope.walk()]
		self.assertIn("pico_2ch/pumpset", paths)
		self.assertIn("pico_8ch/pumpset", paths)
		ScopeAssembly.close()
		scope.draw_tree()


if __name__ == "__main__":
	unittest.main()
