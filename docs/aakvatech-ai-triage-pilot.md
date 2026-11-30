# Aakvatech Helpdesk — one-time AI routing (pilot)

## What this change does

- Keeps the **existing** Haiku routing agent and Sonnet triage agent.
- New customer portal ticket: Haiku chooses **TRIAGE** or **ASK**, never both.
- TRIAGE: Sonnet receives the **original** subject and description and posts a private agent-facing triage note.
- ASK: if explicitly enabled, a single outbound `Automated Message` asks the customer for essential details. This message must NOT set `first_responded_on`, `first_response_time`, `last_agent_response` or alter the ticket status.
- After ASK, no automation responds to the customer or automatically starts Sonnet. A support agent **may choose** the one-time **Analyze with AI** action, created using the site's **HD Form Script** configuration; doing nothing is valid. No Helpdesk Vue component change is required.
- Button is hidden on Resolved/Closed/merged tickets and on every ticket with automatic/manual triage running or completed.
- The server validates eligibility again under a row lock, so a forged request or double click is rejected.
- Failed runs are not falsely marked completed.

## HD Form Script (not Client Script / Vue customization)

A disabled **HD Form Script** named `AVHD - One-time Analyze with AI` was prepared in the site's configuration with `dt=HD Ticket`, `apply_to=Form`, `apply_to_customer_portal=0`, and `apply_on_new_page=0`. It is deliberately **disabled** while this backend PR is not deployed.

It runs `helpdesk.ai_triage.manual_triage_status` to decide whether to emit the `Analyze with AI` action; on click it calls `helpdesk.ai_triage.request_manual_triage`, then refreshes the ticket to remove the one-time action. The backend repeats permissions/status/one-time checks. The existing `Access Hub - Ticket Sites Button` HD Form Script is unchanged. The exact relative order of actions must be verified in staging.

After backend deployment and the pilot cutover, enable the separate HD Form Script and confirm the action appears only for an eligible missing-information ticket. Frappe's standard ERPNext `Client Script` is not used because Helpdesk renders these actions through its own Vue form-script engine.

## Safety / prerequisites

**NOT enabled by installing this branch.** Both switches default to OFF.

This code adds only the following hidden, server-owned Custom Fields on `HD Ticket` during migration:

- `custom_avhd_ai_state`
- `custom_avhd_ai_run`
- `custom_avhd_ai_clarification_sent`

Only tickets satisfying the site's **existing** `via_customer_portal=1` and `custom_customer_created_for_ai_triage=1` pilot predicate are automatically processed. Email-created tickets are excluded until their reliable customer-origin predicate has been established.

Use production-compatible Frappe/Helpdesk versions, deploy the branch, run `bench --site <site> migrate`, and verify fields exist before testing.

## Cutover checklist — do not skip

1. Deploy to a staging/test site first; do not send to real customers.
2. Confirm both Flow agents exist and are enabled:
   - `Aakvatech Pre-Agent Clarification (Pilot)`, producing `avhd-initial-router-v1` JSON with `ASK` or `TRIAGE`.
   - `Aakvatech Helpdesk Triage`, producing `aakvatech-ticket-triage-v1` JSON on automatic requests.
3. Disable both independent existing new-ticket Flow triggers **before** enabling routing, particularly `AVHelpdesk - New Ticket Sonnet Triage`. The new routing implementation must exclusively own the decision.
4. Set `avhd_ai_routing_enabled = 1` in the test site's site_config and restart/reload workers. Keep `avhd_ai_send_clarification_enabled = 0` while testing TRIAGE first.
5. Test sufficient-info ticket: one Sonnet internal note, state `Triage Completed`, manual button invisible.
6. On a controlled ticket/customer mailbox, set `avhd_ai_send_clarification_enabled = 1`. Test ASK: exactly one outbound email and portal-visible communication; all first-response fields unchanged; status unchanged, SLA keeps ticking.
7. Enable the `AVHD - One-time Analyze with AI` HD Form Script on staging. Test that the customer replies: no automatic Sonnet run. Agent may click **Analyze with AI** once; the completion posts one internal note; button disappears.
8. Test no click: customer clarification can be handled entirely by a human, indefinitely, without forced triage.
9. Test double clicks, concurrent requests, customer ticket already replied to by a human, Resolved and Closed tickets, and failure/retry. Ensure none produces duplicate AI investigation or customer messages.
10. Verify Activity comments are not visible in the **customer portal** under the installed Helpdesk version; the core `Comment` timeline and permission rules should be confirmed end to end.
11. Only after that, enable the pilot with the same flags on production.

## Rollback

- Disable the `AVHD - One-time Analyze with AI` HD Form Script; set `avhd_ai_routing_enabled = 0` and `avhd_ai_send_clarification_enabled = 0`.
- Leave new fields in place as historical state; do not delete ticket records.
- Restore the old Sonnet trigger **only if** the replacement is disabled.
- No bulk ticket updates or existing customer communications are changed by this PR.

## Known boundaries

- Only customer-portal pilot tickets are auto-routed, matching the site's previous trigger condition.
- The existing manual Sonnet agent needs read access to the ticket and its messages.
- Delivery failures after a message has been queued need operational review; do not blindly resend an ASK.
- The callback requires Frappe Flow's `Flow Agent.run(..., on_complete=...)` contract and must be verified under the installed Flow version.
- This PR has not run against the production site's Flow daemon or SMTP configuration; complete the controlled tests before live activation.
