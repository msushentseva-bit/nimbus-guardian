---
doc_id: KB-002
category: procedure
fault_code: null
title: Nimbus Hub 4 and Nimbus Fibre ONT Soft Restart and Factory Reset Procedure
version: "1.0"
is_in_home_issue: false
---

# Restart vs. Factory Reset Policy (`SOP-R1`, `SOP-R4`)

A **soft restart** (30-second power cycle) clears transient memory leaks, stale NAT tables, hung WAN DHCP/PPPoE sessions, and Wi-Fi channel lockups without erasing any customer configuration. A **factory reset** wipes all non-volatile user settings on the **Nimbus Hub 4** and must be treated as a last-resort local router recovery step.

## Section A: Nimbus Hub 4 Soft Restart (30-Second Power Cycle)

Use this procedure when no area outage explains the fault (`SOP-R1`) and `check_router_status` shows `firmware_updating=false`:

1. Ensure no **flashing white** LED is present on the **Nimbus Hub 4** Power or Broadband lights.
2. Press the rear power rocker switch on the **Nimbus Hub 4** to `OFF` (or switch off at the mains wall socket).
3. **Wait at least 30 full seconds.** Waiting fewer than 30 seconds leaves residual charge in the board capacitors and may fail to tear down the subscriber session cleanly at the street cabinet.
4. Switch the **Nimbus Hub 4** back `ON`.
5. **Wait 3 to 5 minutes** for full boot and WAN synchronisation:
   - Minutes 0–1: Power LED shows `flashing_green`.
   - Minutes 1–3: Power LED turns `solid_green`; Broadband LED shows `flashing_green` or `flashing_amber` while negotiating WAN session.
   - Minutes 3–5: Power, Broadband, and Wi-Fi LEDs settle on `solid_green`.
6. Re-test connectivity and record the result via `record_diagnostic_step(step="soft_restart", outcome=...)`.

## Section B: Ordered Nimbus Fibre ONT + Nimbus Hub 4 Restart

When `check_router_status` shows `wan_link="down"` or `ont_los_led` is `flashing_red` / `solid_red` in an operational postcode area, restart **both** units in strict sequence so the ONT establishes optical sync before the router requests a WAN lease:

1. Switch **OFF** the **Nimbus Hub 4** first.
2. Switch **OFF** the **Nimbus Fibre ONT** at the wall socket.
3. **Wait 30 full seconds.** While powered off, confirm the red-booted Ethernet cable between ONT `PORT 1` and Hub 4 `WAN` is clicked in firmly at both ends (do not touch the green optical fibre connector).
4. Switch **ON** the **Nimbus Fibre ONT first** and wait **1 to 2 minutes**:
   - Healthy recovery: ONT `PON` LED becomes `solid_green` and `LOS` LED stays `off`.
   - Persistent line fault: ONT `LOS` LED stays `solid_red` or `flashing_red`.
5. Switch **ON** the **Nimbus Hub 4 second** and wait **3 to 5 minutes** for Broadband `solid_green`.
6. Record `record_diagnostic_step(step="soft_restart", outcome="resolved" | "unresolved")`.

## Section C: 10-Second Recessed Pinhole Factory Reset

### When Factory Reset Is Strictly Forbidden (`SOP-R1`, `SOP-R4`)

- **NEVER during an active area or mass outage (`SOP-R1`):** Resetting the Nimbus Hub 4 during a street cabinet fault, fibre break, or exchange outage cannot restore external service and leaves the household with wiped Wi-Fi credentials on top of the outage.
- **NEVER during a firmware update (`firmware_updating=true` / `flashing_white` LED, `SOP-R4`):** Cutting power or triggering a pinhole reset while firmware is writing to flash storage can permanently corrupt the Nimbus Hub 4 bootloader.
- **NEVER before attempting a 30-second soft restart (`SOP-R4`):** Always run and record a `soft_restart` (`outcome="unresolved"`) first.

### When Factory Reset Is Permitted

Permitted **only** when all four conditions hold:
1. Postcode area status was checked and no active outage explains the issue.
2. `firmware_updating` is `false` (no flashing white LEDs).
3. A 30-second `soft_restart` was already attempted in this session and remained `unresolved`.
4. ONT optical sync is healthy (`PON` `solid_green`, `LOS` `off`), pointing to corrupted local Hub 4 configuration rather than an external physical line break.

### Mandatory Pre-Reset Customer Warning

Before instructing a customer to press the reset pinhole, **you must explicitly warn them** that a factory reset will permanently erase:
- Any custom **Wi-Fi network name (SSID)** and **custom Wi-Fi password** (every phone, laptop, smart speaker, and camera will disconnect until rejoined using the default SSID and wireless key printed on the **rear rating sticker of the Nimbus Hub 4**).
- Custom parental control schedules, port-forwarding rules, static local IP reservations, and custom DNS entries.

### Step-by-Step Pinhole Reset Procedure

1. Keep the **Nimbus Hub 4** powered **ON** (`Power` LED `solid_green`).
2. Locate the recessed `RESET` pinhole on the rear panel beside the yellow LAN ports.
3. Gently insert a straightened paperclip and press and hold the recessed microswitch for **10 full seconds** until the front Power and Broadband LEDs flash amber, then release immediately.
4. **Do not unplug the hub.** Allow **up to 10 minutes** for the factory image to restore, reboot, pull subscriber provisioning, and turn Power, Broadband, and Wi-Fi LEDs `solid_green`.

## Section D: Post-Reset Verification and Next-Step Criteria

- **If `Broadband` turns `solid_green` and service works:** Have the customer reconnect devices using the rear hub sticker Wi-Fi credentials and record `outcome="resolved"`.
- **If `LOS` remains `solid_red` / `flashing_red` or `Broadband` remains `solid_red` after soft restart in a clean area:** Do **not** loop repeated resets. Check `safe_to_remediate`: if `true` and fault is line-side (`TOTAL_LOSS_OF_SERVICE`, `LINE_NOISE`, `INTERMITTENT_DROPOUT`), propose safe remote line diagnostics or proceed to `KB-003` (`SOP-R6`) to list engineer slots and submit an operator-approved engineer booking.
