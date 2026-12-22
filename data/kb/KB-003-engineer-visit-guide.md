---
doc_id: KB-003
category: escalation
fault_code: null
title: Nimbus Connect Home Engineer Visit Eligibility, Windows, Prep Checklist, and Operator Approval
version: "1.0"
is_in_home_issue: false
---

# Home Engineer Dispatch Policy (`SOP-R1`, `SOP-R2`, `SOP-R5`, `SOP-R6`)

Field engineer dispatches require physical van rolls to the customer's premises and local street cabinet. To prevent wasted visits and protect network engineering safety locks, Guardian enforces strict pre-dispatch rules in code (`SOP-R6`) and routes every eligible booking through human operator approval (`awaiting_human_approval`).

## When an Engineer Visit Is Eligible (`SOP-R6`)

A premises engineer appointment may be offered and queued **only** when **all five** prerequisites are satisfied:

1. **Area Outage Checked & Clear (`SOP-R1`):** `lookup_area_network_status` has been run (`outage_checked=true`) and no active mass outage explains the customer's fault.
2. **Area Safe to Remediate (`SOP-R2`):** `safe_to_remediate` is `true` in the customer's postcode area.
3. **Line or Premises Termination Fault (`SOP-R5`):** The diagnosed fault is a physical access-line or ONT fault (such as `TOTAL_LOSS_OF_SERVICE` with red ONT `LOS`, persistent `LINE_NOISE`, or unrecoverable `INTERMITTENT_DROPOUT`) — **never** `WIFI_DEAD_ZONES`.
4. **Router & ONT Telemetry Checked (`SOP-R3`):** `check_router_status` has been run (`router_checked=true`) to inspect **Nimbus Hub 4** and **Nimbus Fibre ONT** state.
5. **Soft Restart Attempted & Unresolved (`SOP-R4`, `SOP-R6`):** An ordered 30-second soft restart (`record_diagnostic_step` with `step="soft_restart"` and `outcome="unresolved"`) has been completed in the current troubleshooting flow without restoring service.

## When an Engineer Visit Is Strictly Not Eligible

- **Active Area / Mass Outage (`SOP-R1`):** Field crews are already dispatched to the shared street cabinet, fibre break, or exchange. Booking an individual home visit duplicates work and cannot restore a shared trunk fault sooner than `estimated_restoration`.
- **Unsafe Remediation Lock (`safe_to_remediate=false`, `SOP-R2`):** An active core infrastructure hazard or major splice lock is in place. Standard home visits and remote line changes are blocked; escalate the case directly to network engineering monitoring.
- **In-Home Wi-Fi Coverage (`WIFI_DEAD_ZONES`, `SOP-R5`):** Weak Wi-Fi signal in distant bedrooms, lofts, or garden rooms while the **Nimbus Hub 4** WAN link is `up` is solved via router placement (`KB-001`) or Whole-Home Mesh hardware, not a line engineer.
- **Incomplete Basic Diagnostics (`SOP-R6`):** If router telemetry has not been checked or a 30-second soft restart has not yet been attempted, complete those steps before offering slots.

## Appointment Windows (`list_engineer_slots`)

Nimbus Connect schedules residential engineer visits in two five-hour arrival windows across the next five calendar days:

- **AM Window:** `08:00–13:00` local time
- **PM Window:** `13:00–18:00` local time

Always call `list_engineer_slots(postcode_area)` to retrieve available deterministic `slot_id` options for the customer's postcode area before calling `request_engineer_booking`, or let the customer choose their preferred AM/PM slot.

## Mandatory Customer Preparation Checklist

Whenever queueing an engineer visit, communicate these four preparation requirements clearly:

1. **Adult Present (18+):** A responsible person aged **18 or over** must remain at the property for the entire `08:00–13:00` (AM) or `13:00–18:00` (PM) window; engineers cannot enter unattended homes or work with minors alone.
2. **Unobstructed Access:** Clear at least **1 metre of working space** around the master entry socket, **Nimbus Fibre ONT**, and **Nimbus Hub 4** (move heavy furniture or storage boxes before arrival).
3. **Leave Equipment Powered On:** Keep both the **Nimbus Fibre ONT** and **Nimbus Hub 4** plugged in and switched on so the engineer can read live optical/alarm LEDs and historical sync counters on arrival.
4. **Safe Working Access:** Secure household pets in a separate room and ensure external wall entry boxes at ground level are accessible.

## Human-in-the-Loop Operator Approval (`awaiting_human_approval`)

Guardian **never confirms or finalises** an engineer dispatch on its own. Calling `request_engineer_booking` validates `SOP-R6` prerequisites and creates a pending `engineer_booking` approval item (`status="awaiting_human_approval"`) in the operator console queue. Always tell the customer that the appointment request has been sent to a human operator for confirmation rather than stating the engineer is already booked.
