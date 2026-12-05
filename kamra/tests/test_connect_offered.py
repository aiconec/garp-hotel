"""GARP Hotel: Kamra Connect (the vendor's paid hub) is unreachable while
Verify is not offered."""

import unittest
from unittest import mock

import frappe

from kamra import localization
from kamra.connect import client


class Refused(Exception):
	pass


def _fake_throw(msg, exc=None, *args, **kwargs):
	raise Refused(msg)


class ConnectOfferedTestCase(unittest.TestCase):
	def setUp(self):
		self.patch(frappe, "throw", _fake_throw)
		self.patch(frappe, "_", lambda s: s)
		self.addCleanup(client.use_transport)

	def patch(self, target, attr, value):
		patcher = mock.patch.object(target, attr, value)
		patcher.start()
		self.addCleanup(patcher.stop)

	def offered(self, value: bool):
		self.patch(localization, "VENDOR_VERIFY_OFFERED", value)

	def test_hub_call_is_refused_when_verify_is_not_offered(self):
		self.offered(False)
		sent = []
		client.use_transport(lambda *a, **k: sent.append(a))
		with self.assertRaises(Refused):
			client.call("hello", s=object(), key="any-key")
		self.assertEqual(sent, [])

	def test_hub_call_goes_through_when_verify_is_offered(self):
		self.offered(True)
		client.use_transport(lambda name, key, **kw: {"name": name, "key": key})
		out = client.call("hello", s=object(), key="any-key")
		self.assertEqual(out, {"name": "hello", "key": "any-key"})

	def test_offered_follows_the_localization_switch(self):
		with mock.patch.object(localization, "VENDOR_VERIFY_OFFERED", False):
			self.assertIs(client._offered(), False)
		with mock.patch.object(localization, "VENDOR_VERIFY_OFFERED", True):
			self.assertIs(client._offered(), True)
