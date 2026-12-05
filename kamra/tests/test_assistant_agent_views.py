"""What the model sees of the audit checklist and the desk board."""

import unittest

from kamra import assistant


class AgentViewsTestCase(unittest.TestCase):
	def test_only_open_blockers_are_listed_as_blocking(self):
		view = assistant._audit_for_agent({
			"blockers": ["tills"],
			"checks": [
				{"key": "tills", "title": "Open tills", "severity": "block", "count": 3},
				{"key": "bills", "title": "Open bills", "severity": "block", "count": 0},
				{"key": "rates", "title": "Rate variance", "severity": "warn", "count": 2},
			],
		})
		self.assertEqual([c["key"] for c in view["blocking"]], ["tills"])
		self.assertEqual([c["key"] for c in view["warnings"]], ["rates"])
		self.assertEqual(view["clear"], ["Open bills"])
		self.assertNotIn("checks", view)

	def test_overpaid_guest_is_a_credit_not_a_debt(self):
		view = assistant._desk_for_agent({
			"arrivals": [], "departures": [],
			"in_house": [{"balance_due": -2060.0}, {"balance_due": 500.0}, {"balance_due": 0}],
		})
		over, owes, clear = view["in_house"]
		self.assertEqual((over["balance_due"], over["credit"]), (0, 2060.0))
		self.assertEqual(owes["balance_due"], 500.0)
		self.assertNotIn("credit", clear)


class AgentToolsTestCase(unittest.TestCase):
	def test_every_tool_param_reaches_its_endpoint(self):
		import inspect
		for name, (fn_name, _d, params, inject, _m) in assistant.TOOLS.items():
			fn = assistant._resolve(fn_name)
			self.assertIsNotNone(fn, name)
			sig = inspect.signature(fn).parameters
			# record_payment turns `reservation` into the stay's folio first
			missing = [p for p in params if p not in sig
			           and (name, p) != ("record_payment", "reservation")]
			self.assertEqual(missing, [], name)
			if inject:
				self.assertIn("property", sig, name)

	def test_bank_transfer_advance_needs_the_transfer_number(self):
		"""The model's tool call (BizConnect.id Hotel: _answer_calls, where
		upstream had _run_tool) is answered with the refusal; nothing is
		proposed or run."""
		import unittest.mock as mock

		import frappe

		from kamra.llm_api import Call
		actions = []
		with mock.patch.object(assistant, "_tool_allowed", return_value=True), \
				mock.patch.object(assistant, "_propose") as propose, \
				mock.patch.object(assistant, "_execute") as execute:
			[(cid, text, failed)] = assistant._answer_calls(
				[Call("c1", "record_advance", {"reservation": "UT-NONE", "amount": 100,
				                               "mode": "Bank Transfer"})],
				"UT-PROP", frappe._dict(redact_guest_contact_details=1), actions)
		frappe.clear_messages()
		self.assertEqual(cid, "c1")
		self.assertTrue(failed)
		self.assertIn("transfer number", text)
		self.assertEqual(actions, [{"tool": "record_advance", "ok": False,
		                            "error": actions[0]["error"]}])
		propose.assert_not_called()
		execute.assert_not_called()

	@unittest.expectedFailure
	def test_empty_answer_is_explained_not_shown_blank(self):
		"""Upstream Kamra retries an empty model answer once, then explains it
		(EMPTY_REPLY). BizConnect.id Hotel's engine (kamra.llm_api) has no such
		step yet: an empty answer comes back blank. Pinned as a known gap; when
		it is fixed this test passes and the marker comes off."""
		import json
		import unittest.mock as mock
		from inspect import unwrap
		from types import SimpleNamespace

		from kamra import llm_api
		blank = mock.Mock(status_code=200)
		blank.json.return_value = {"choices": [{"message": {"role": "assistant", "content": "  "}}]}
		blank.text = json.dumps(blank.json.return_value)
		with mock.patch.object(assistant, "_provider", return_value=(
				SimpleNamespace(enabled=True, extra_instructions=""),
				"https://provider.example.test/v1", "m", "k")), \
				mock.patch.object(assistant, "_system_prompt", return_value="sys"), \
				mock.patch.object(assistant, "_tool_defs", return_value=[]), \
				mock.patch.object(llm_api.requests, "post", return_value=blank):
			out = unwrap(assistant.ask)("P", [{"role": "user", "content": "how many rooms?"}])
		self.assertTrue(out["reply"].strip(), out)
