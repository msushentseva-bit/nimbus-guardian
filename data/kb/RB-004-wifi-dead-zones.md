---
doc_id: RB-004
category: runbook
fault_code: WIFI_DEAD_ZONES
title: Runbook RB-004 — In-Home Wi-Fi Dead Zones and Room-Specific Weak Coverage
version: "1.0"
is_in_home_issue: true
---

# Symptoms

- Specific rooms (upstairs back bedrooms, loft conversions, extensions, or garden offices) suffer weak Wi-Fi bars, slow speeds, or dropouts, while devices standing next to the **Nimbus Hub 4** or connected via Ethernet work at full speed.
- **Nimbus Hub 4** Power, Broadband, and Wi-Fi LEDs are all `solid_green`, and **Nimbus Fibre ONT** `PON` is `solid_green` with `LOS` `off`.

## Diagnostic Steps

1. **Check Area Status (`SOP-R1`):** Run `lookup_area_network_status(postcode_area)` to confirm no concurrent area incident is masking a line issue.
2. **Verify Router WAN Health (`SOP-R3`):** Call `check_router_status(customer_id)` to confirm `online=true`, `wan_link="up"`, and `led_state="broadband_solid_green"`.
3. **Confirm Room-to-Router Contrast (`KB-001` Step 2):** Verify that speeds adjacent to the **Nimbus Hub 4** (or over Gigabit Ethernet) are healthy, proving the external fibre line is not at fault.

## Safe Customer Checks

- **Elevate and Centralise the Nimbus Hub 4 (`KB-001` Step 3):** Move the hub off the floor, out from behind TV screens, fish tanks, mirrors, boilers, or enclosed cupboards, and place it upright on an open shelf.
- **Avoid Thick Masonry Obstructions:** Solid brick chimney breasts, foil-backed insulation, and underfloor pipework heavily attenuate 5 GHz Wi-Fi signals; ensure devices in distant rooms can fall back cleanly or move closer to a central hallway node.
- **Band Steering & Interference:** Keep cordless DECT phone bases, baby monitors, and microwave ovens at least 1 metre away from the **Nimbus Hub 4**.
- Do **not** perform a factory reset (`SOP-R4`) unless the Wi-Fi radio itself is unresponsive after a 30-second soft restart.

## Proposed Line Remediation

- **None (`SOP-R5`):** `propose_line_remediation(customer_id, "WIFI_DEAD_ZONES")` returns `status="not_applicable_in_home"`. Never propose a DLM reset, port resync, or line profile change for an in-home wireless coverage issue.

## When to Escalate

- **No Home Access-Line Engineer (`SOP-R5`, `SOP-R6`, `KB-003`):** Standard broadband fault engineers do **not** visit for `WIFI_DEAD_ZONES` when the external line and ONT are healthy (`request_engineer_booking` blocks `WIFI_DEAD_ZONES` in code).
- **In-Home Hardware Path:** Recommend free **Nimbus Hub 4** placement adjustments first; if thick walls or a large multi-storey layout still leave dead zones (and no service fault is open on the account), multi-unit **Whole-Home Mesh** hardware is the appropriate commercial upgrade path.
