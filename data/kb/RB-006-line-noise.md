---
doc_id: RB-006
category: runbook
fault_code: LINE_NOISE
title: Runbook RB-006 — Physical Line Noise, High CRC/FEC Errors, and Dropwire Degradation
version: "1.0"
is_in_home_issue: false
---

# Symptoms

- High physical-layer error counters (CRC/FEC bursts, fluctuating SNR margin, optical power margin warnings) or audible crackling/static on hybrid/voice-over-broadband lines accompanied by erratic speeds or sync drops.
- Often worsens during heavy rain or high wind when an overhead dropwire or external boundary box seal is weathered.

## Diagnostic Steps

1. **Check Area Status First (`SOP-R1`):** Run `lookup_area_network_status(postcode_area)` to verify whether a wider `street_cabinet_fault` or `power_fault_at_exchange` is generating upstream noise. If so, cite `customer_message` verbatim and exact `estimated_restoration`.
2. **Check Router & ONT Telemetry (`SOP-R3`):** Call `check_router_status(customer_id)` to inspect `wan_link` (`degraded` vs. `down`), `led_state`, `ont_los_led`, and `firmware_updating`.
3. **Rule Out Internal Equipment Interference (`KB-001` Step 3):** Confirm power bricks and WAN cabling inside the home are away from faulty fluorescent ballasts, unshielded powerline adapters, or damaged extension leads.

## Safe Customer Checks

- Inspect internal power and Ethernet WAN cabling at the **Nimbus Hub 4** and **Nimbus Fibre ONT** / master wall socket without opening sealed carrier boundary boxes.
- Disconnect any third-party splitters or unapproved extension wiring plugged into the master socket.
- If no area outage is active and `firmware_updating=false`, run one **30-second soft restart** (`KB-002` Section A/B) and record the outcome with `record_diagnostic_step(step="soft_restart", ...)`. Do **not** run a factory reset (`SOP-R4`) for physical line noise.

## Proposed Line Remediation

- When `safe_to_remediate` is `true`, call `propose_line_remediation(customer_id, "LINE_NOISE")` to propose an **elevated target SNR/error-protection margin profile** (causes a brief resync if applied by an operator) alongside physical dropwire inspection flagging.
- Never claim the profile change has already been applied.
- When `safe_to_remediate` is `false` (`SOP-R2`), remote remediation is blocked — refuse any line change and escalate to network engineering.

## When to Escalate

- **Network Engineering Escalation (`SOP-R2`):** Immediately if `safe_to_remediate` is `false`.
- **Operator-Approved Home Engineer (`SOP-R6`, `KB-003`):** Physical cable wear or corroded external dropwire joints require a field engineer once `outage_checked=true` (no explaining area outage), `safe_to_remediate=true`, `router_checked=true`, and `soft_restart` is recorded as `unresolved`. Retrieve windows via `list_engineer_slots(postcode_area)` and queue operator approval via `request_engineer_booking` (`awaiting_human_approval`).
