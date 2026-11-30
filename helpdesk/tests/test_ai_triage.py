"""Regression tests for the Aakvatech Helpdesk AI router.

Run with: bench --site <test-site> run-tests --app helpdesk --module helpdesk.tests.test_ai_triage
"""
from unittest.mock import patch, MagicMock

import frappe
from frappe.tests.utils import FrappeTestCase

from helpdesk import ai_triage


class TestAITriage(FrappeTestCase):
    def test_router_contract(self):
        self.assertEqual(
            ai_triage._parse(
                '{"format":"avhd-initial-router-v1","decision":"TRIAGE","questions":[],"customer_message":""}',
                "avhd-initial-router-v1",
            )["decision"],
            "TRIAGE",
        )
        with self.assertRaises(ValueError):
            ai_triage._parse('{"decision":"ASK"}', "avhd-initial-router-v1")

    def test_clarification_is_not_mandatory_triage(self):
        ticket = frappe._dict(
            status="Open", status_category="Open",
            custom_avhd_ai_state=ai_triage.ASKED,
            custom_avhd_ai_clarification_sent=1,
            is_merged=0,
        )
        with patch.object(ai_triage, "_enabled", return_value=True):
            self.assertTrue(ai_triage._manual_eligible(ticket))
            ticket.custom_avhd_ai_state = ai_triage.DONE
            self.assertFalse(ai_triage._manual_eligible(ticket))

    def test_manual_button_hidden_on_resolved_and_closed(self):
        ticket = frappe._dict(
            status="Resolved", status_category="Resolved",
            custom_avhd_ai_state=ai_triage.ASKED,
            custom_avhd_ai_clarification_sent=1,
            is_merged=0,
        )
        with patch.object(ai_triage, "_enabled", return_value=True):
            self.assertFalse(ai_triage._manual_eligible(ticket))
            ticket.status, ticket.status_category = "Closed", "Resolved"
            self.assertFalse(ai_triage._manual_eligible(ticket))

    def test_existing_auto_triage_cannot_offer_manual_action(self):
        ticket = frappe._dict(
            status="Open", status_category="Open",
            custom_avhd_ai_state=ai_triage.RUNNING,
            custom_avhd_ai_clarification_sent=0,
            is_merged=0,
        )
        with patch.object(ai_triage, "_enabled", return_value=True):
            self.assertFalse(ai_triage._manual_eligible(ticket))
            ticket.custom_avhd_ai_state = ai_triage.DONE
            self.assertFalse(ai_triage._manual_eligible(ticket))

    def test_agent_created_ticket_not_auto_routed(self):
        ticket = frappe._dict(
            via_customer_portal=1,
            custom_customer_created_for_ai_triage=0,
        )
        self.assertFalse(ai_triage._eligible_customer_ticket(ticket))
        ticket.custom_customer_created_for_ai_triage = 1
        self.assertTrue(ai_triage._eligible_customer_ticket(ticket))

    @patch.object(ai_triage, "_update")
    @patch.object(ai_triage, "_start_triage")
    @patch.object(ai_triage, "_parse")
    def test_router_chooses_sonnet_once(self, parse, start, update):
        parse.return_value = {"format": "avhd-initial-router-v1", "decision": "TRIAGE"}
        run = frappe._dict(
            name="TEST-ROUTER-RUN", reference_doctype="HD Ticket",
            reference_name="TEST-1234", status="Completed", output="{}",
        )
        with patch.object(frappe.db, "get_value", side_effect=[ai_triage.CHECKING, run.name]):
            ai_triage.on_flow_complete(run)
        start.assert_called_once_with("TEST-1234", manual=False)
        update.assert_not_called()
