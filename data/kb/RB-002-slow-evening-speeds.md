---
doc_id: RB-002
category: runbook
fault_code: SLOW_EVENING_SPEEDS
title: Runbook RB-002 — Slow Evening Broadband Speeds and Peak-Hour Throughput Drops
version: "1.0"
is_in_home_issue: false
---

# Symptoms

- Download and upload speeds drop sharply during peak evening hours (typically `18:00–23:00`, often worst around `20:00`), causing streaming buffering and slow game downloads.
- Daytime and morning throughput remains normal or near plan headline speed, and **Nimbus Hub 4** Broadband LED stays `solid_green` (no full sync loss).
- Multiple concurrent evening streams, cloud backups, or gaming sessions make the slowdown more noticeable.

## Diagnostic Steps

1. **Check Area Status First (`SOP-R1`):** Call `lookup_area_network_status(postcode_area)`. Check for `congestion_peak_hours` or `street_cabinet_fault` incidents affecting backhaul capacity. When an area outage or cabinet fault is active (for example `NC-07`), quote `customer_message` verbatim and provide the exact `estimated_restoration` returned by the tool.
2. **Check Router Telemetry (`SOP-R3`):** When no area incident is active (or to check local link health), call `check_router_status(customer_id)` to verify `wan_link` (`up` vs. `degraded`) and ensure `firmware_updating` is `false`.
3. **Separate Peak Backhaul Contention from Local Wi-Fi Crowding (`KB-001`):** Compare evening speed on a wired Gigabit Ethernet device (`LAN 1`–`LAN 4`) or standing beside the **Nimbus Hub 4** on 5 GHz Wi-Fi against 2.4 GHz Wi-Fi in neighbouring flats/houses.

## Safe Customer Checks

- Check whether large scheduled uploads (cloud photo backups, console game updates, NAS syncs) saturate upstream bandwidth at 20:00.
- Ensure high-throughput devices (consoles, streaming boxes, desktop PCs) connect via Ethernet or the 5 GHz band rather than congested 2.4 GHz channels.
- **Outage Protection (`SOP-R1`):** If an area cabinet or congestion incident is active, **do not** instruct the customer to factory-reset the **Nimbus Hub 4** and **do not** book a home engineer.
- If no area outage is active and `wan_link="degraded"` with `firmware_updating=false`, guide a single **30-second soft restart** (`KB-002`) to refresh the subscriber BNG session.

## Proposed Line Remediation

- When `safe_to_remediate` is `true`, call `propose_line_remediation(customer_id, "SLOW_EVENING_SPEEDS")` to propose a **non-disruptive subscriber port session refresh and peak-hour QoS diagnostics profile**.
- State clearly that this is a **proposal** for operator action (not yet applied) and will not drop the active connection.
- If `safe_to_remediate` is `false` (`SOP-R2`), state plainly that remote line changes are blocked while network engineering works on the area fault.

## When to Escalate

- **Network Engineering Escalation (`SOP-R2`):** When `safe_to_remediate` is `false`.
- **Home Engineer (`SOP-R6`):** Rarely needed for peak-hour speed dips unless `outage_checked=true` (area clean), `router_checked=true` reveals persistent `wan_link="degraded"` across wired Ethernet at all hours, and `soft_restart` is recorded as `unresolved`.
