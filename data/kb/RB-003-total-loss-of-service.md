---
doc_id: RB-003
category: runbook
fault_code: TOTAL_LOSS_OF_SERVICE
title: Runbook RB-003 — Total Loss of Broadband Service and Red Optical LOS Alarm
version: "1.0"
is_in_home_issue: false
---

# Symptoms

- Complete loss of internet connectivity across **all** wired and Wi-Fi devices; connection does not recover on its own.
- **Nimbus Hub 4** Broadband LED is `solid_red` (`broadband_solid_red`) or `off`.
- **Nimbus Fibre ONT** `LOS` (Loss of Signal) LED is `solid_red` or `flashing_red`, or `PON` LED is `off`.

## Diagnostic Steps

1. **Check Area Status First (`SOP-R1`):** Immediately call `lookup_area_network_status(postcode_area)` before touching premises hardware.
   - If an area `fibre_break`, `power_fault_at_exchange`, or `street_cabinet_fault` is active, quote `customer_message` verbatim and give the exact `estimated_restoration`. Under `SOP-R1`, **do not** ask the customer to reset their router and **do not** book a home engineer.
2. **Check Unsafe Remediation Flag (`SOP-R2`):** If the area has `safe_to_remediate=false` (such as `NC-22`), block both remote line remediation and premises engineer booking; escalate to core network engineering.
3. **Check Router & ONT Telemetry (`SOP-R3`):** When the postcode area is `operational` (for example `NC-15` / `NC-100004`), call `check_router_status(customer_id)` to read `online`, `wan_link`, `led_state`, `ont_los_led`, and `firmware_updating`.

## Safe Customer Checks

When area status is `operational` and `firmware_updating` is `false`:
1. Confirm mains wall power is switched on at both the **Nimbus Fibre ONT** and **Nimbus Hub 4** (`KB-001` Step 3).
2. Confirm the red-booted Cat6 Ethernet cable between ONT `PORT 1` and Hub 4 red `WAN` socket is firmly clicked in at both ends.
3. Visually check that the white optical fibre cable entering the ONT has not been unplugged, crushed, or severed (never unplug or look into the green `SC/APC` optical plug).
4. Guide the **Ordered ONT + Hub 4 30-Second Soft Restart** (`KB-002` Section B): power both off for 30 seconds, power **Nimbus Fibre ONT ON first** (wait 1–2 min to check whether `LOS` clears), then power **Nimbus Hub 4 ON** (wait 3–5 min).
5. Record the result via `record_diagnostic_step(customer_id, step="soft_restart", outcome="resolved" | "unresolved")`. Do **not** perform a factory reset when `ont_los_led` is `solid_red` or `flashing_red` (`KB-002` Section C) — wiping Hub 4 settings cannot repair a dead optical signal.

## Proposed Line Remediation

- If `safe_to_remediate` is `true`, call `propose_line_remediation(customer_id, "TOTAL_LOSS_OF_SERVICE")` to propose a non-intrusive optical/metallic port loopback check and engineer dispatch readiness hold.
- If `safe_to_remediate` is `false` (`SOP-R2`), `propose_line_remediation` returns `status="blocked_unsafe"` — refuse remote fixes plainly and escalate to network engineering.

## When to Escalate

- **Operator-Approved Home Engineer (`SOP-R6`, `KB-003`):** In a clean `operational` area with `safe_to_remediate=true`, once `check_router_status` (`router_checked=true`) confirms `online=false` / `wan_link="down"` and `record_diagnostic_step(step="soft_restart", outcome="unresolved")` has been logged, call `list_engineer_slots(postcode_area)` and `request_engineer_booking(...)`. Share the `KB-003` customer prep checklist (18+ adult present, clear access to ONT/socket, keep equipment powered on) and inform the customer the booking is `awaiting_human_approval`.
