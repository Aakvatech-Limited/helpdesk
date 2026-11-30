"""Aakvatech one-time Helpdesk AI routing.

Disabled by default. Activate only after disabling the legacy independent Sonnet
trigger, verifying email routing and testing the First Response SLA on a pilot.
"""
import json
from html import escape

import frappe
from frappe import _
from frappe.utils import cint

ROUTER = "Aakvatech Pre-Agent Clarification (Pilot)"
TRIAGE = "Aakvatech Helpdesk Triage"
DONE = "Triage Completed"
ASKED = "Clarification Pending"
RUNNING = "Triage Running"
CHECKING = "Checking"
FAILED = "Failed"
CALLBACK = "helpdesk.ai_triage.on_flow_complete"
ELIGIBLE_STATUS = {"Open", "Replied", "Paused"}


def setup():
    """Provision private server-owned state fields for the ticket router."""
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    create_custom_fields({"HD Ticket": [
        {"fieldname": "custom_avhd_ai_state", "label": "AI Triage State",
         "fieldtype": "Select", "options": "\nChecking\nClarification Pending\nTriage Running\nTriage Completed\nFailed",
         "read_only": 1, "hidden": 1, "no_copy": 1},
        {"fieldname": "custom_avhd_ai_run", "label": "AI Triage Run",
         "fieldtype": "Data", "read_only": 1, "hidden": 1, "no_copy": 1},
        {"fieldname": "custom_avhd_ai_clarification_sent", "label": "AI Clarification Sent",
         "fieldtype": "Check", "read_only": 1, "hidden": 1, "no_copy": 1},
    ]}, update=True)


def _enabled():
    # Fail closed when the former independent Sonnet trigger is still running.
    if not cint(frappe.conf.get("avhd_ai_routing_enabled", 0)):
        return False
    if frappe.db.exists("Flow Trigger", "AVHelpdesk - New Ticket Sonnet Triage"):
        if cint(frappe.db.get_value("Flow Trigger", "AVHelpdesk - New Ticket Sonnet Triage", "enabled")):
            return False
    return True


def _eligible_customer_ticket(ticket):
    # Existing, deliberately narrow pilot-origin check. Agent-created tickets excluded.
    return bool(
        cint(ticket.get("via_customer_portal"))
        and cint(ticket.get("custom_customer_created_for_ai_triage"))
    )


def on_ticket_insert(doc, method=None):
    if not _enabled() or not _eligible_customer_ticket(doc):
        return
    # Flow is called after commit, never from the ticket insert transaction.
    frappe.enqueue(
        "helpdesk.ai_triage.start_initial",
        queue="short",
        enqueue_after_commit=True,
        ticket_name=doc.name,
    )


def _update(ticket, **values):
    # Avoid save()/ticket status changes and therefore do not invoke SLA workflows.
    for field, value in values.items():
        frappe.db.set_value("HD Ticket", ticket, field, value, update_modified=False)
    frappe.publish_realtime("helpdesk:ticket-update", {"ticket_id": ticket}, after_commit=True)


def start_initial(ticket_name):
    if not _enabled():
        return
    ticket = frappe.get_doc("HD Ticket", ticket_name)
    if not _eligible_customer_ticket(ticket):
        return
    state = frappe.db.get_value("HD Ticket", ticket_name, "custom_avhd_ai_state", for_update=True)
    if state:
        return
    _update(ticket_name, custom_avhd_ai_state=CHECKING)
    try:
        run = frappe.get_doc("Flow Agent", ROUTER).run(
            "AVHD_INITIAL_ROUTER\n"
            "Decide ASK or TRIAGE. Return JSON only, without tools or customer messages.\n"
            f"Ticket: {ticket.name}\nSubject: {ticket.subject or ''}\n"
            f"Original description: {ticket.description or ''}",
            source="Trigger", reference_doctype="HD Ticket",
            reference_name=ticket_name, on_complete=CALLBACK,
        )
        _update(ticket_name, custom_avhd_ai_run=run.name)
    except Exception:
        _update(ticket_name, custom_avhd_ai_state=FAILED)
        frappe.log_error(title="AVHD router failed to start", reference_doctype="HD Ticket",
                         reference_name=ticket_name)
        raise


def _parse(text, fmt):
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    result = json.loads(raw)
    if not isinstance(result, dict) or result.get("format") != fmt:
        raise ValueError("Unexpected Flow output format")
    return result


def on_flow_complete(run):
    """Called by Frappe Flow once, as the session owner. Never send on failure."""
    if run.reference_doctype != "HD Ticket" or not run.reference_name:
        return
    name = run.reference_name
    state = frappe.db.get_value("HD Ticket", name, "custom_avhd_ai_state", for_update=True)
    current_run = frappe.db.get_value("HD Ticket", name, "custom_avhd_ai_run")
    if run.name != current_run or state not in {CHECKING, RUNNING}:
        return
    if run.status != "Completed":
        _update(name, custom_avhd_ai_state=FAILED)
        return
    try:
        if state == CHECKING:
            result = _parse(run.output, "avhd-initial-router-v1")
            if result.get("decision") == "TRIAGE":
                _start_triage(name, manual=False)
            elif result.get("decision") == "ASK":
                message = result.get("customer_message")
                if not isinstance(message, str) or not message.strip():
                    raise ValueError("Clarification message missing")
                # Sending is separately guarded. Never fabricate a customer email.
                if not cint(frappe.conf.get("avhd_ai_send_clarification_enabled", 0)):
                    _update(name, custom_avhd_ai_state=FAILED)
                    frappe.log_error(
                        title="AVHD clarification held: sending disabled",
                        reference_doctype="HD Ticket", reference_name=name,
                    )
                    return
                _send_one_clarification(name, message.strip())
                _update(name, custom_avhd_ai_state=ASKED, custom_avhd_ai_clarification_sent=1)
            else:
                raise ValueError("Invalid routing decision")
        else:
            result = _parse(run.output, "aakvatech-ticket-triage-v1") if (
                run.input or ""
            ).startswith("AVHELPDESK_AUTOMATIC_TRIAGE") else None
            if result:
                findings = (
                    "<strong>AI triage</strong><p><strong>Possible issue:</strong> "
                    + escape(str(result.get("possible_issue") or "Unconfirmed"))
                    + "</p><ul>" + "".join(
                        "<li>" + escape(str(x)) + "</li>"
                        for x in result.get("checks", []) if isinstance(x, str)
                    ) + "</ul>"
                )
                if result.get("ask_customer"):
                    findings += "<p><strong>Information to ask if needed:</strong></p><ul>" + "".join(
                        "<li>" + escape(str(x)) + "</li>"
                        for x in result["ask_customer"] if isinstance(x, str)
                    ) + "</ul>"
            else:
                findings = "<strong>AI manual triage</strong><p>" + escape(run.output or "").replace("\n", "<br>") + "</p>"
            frappe.get_doc({
                "doctype": "Comment", "comment_type": "Comment",
                "reference_doctype": "HD Ticket", "reference_name": name,
                "content": findings,
            }).insert(ignore_permissions=True)
            _update(name, custom_avhd_ai_state=DONE)
    except Exception:
        _update(name, custom_avhd_ai_state=FAILED)
        frappe.log_error(title="AVHD Flow completion failed", reference_doctype="HD Ticket",
                         reference_name=name)
        # Flow on_complete callbacks are consumed once; preserve Failed for investigation.
        return


def _send_one_clarification(name, message):
    ticket = frappe.get_doc("HD Ticket", name)
    if ticket.get("status_category") == "Resolved" or ticket.status in ("Resolved", "Closed"):
        raise ValueError("Ticket is already resolved")
    if ticket.get("first_responded_on") or ticket.get("last_agent_response"):
        raise ValueError("Agent already responded")
    if cint(ticket.get("custom_avhd_ai_clarification_sent")):
        raise ValueError("Clarification already sent")
    if not ticket.email_account or not ticket.raised_by:
        raise ValueError("Outgoing account or customer email missing")
    sender = frappe.db.get_value("Email Account", ticket.email_account, "email_id")
    if not sender:
        raise ValueError("Outgoing email account has no sender address")
    from frappe.core.doctype.communication.email import _make
    frappe.db.savepoint("avhd_ai_mail_guard")
    before = (ticket.first_responded_on, ticket.first_response_time,
              ticket.last_agent_response, ticket.status)
    _make(doctype="HD Ticket", name=name, content="<p>" + escape(message).replace("\n", "<br>") + "</p>",
          subject="Re: " + (ticket.subject or "Support ticket"),
          sender=sender, recipients=ticket.raised_by,
          communication_type="Automated Message",
          sent_or_received="Sent", send_email=True)
    ticket.reload()
    after = (ticket.first_responded_on, ticket.first_response_time,
             ticket.last_agent_response, ticket.status)
    if before != after:
        frappe.db.rollback(save_point="avhd_ai_mail_guard")
        raise ValueError("SLA guard: automatic message unexpectedly changed ticket timestamps/status")


def _start_triage(name, manual):
    ticket = frappe.get_doc("HD Ticket", name)
    if manual:
        from helpdesk.helpdesk.doctype.hd_ticket.api import get_communications
        conversation = get_communications(name)
        summary = "\n".join(
            f"{c.get('sender')}: {frappe.utils.strip_html(c.get('content') or '')}"
            for c in conversation
        )
        prompt = (
            f"MANUAL TICKET REVIEW for {name}. Review available evidence and "
            "produce an internal, safe technical investigation. Do not contact the customer "
            "or modify the ticket.\n"
            f"Subject: {ticket.subject or ''}\nDescription: {ticket.description or ''}\n"
            f"Conversation:\n{summary[:18000]}"
        )
    else:
        prompt = (
            f"AVHELPDESK_AUTOMATIC_TRIAGE\nTicket {name}\n"
            f"Subject: {ticket.subject or ''}\n"
            f"Original description: {ticket.description or ''}"
        )
    _update(name, custom_avhd_ai_state=RUNNING)
    run = frappe.get_doc("Flow Agent", TRIAGE).run(
        prompt, source="Trigger", reference_doctype="HD Ticket",
        reference_name=name, on_complete=CALLBACK,
    )
    _update(name, custom_avhd_ai_run=run.name)


def _is_active(ticket):
    return ticket.status not in ("Resolved", "Closed") and ticket.get("status_category") != "Resolved"


def _manual_eligible(ticket):
    return bool(
        _enabled()
        and _is_active(ticket)
        and ticket.get("custom_avhd_ai_state") == ASKED
        and cint(ticket.get("custom_avhd_ai_clarification_sent"))
        and not ticket.get("is_merged")
    )


@frappe.whitelist(methods=["GET"])
def manual_triage_status(name: str):
    frappe.has_permission("HD Ticket", "read", name, throw=True)
    if not ("Agent" in frappe.get_roles() or "Support Team" in frappe.get_roles()
            or "Support Manager" in frappe.get_roles() or "System Manager" in frappe.get_roles()):
        return {"eligible": False}
    ticket = frappe.get_doc("HD Ticket", name)
    return {"eligible": _manual_eligible(ticket)}


@frappe.whitelist(methods=["POST"])
def request_manual_triage(name: str):
    if not ("Agent" in frappe.get_roles() or "Support Team" in frappe.get_roles()
            or "Support Manager" in frappe.get_roles() or "System Manager" in frappe.get_roles()):
        frappe.throw(_("Only support agents may request AI triage"), frappe.PermissionError)
    frappe.has_permission("HD Ticket", "read", name, throw=True)
    # Locking the ticket serializes simultaneous clicks and callback processing.
    frappe.db.get_value("HD Ticket", name, "name", for_update=True)
    ticket = frappe.get_doc("HD Ticket", name)
    if not _manual_eligible(ticket):
        frappe.throw(_("This ticket is not eligible for manual AI triage"))
    _start_triage(name, manual=True)
    return {"started": True}
