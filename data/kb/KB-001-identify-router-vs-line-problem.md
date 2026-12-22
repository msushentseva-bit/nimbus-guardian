---
doc_id: KB-001
category: diagnostics
fault_code: null
title: Identify Whether a Fault Is Device, Wi-Fi, Nimbus Hub 4, Nimbus Fibre ONT, or External Line
version: "1.0"
is_in_home_issue: false
---

# Overview and Isolation Order

Before restarting hardware or proposing a line intervention, isolate where the connectivity boundary breaks. Every residential Nimbus Connect full-fibre installation consists of five layers from inside the home outward:

1. **Single Customer Device** (laptop, phone, console, TV, or work VPN client)
2. **In-Home Wi-Fi Radio Coverage** (2.4 GHz / 5 GHz wireless link to the Nimbus Hub 4)
3. **Nimbus Hub 4 Router** (routing, DHCP, DNS, WAN PPPoE/IPoE session, local Ethernet switch)
4. **Nimbus Fibre ONT** (wall-mounted optical network terminal terminating the incoming fibre)
5. **External Access Line & Street Cabinet** (drop cable, splitter node, street cabinet, and local exchange)

Always check postcode area status first (`SOP-R1`). When no active area incident explains the symptom, combine automated `check_router_status` telemetry with the physical isolation checks below (`SOP-R3`).

## Step 1: One Device vs. All Devices

- **Only one device affected:** If smartphones and other laptops browse normally while a single laptop, console, or smart TV fails, the external line, Nimbus Fibre ONT, and Nimbus Hub 4 WAN link are healthy. Have the customer toggle Wi-Fi off and on for that device, forget and rejoin the Nimbus Hub 4 SSID, disable any active third-party VPN or custom DNS profile, and check whether parental content schedules are active.
- **Every device in the home affected:** Proceed to Step 2 to separate Wi-Fi radio issues from router, ONT, or external line faults.

## Step 2: Wired Gigabit Ethernet vs. Wi-Fi Test

- Ask the customer (where practical) to test right next to the **Nimbus Hub 4**, or connect a laptop/console directly into one of the four yellow Gigabit LAN ports (`LAN 1` to `LAN 4`) using an Ethernet patch lead.
- **Wired Ethernet or adjacent Wi-Fi is fast and stable, distant rooms fail:** The external line and ONT are healthy. Classify as `WIFI_DEAD_ZONES` (`RB-004`, `SOP-R5`) — an in-home wireless coverage issue, never a line fault.
- **Both wired Ethernet and adjacent Wi-Fi drop, crawl, or show no internet:** Proceed to Step 3 and Step 4 to inspect physical cabling, router environment, and front-panel LEDs.

## Step 3: Power, Cabling, Master Wall Socket, and Hub Placement

1. **Power Supply Seating:** Confirm both the **Nimbus Hub 4** 12V DC barrel plug and the **Nimbus Fibre ONT** power brick are plugged directly into switched-on wall sockets rather than overloaded multi-way surge strips.
2. **WAN Ethernet Patch Lead:** Check the red-booted Cat6 Ethernet cable linking `PORT 1` on the **Nimbus Fibre ONT** to the red `WAN` port on the rear of the **Nimbus Hub 4**. Both RJ45 clips must click firmly into place.
3. **Optical Fibre Safety Warning:** Never ask the customer to unplug, twist, or clean the green angled `SC/APC` optical fibre connector entering the bottom of the **Nimbus Fibre ONT**, and never look into an open fibre connector. Verify only that the white external fibre lead is not sharply pinched, kinked, or chewed.
4. **Placement and Overheating:** Ensure the **Nimbus Hub 4** stands upright on an open shelf at waist height, with at least 15 cm of airflow clearance around the top and side vents. Do not stack set-top boxes on top of the hub, tuck it behind a radiator, or enclose it inside a metal media cabinet; thermal throttling causes intermittent Wi-Fi radio resets and packet drops.

## Step 4: Nimbus Hub 4 and Nimbus Fibre ONT LED Status Reference

Use this complete status table whenever interpreting `check_router_status` telemetry or a customer's description of indicator lights:

| Indicator Light | Solid Green | Flashing Green | Flashing Amber | Flashing White | Solid Red | Off |
| --- | --- | --- | --- | --- | --- | --- |
| **Nimbus Hub 4 — Power** | Normal mains power and booted OS (`power_solid_green`) | Booting up after power-on (wait up to 3 minutes) | Thermal warning or undervoltage on DC adapter; check airflow and power brick | **Firmware update in progress** (`firmware_updating=true`) — **DO NOT unplug or reset** | Internal Hub 4 hardware self-test fault | No mains power, rear rocker switch off, or failed PSU |
| **Nimbus Hub 4 — Broadband** | Active WAN session authenticated and online (`broadband_solid_green`) | Establishing IP/PPPoE session over WAN link (wait 2–3 minutes) | Physical WAN link degraded or retrying authentication (`broadband_flashing_amber`) | **Firmware update / modem DSP flash active** — **DO NOT interrupt power** | WAN session down; no carrier from ONT or authentication rejected (`broadband_solid_red`) | Hub powered off or red `WAN` Ethernet cable unplugged |
| **Nimbus Hub 4 — Wi-Fi** | Dual-band 2.4 GHz & 5 GHz radios active (`wifi_solid_green`) | Normal wireless client data activity or WPS pairing window | Radio channel radar/DFS scan or high local co-channel interference | Applying wireless radio configuration update | Wi-Fi radio hardware fault | Wi-Fi radios disabled via hub schedule or hub powered off |
| **Nimbus Fibre ONT — PON** | Registered on Nimbus optical splitter with normal light levels | Ranging and registering serial number with exchange OLT | Optical receive power marginal (high attenuation on drop fibre) | ONT firmware image download from OLT — do not power off | Registration rejected by exchange OLT | ONT powered off or no optical carrier detected |
| **Nimbus Fibre ONT — LOS** | Not used on LOS indicator (normal healthy state is **Off**) | Not used on LOS indicator | Not used on LOS indicator | Not used on LOS indicator | **Complete loss of optical signal** (`solid_red`) — broken drop fibre, cabinet splice break, or dark OLT port *(note: intermittent `flashing_red` indicates severe optical power fluctuation / failing splice)* | **Normal healthy optical signal** (`off` — light levels within spec) |

### Key LED Combinations

- **Hub 4 Power `flashing_white` or Broadband `flashing_white` (`firmware_updating=true`):** Automated Nimbus Hub 4 firmware installation is running. Under `SOP-R4`, **never** instruct the customer to power-cycle or factory-reset the hub; wait 10 minutes for completion.
- **Hub 4 Broadband `solid_red` + ONT `LOS` `solid_red` or `flashing_red`:** Optical signal from the street cabinet to the premises ONT is lost or severely degraded. If postcode area status is `operational`, walk through the `KB-002` ONT + Hub 4 ordered soft restart once; if `LOS` remains red (`outcome="unresolved"`), the fault requires an external/premises engineer under `SOP-R6`.
- **Hub 4 Broadband `solid_red` + ONT `PON` `solid_green` + ONT `LOS` `off`:** Optical path to the ONT is healthy; the break is between the ONT `PORT 1` and Hub 4 `WAN` port, or a stuck Hub 4 WAN session. Check the red Cat6 WAN cable and perform a 30-second soft restart (`KB-002`).
