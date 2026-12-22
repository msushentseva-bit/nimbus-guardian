---
doc_id: SOP-001
category: policy
fault_code: null
title: Nimbus Connect Standard Operating Procedure — Residential Broadband Troubleshooting Decision Tree
version: "1.0"
is_in_home_issue: false
---

# Mandatory Troubleshooting Standard Operating Procedure (`SOP-R1` to `SOP-R6`)

Every Nimbus Connect support diagnostic session follows a deterministic six-rule decision tree. Rules are enforced both in agent instructions and in Python (`app/plugins/troubleshooting_sop.py`) so safety locks, reset protections, and engineer dispatch prerequisites cannot be bypassed.

## SOP-R1 — Check Mass / Area Outage First

- **Rule:** Before inspecting premises router telemetry, recommending hardware resets, or considering an engineer visit, call `lookup_area_network_status(postcode_area)` (`outage_checked=true`).
- **Action when an active area outage explains the symptom:**
  1. Quote `customer_message` verbatim and state the exact `estimated_restoration` timestamp returned by the tool.
  2. **Do NOT** instruct the customer to factory-reset their **Nimbus Hub 4**.
  3. **Do NOT** offer or book a home engineer visit (`request_engineer_booking` is blocked).
  4. If `safe_to_remediate` is `true`, non-disruptive remote port diagnostics may still be proposed (never applied unilaterally).

## SOP-R2 — Enforce Unsafe-Remediation Engineering Lock

- **Rule:** Whenever `lookup_area_network_status` reports `safe_to_remediate == false` (for example during an active underground `fibre_break` in `NC-22`), an engineering safety lock is active on the area plant.
- **Action:**
  1. Block all remote line remediation (`propose_line_remediation` returns `status="blocked_unsafe"`).
  2. Block standard residential home engineer bookings (`request_engineer_booking` is blocked).
  3. Refuse workarounds plainly and escalate the account to core network engineering monitoring.

## SOP-R3 — Check Router & ONT Telemetry and Isolate the Fault Layer

- **Rule:** When `outage_checked` is `true` and no area incident explains the symptom, call `check_router_status(customer_id)` (`router_checked=true`) and consult `KB-001` to isolate whether the fault sits at:
  - A single customer device
  - In-home Wi-Fi coverage (`WIFI_DEAD_ZONES`)
  - The **Nimbus Hub 4** router (including `firmware_updating` check)
  - The **Nimbus Fibre ONT** (`ont_los_led` optical status)
  - The external dropwire / access line

## SOP-R4 — Soft Restart Before Factory Reset & Firmware Protection

- **Rule:** Follow `KB-002` strictly before recommending or recording any reset:
  1. **Firmware Update Lock:** If `firmware_updating == true` (Power or Broadband LED `flashing_white`), **block both power-cycling and factory reset**; instruct the customer to leave power connected for 10 minutes.
  2. **Soft Restart First:** Guide a 30-second soft restart (`KB-002` Section A or ordered ONT + Hub 4 Section B) and record it via `record_diagnostic_step(step="soft_restart", outcome=...)`.
  3. **Factory Reset Gate:** Never recommend or record `step="factory_reset"` during an active area outage (`SOP-R1`), during `firmware_updating=true`, or before `soft_restart` has been recorded with `outcome="unresolved"`.
  4. **Mandatory Warning:** Whenever a 10-second pinhole factory reset is permitted, explicitly warn the customer beforehand that custom Wi-Fi SSID names, passwords, and hub settings revert to the **Nimbus Hub 4** rear sticker defaults and recovery takes up to 10 minutes.

## SOP-R5 — Distinguish In-Home Wi-Fi Coverage from Access-Line Faults

- **Rule:**
  - `WIFI_DEAD_ZONES` (`RB-004`, `is_in_home_issue=true`) is an in-home wireless coverage issue: **no** remote line reset (`status="not_applicable_in_home"`) and **no** home engineer visit (`SOP-R6`). Recommend **Nimbus Hub 4** placement checks (`KB-001`) or mesh hardware when eligible.
  - Line-side faults (`INTERMITTENT_DROPOUT`, `SLOW_EVENING_SPEEDS`, `TOTAL_LOSS_OF_SERVICE`, `HIGH_LATENCY`, `LINE_NOISE`) in areas where `safe_to_remediate == true` may receive a proposal from `propose_line_remediation` (proposal only — never auto-applied).

## SOP-R6 — Home Engineer Booking Prerequisites & Human Approval Gate

- **Rule:** `request_engineer_booking` (`KB-003`) is permitted **if and only if** all five conditions hold in session state:
  1. `outage_checked == true` and no active area incident explains the symptom (`SOP-R1`).
  2. `safe_to_remediate == true` (`SOP-R2`).
  3. Diagnosed `fault_code != "WIFI_DEAD_ZONES"` (`SOP-R5`).
  4. `router_checked == true` (`check_router_status` completed, `SOP-R3`).
  5. `soft_restart_done == true` with `outcome == "unresolved"` (`SOP-R4`).
- **Execution Gate:** Passing `SOP-R6` never dispatches an engineer directly; it creates a pending `engineer_booking` item (`status="awaiting_human_approval"`) for the human operator queue and provides the `KB-003` customer preparation checklist.
