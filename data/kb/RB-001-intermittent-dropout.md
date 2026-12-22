---
doc_id: RB-001
category: runbook
fault_code: INTERMITTENT_DROPOUT
title: Runbook RB-001 — Intermittent Broadband Dropouts and Frequent Resyncs
version: "1.0"
is_in_home_issue: false
---

# Symptoms

- Broadband connection drops completely several times per day or hour for 1–5 minutes and then reconnects on its own.
- **Nimbus Hub 4** Broadband LED cycles from `solid_green` to `flashing_amber` or `solid_red` during each drop before returning to `solid_green`.
- Video calls freeze and disconnect simultaneously across all wired and wireless devices in the home.

## Diagnostic Steps

1. **Check Area Status First (`SOP-R1`):** Run `lookup_area_network_status(postcode_area)`. Street cabinet faults (`street_cabinet_fault`) and exchange power issues frequently cause area-wide intermittent dropouts. If an active incident explains the drops, share `customer_message` verbatim and exact `estimated_restoration`; do **not** ask for a router reset or book an engineer.
2. **Check Router & ONT Telemetry (`SOP-R3`):** When no area incident explains the symptom, call `check_router_status(customer_id)`. Inspect `uptime_hours`, `wan_link`, `led_state`, `ont_los_led`, and `firmware_updating`.
3. **Isolate Whole-Home Sync Drop vs. Wi-Fi Drop (`KB-001`):** Confirm whether the **Nimbus Hub 4** Broadband LED changes colour during a drop. If Broadband stays `solid_green` while only a distant room loses Wi-Fi, reclassify as `WIFI_DEAD_ZONES` (`RB-004`).

## Safe Customer Checks

- Verify the **Nimbus Hub 4** and **Nimbus Fibre ONT** power adapters are plugged directly into wall outlets (loose extension blocks cause micro-brownout reboots).
- Check that the red-booted Ethernet WAN cable between ONT `PORT 1` and Hub 4 `WAN` is clicked firmly into both sockets and free of kinks.
- Check Hub 4 ventilation (`KB-001` Step 3) so thermal throttling is ruled out.
- If `firmware_updating` is `false`, perform one ordered **30-second soft restart** (`KB-002` Section A/B) and record the outcome with `record_diagnostic_step(step="soft_restart", ...)`. Never perform a factory reset during an outage or before a soft restart (`SOP-R4`).

## Proposed Line Remediation

- When `safe_to_remediate` is `true`, call `propose_line_remediation(customer_id, "INTERMITTENT_DROPOUT")` to propose a **DLM stability profile reset and subscriber cabinet port resync**.
- Warn the customer that if an operator executes this proposal, the connection will briefly resync for approximately 2 minutes. Never claim the reset has already been applied.
- If `safe_to_remediate` is `false` (`SOP-R2`), remote remediation is blocked — state this plainly without offering workarounds.

## When to Escalate

- **Network Engineering Escalation (`SOP-R2`):** Immediately when `safe_to_remediate` is `false`.
- **Operator-Approved Home Engineer (`SOP-R6`, `KB-003`):** When postcode area status is `operational`, `safe_to_remediate` is `true`, `check_router_status` shows degraded WAN / optical instability (`ont_los_led="flashing_red"` or repeated drops), and a 30-second `soft_restart` has been recorded as `unresolved`. List slots via `list_engineer_slots` and submit via `request_engineer_booking` (`awaiting_human_approval`).
