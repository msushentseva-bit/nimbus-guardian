---
doc_id: RB-005
category: runbook
fault_code: HIGH_LATENCY
title: Runbook RB-005 — High Latency, Ping Spikes, Jitter, and Packet Loss
version: "1.0"
is_in_home_issue: false
---

# Symptoms

- Real-time applications (online gaming, interactive video calls, remote desktop) suffer 120–250 ms ping spikes, jitter, voice delay, or rubberbanding even though basic web browsing stays connected.
- **Nimbus Hub 4** Broadband LED normally remains `solid_green`.

## Diagnostic Steps

1. **Check Area Status First (`SOP-R1`):** Run `lookup_area_network_status(postcode_area)` to check for `congestion_peak_hours` or `exchange_maintenance` routing reroutes. If an area incident explains the latency, share `customer_message` verbatim and exact `estimated_restoration`.
2. **Check Router Telemetry (`SOP-R3`):** Call `check_router_status(customer_id)` to verify `wan_link` state, `uptime_hours`, and `firmware_updating=false`.
3. **Isolate Wired Line Latency vs. Wi-Fi Contention (`KB-001` Step 2):** Ask whether ping spikes persist when connected directly to **Nimbus Hub 4** yellow Gigabit Ethernet (`LAN 1`–`LAN 4`). Wi-Fi radio contention causes local jitter that disappears over Ethernet, whereas interleaving or upstream contention affects Ethernet too.

## Safe Customer Checks

- Test with a wired Cat6 Ethernet cable directly into the **Nimbus Hub 4** (`record_diagnostic_step(step="wired_check", ...)` if performed).
- Pause large upstream cloud backups, torrent seeding, or 4K livestreams on other household devices to rule out upstream bufferbloat.
- If `uptime_hours` is very high (> 720 hours) or NAT state appears congested and `firmware_updating=false`, run a **30-second soft restart** (`KB-002` Section A) to clear packet queues. Never factory-reset before a soft restart (`SOP-R4`).

## Proposed Line Remediation

- When `safe_to_remediate` is `true`, call `propose_line_remediation(customer_id, "HIGH_LATENCY")` to propose **switching the subscriber line profile from deep interleaving to low-latency fast-path framing** (reduces first-hop RTT by roughly 8–15 ms).
- Inform the customer that if an operator applies this proposal, the **Nimbus Hub 4** will briefly resync for around 60 seconds. Never state that the profile change has already been applied.
- When `safe_to_remediate` is `false` (`SOP-R2`), remote profile changes are blocked — escalate to network engineering without proposing workarounds.

## When to Escalate

- **Network Engineering Escalation (`SOP-R2`):** When `safe_to_remediate` is `false`.
- **Operator-Approved Home Engineer (`SOP-R6`, `KB-003`):** Only if wired Ethernet packet loss persists in a clean `operational` area (`outage_checked=true`, `safe_to_remediate=true`), `check_router_status` shows `wan_link="degraded"` or optical `flashing_red` LOS, and a 30-second `soft_restart` has been recorded as `unresolved`.
