# DHT22 Lohja firmware: test report

| | |
| --- | --- |
| Revision 1 | Build `212f79c` ("added temperature hysteresis"), tested 2026-11-21. Findings only, nothing fixed. |
| Revision 2 | Same build plus fixes for **H1, M1, M2** (uncommitted working copy), re-tested 2026-11-21 with all of revision 1's tests plus 10 new ones. |
| Method | Host simulation: the real `main.py` and `umqtt/simple.py` run on CPython against simulated `machine`, `network`, `dht`, `socket`, `time`, `gc` modules, a simulated Mosquitto broker, a simulated room and a simulated flash filesystem. Virtual clock, so six months take about a minute. |

## Verdict (revision 2)

**The fan-control job is solid, and the three serious recovery gaps are closed.**
Across six independent 182-day runs (3.14 million fan decisions with sensor
noise, read failures, garbage readings, power cuts and network faults) the relay
never contradicted the documented rules, which now include "the on/off memory
survives a reboot". There were no crashes, no watchdog resets, no hangs and no
socket leaks, and every gap in the data was caused by an injected fault.

- **H1** is fixed in code but **only works after the rewiring**: until the DHT22
  supply moves from 3V3 to GPIO26 a latch-up is still permanent. See the wiring
  notes.
- **M1** fixed: a stuck network stack now gets rebooted after 60 min, with the wait
  doubling after each reboot that doesn't help.
- **M2** fixed: the fan's on/off memory is saved to flash and restored at boot.
- **M3 and all Low items are still open** (not in scope of this fix).

## Severity scale

| Severity | Meaning |
| --- | --- |
| **High** | Can stop the fan or the data permanently without someone on site. |
| **Medium** | Wrong fan behaviour for minutes to hours, or a designed safety net that doesn't work. |
| **Low** | Brief or cosmetic effects: a missed reading, a relay click, a short `offline` blip. |
| **Info** | Behaviour to be aware of; not a defect. |

## Findings

Line numbers refer to the revision 2 `main.py`.

| ID | Severity | Status | Summary | Where |
| --- | --- | --- | --- | --- |
| H1 | **High** | **Fixed in code, needs rewiring** | DHT22 latch-up was permanent; now power-cycled via GPIO26 | lines 46, 174–186 |
| M1 | **Medium** | **Fixed** | 60-min "nothing published, reboot" safety net could never fire | lines 478–521 |
| M2 | **Medium** | **Fixed** | Fan on/off memory was lost on every reboot | lines 224–267, 301, 571–573 |
| M3 | **Medium** | Open | Temperature band 24–26 °C sits on normal summer room temperature: fan ~40 % ON in summer, 100 % in a heat wave | lines 68–69 |
| L1 | Low | Open | MQTT packet ID wraps every ~7.6 days: ~30 s `offline` in Home Assistant | `umqtt.simple` + QoS 1 |
| L2 | Low | Open | Checksum-valid garbage inside the valid range passes: one 30 s fan run, bogus value in Home Assistant | line 197 |
| L3 | Low | Open (changed) | Wrong MQTT password or missing config value: radio reset every ~2 min, now also reboots (1 h, 2 h, 4 h …) | lines 126, 534–537 |
| L4 | Low | Open (changed), unverified | Router gone: radio re-initialised ~960×/day, plus one reboot a day after the first day | lines 371–372 |
| L5 | Low | Improved | Every reboot switches a running fan off for ~1–2 s; it is now switched back on before the first reading | boot sequence |
| L6 | Low | Open | No reset-cause or persistent log; field failures can't be diagnosed afterwards | `main()` |
| L7 | Low | Open | MQTT topics `pico/dht22/*` shared with the SHT41 and DHT21 projects | lines 56–58 |
| I1 | Info | — | Fan stop time after sauna drying varies by up to ~20 min, decided by ±0.2 °C noise | — |
| I2 | Info | — | Active-low relay setting not hardware-checked for boot glitches | lines 74, 80 |
| I3 | Info | Open | Cosmetic: duplicated `if fan_on != previous_state` blocks (303, 311); `b"@"` would read better as `b"\x40"` (122) | — |
| I4 | Info | New | Long outages now cost a few reboots (each ~2 s of fan interruption) | M1 fix |
| I5 | Info | New | After a long power-off, a saved "fan ON" is restored if the value is still in the band | M2 fix |
| I6 | Info | New | State file written ~6–8 times a day | M2 fix |

---

### H1. DHT22 latch-up (High): fixed in code, needs rewiring

**Problem (revision 1):** a latched-up DHT22 only recovers when its supply is
cut. With VCC on 3V3, nothing could do that. The fan was forced off after 5 min
and stayed off until someone unplugged the Pico.

**Fix:**
- `DHT_POWER_PIN = 26`: the DHT22 is powered from GPIO26, physical pin 31,
  next to the data pin GPIO27.
- After every 5 failed reads the code turns the supply off for 3 s, then on, and
  waits 2 s.
- During the off time the data line is driven low. Otherwise the sensor can keep
  running on current fed in through its data pin and its pull-up.

**Verification:**

| Test | Wiring | Result |
| --- | --- | --- |
| H1a | VCC on GPIO26 (as the code expects) | Recovers, data back after **2.5 min** |
| H1b | VCC still on 3V3 (not rewired yet) | Never recovers; fan off after 5 min, `sensor_error`, same as revision 1 |
| H1c | VCC on GPIO26 but the module's pull-up resistor still goes to 3V3 | **Never recovers**: the sensor stays powered through the data line |
| H1d | VCC on GPIO26, code without the "data line low" step | **Never recovers**, for the same reason |
| Soaks 5 and 6 | VCC on GPIO26 | All 4 random latch-ups recovered, about 3 min of missing data each |

H1c and H1d depend on a modelling assumption (a DHT22 can be powered through its
data line), which is well known but not measured here.

**Wiring notes for the rewire:**
1. Move the DHT22 **VCC** wire from 3V3 to **GPIO26 (pin 31)**. GND and data
   (GPIO27, pin 32) stay as they are.
2. If there is an external pull-up resistor between data and VCC (a bare 4-pin
   sensor, or a module with a resistor on the board), it must go to the
   **switched** supply (GPIO26), not to 3V3.
3. The DHT22 draws ~1.5 mA, well within what a GPIO can supply. Don't power
   anything else from GPIO26.

**Until you rewire:** the code is harmless. GPIO26 just drives an unconnected
pin, and the behaviour is exactly as in revision 1.

---

### M1. Reboot safety net (Medium): fixed

**Problem (revision 1):** the reboot after 60 min with nothing published could
never happen. Each radio reset made the next cycle look like "no network", which
reset the timer. A network stack that only a reboot could fix (test E1) left
reporting dead **forever**.

**Fix:**
- Time since the last successful publish is added up every cycle, whatever the
  cause (Wi-Fi, broker, stuck stack). Adding up short steps avoids the
  `ticks_ms` wrap-around.
- If it exceeds the limit, the Pico reboots. The reboot check runs outside the
  network error handler, so a failing network path can't skip it.
- The limit doubles after each reboot that doesn't bring the data back: 1 h,
  2 h, 4 h, 8 h, 16 h, then every 24 h. The count is saved to flash and reset by
  the first successful publish.

**Verification:**

| Test | Before | After |
| --- | --- | --- |
| E1: stack wedged, only a reboot fixes it | Data **never** back, 0 reboots | Reboot after 60 min, data back |
| M1a: router gone 7 days, fan running | — | 10 reboots (at 1, 3, 7, 15, 31, 55, 79, 103, 127, 151 h); fan off 20 s in total; reconnects in 0.1 min |
| M1b: HAOS down 12 h, Wi-Fi up | 0 reboots | Reboots at 2, 4, 8 h (outage started at 1 h); data back in 0.1 min |
| E9: no Wi-Fi for 45 days | 0 reboots | 48 reboots (capped at 1 per day); reconnects in 0.1 min |
| Soaks (6 × 182 days) | only injected power cuts | 4–9 extra reboots per run during the long HAOS outages; no data gaps without an injected fault |

---

### M2. Fan memory lost on reboot (Medium): fixed

**Problem (revision 1):** after any reboot both triggers started as "not
active". With the value between its ON and OFF levels, a running fan stayed off.
In test E4 that was 60 min.

**Fix:**
- `humidity_demand` and `temperature_demand` are saved in `fan_state.json`
  whenever they change.
- At boot they are loaded and, if either was active, the relay is switched on
  before the first measurement.
- Writes go to a temporary file followed by a rename, so a power cut during a
  write leaves the previous file intact. A missing or corrupt file means
  "both off", which was the old behaviour.

**Verification:**

| Test | Before | After |
| --- | --- | --- |
| E4: power cut while fan ON, RH 57 % | Fan **off 60 min** | Fan off ~2 s (the reboot itself) |
| M2c: 3 power cuts in 30 min, RH in band | — | 6 s off in total |
| M2a: corrupt `fan_state.json` | — | Ignored; fan follows the reading |
| M2b: half-written `.tmp` left by a power cut | — | Old file used, fan restored ON |
| Soaks: independent rule check, incl. memory across reboots | 0 mismatches | 0 mismatches / 3,144,938 |

---

### M3. Temperature band overlaps summer room temperature (Medium): open

`TEMPERATURE_ON = 26` / `TEMPERATURE_OFF = 24`. Summer soaks: fan ON **40–43 %**
of the time (winter 7–8 %). A 27 °C heat wave: 100 %. While the room sits inside
the band, a single noisy reading at the edge decides the fan for hours: up to
12.4 h of disagreement with a noise-free reference. The temperature trigger can't
tell "sauna door open" from "warm day". Unchanged in revision 2.

### L1. MQTT packet ID wraps every ~7.6 days (Low): open

`umqtt.simple` never wraps its packet ID. After 65,535 QoS 1 publishes (7.59
days of one connection) it sends ID 0, Mosquitto drops the client and publishes
`offline`, and the Pico reconnects on the next cycle. Seen at days 7.59, 15.17
and 22.76 (E13), and 1–3 times per soak. *Modelled on Mosquitto's handling of
ID 0; confirm on the real broker.*

### L2. In-range garbage readings pass validation (Low): open

The range check rejects impossible values, but a checksum-valid wrong reading
inside the range (63 %, 99.9 %, 0.0 % RH, 25.5 °C …) is accepted. E7, 1 %
garbage (pessimistic): 22 spurious 30-second fan runs in 2 days.

### L3. Config or credential errors (Low): open, behaviour changed

A rejected MQTT password or a missing `MQTT_PORT`/`MQTT_USERNAME`/
`MQTT_PASSWORD` makes every MQTT attempt fail, so the radio is reset every ~2 min.
With the M1 fix it now also **reboots** on the backoff schedule: E2, 6 h of
rejected credentials, gave 2 reboots. The fan is unaffected. When you rotate the
MQTT password, update the Pico and the broker together.

### L4. Radio churn while the router is gone (Low): open, unverified

The radio is reset every 90 s (E9: 43,152 resets in 45 days), and since the M1
fix there is also one reboot a day after the first day. Correct in the
simulation; how the real CYW43 chip copes with that many re-inits is unknown.

### L5. Reboots blip a running fan off (Low): improved

The GPIO goes low during a reset, which can't be avoided. Since M2 the relay is
switched back on at the very start of `main()`, so the off time is just the reset
and import time (~1–2 s).

### L6. No diagnosis possible after a field failure (Low): open

Nothing records why or when the Pico rebooted (`machine.reset_cause()`), how
many radio resets or backoff reboots happened, or the uptime. `fan_state.json`
now holds the backoff count, which helps a little.

### L7. Shared MQTT topics (Low): open

`pico/dht22/temperature|humidity|status` are also used by `SHT41/main.py` and
`DHT21/main.py`.

### I1–I3

Unchanged from revision 1: fan stop timing after sauna drying depends on noise
(up to ~20 min); the active-low relay setting is not hardware-checked; two
cosmetic items.

### I4. Long outages now cost a few reboots (Info, new)

The price of the M1 fix: about 4–9 reboots per 6 months in the soaks, all during
multi-hour HAOS outages. Each one interrupts a running fan for ~2 s, and the
on/off memory survives (M2).

### I5. Saved "fan ON" restored after a long power-off (Info, new)

The Pico has no clock that survives a power cut, so it can't tell how old
`fan_state.json` is. If the Pico was unplugged for days and the room is inside the
band when it comes back, the fan restarts and runs until the value leaves the band.
Outside the band, the first reading decides as usual.

### I6. Flash writes (Info, new)

`fan_state.json` was written 1,147–1,473 times per 182-day soak (6–8 a day).
The Pico's littlefs filesystem spreads writes across the flash, so wear is
negligible.

---

## What passed (revision 2)

| Area | Result |
| --- | --- |
| Fan decisions vs. independent reimplementation of the rules (incl. memory across reboots) | **0 mismatches / 3,144,938** (6 × 182 days) |
| Original 22-scenario recovery suite | 21 / 22 pass; #6 (latch-up with VCC on 3V3) fails as expected until rewired, the rewired case H1a passes |
| Fan control without network, without `secrets.py`, without `umqtt` | Correct |
| Relay chatter near thresholds (E6a–c) | 1–2 switches per day |
| Data delivery, 6 months with faults | 99.19–99.38 %, **0 unexplained gaps** |
| Recovery from router/Wi-Fi/HAOS faults, Wi-Fi chip wedge, hung broker, stuck stack | All recover |
| Watchdog margin, worst case | Longest gap between feeds 3.0 s of 8.0 s |
| `ticks_ms` wrap-around (14× per 6 months, 3.6× in the 45-day outage) | No timer failures |
| Sockets open at once | Never more than 1 |
| Measurement cadence | 30 s, max 31 s |

## Soak runs (182 days each, revision 2)

| Run | Profile | Sensor power pin | Data delivered | Fan ON | Switches/day | Resets (power cut + outage reboot) | State-file writes | Rule mismatches |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | winter | no | 99.19 % | 7.6 % | 3.0 | 3 + 9 | 1,249 | 0 |
| 2 | winter | no | 99.28 % | 6.7 % | 2.8 | 8 + 7 | 1,147 | 0 |
| 3 | summer | no | 99.23 % | 42.4 % | 2.9 | 3 + 9 | 1,473 | 0 |
| 4 | summer | no | 99.38 % | 43.3 % | 2.8 | 3 + 4 | 1,425 | 0 |
| 5 | winter | yes | 99.21 % | 7.8 % | 2.9 | 6 + 8 | 1,225 | 0 |
| 6 | summer | yes | 99.31 % | 40.3 % | 2.9 | 5 + 5 | 1,383 | 0 |

Each run has an indoor climate model (daily cycle, seasonal trend, morning
showers, ~3 sauna evenings a week with the door left open to dry 70 % of the
time, heat waves in summer) and 82–108 random faults. The sensor has ±0.2 noise,
rounding to 0.1, 0.5 % failed reads and 0.02 % checksum-valid garbage.

Fault types (average interval): Wi-Fi drop 1–20 min (4 d), router reboot (30 d),
HAOS restart 2–8 min (10 d), HAOS power loss with no TCP reset 0.5–6 h (60 d),
Wi-Fi chip wedge (30 d), Pico power cut (45 d), one-off driver exception (20 d),
one 12 h HAOS outage with Wi-Fi up, DHT22 latch-up (40 d, runs 5–6 only).

## Targeted tests

| ID | Scenario | Rev 1 | Rev 2 |
| --- | --- | --- | --- |
| E1 | Network stack wedged, only a reboot fixes it | Data never back | Reboot at 60 min, data back |
| E2 | MQTT credentials rejected 6 h | 180 radio resets | + 2 backoff reboots; back 0.1 min after fix |
| E3 | `MQTT_PORT` missing | Radio resets forever | + backoff reboots; fan fine |
| E4 | Power cut, fan ON, RH 57 % | Fan off 60 min | Fan off ~2 s |
| E5 | Power cut, RH 70 % | Fan off ~2 s | Fan off ~2 s |
| E6a–c | Values wander near 60 %, 55 %, 26 °C | 1–2 switches/day | same |
| E7 | 1 % garbage readings | 22 spurious fan runs / 2 days | same (L2) |
| E8 | 27 °C for 5 days | Fan ON 100 % | same (M3) |
| E9 | No Wi-Fi 45 days | Reconnects; 0 reboots | Reconnects; 48 reboots |
| E10 / E10b | Hung broker (+ sensor power-cycling) | Recovers; margin 5.0 s | Recovers; 1 reboot; margin 5.0 s |
| E11a/b | Sensor dies, failure policy `None` / `True` | Fan stays ON | same |
| E12 | Boot without Wi-Fi | 30 s cadence | same |
| E13 | 30 clean days | ID-0 drops at 7.59 / 15.17 / 22.76 d | same (L1) |
| H1a–d | Latch-up, four wiring variants | — | See H1 |
| M1a–b | Router gone 7 days; HAOS down 12 h | — | See M1 |
| M2a–c | Corrupt / half-written state file; repeated power cuts | — | See M2 |

## Limitations of this testing

- **Not run on the Pico.** CPython stands in for MicroPython. MicroPython
  compile-compatibility was not checked: no `mpy-cross` is installed. Things
  used by the fixes that only exist on MicroPython: `Pin.init()`, `os.rename`
  over an existing file on littlefs, and the `json` module (all standard there).
- **Memory:** heap fragmentation and `MemoryError` over months can't be
  measured in the simulation.
- **Hardware:** the CYW43 Wi-Fi chip, lwIP timing, the DHT22 driver and its
  latch-up/back-powering behaviour, and GPIO levels during reset are simulated
  from their documented behaviour, not measured.
- **Broker:** Mosquitto's reaction to packet ID 0 and keep-alive handling are
  modelled from the protocol.
- The noise-free reference used for "fan wrong" times can't tell sensor noise
  from bad decisions near a threshold. Bad decisions were ruled out separately
  by the independent rule check.

## Before deploying revision 2

1. Rewire the DHT22 VCC to GPIO26 (see H1 wiring notes).
2. Upload `main.py`. `fan_state.json` is created on the Pico automatically.
3. On the bench, unplug the DHT22's VCC wire for a moment while the Pico runs.
   Within ~2.5 min the log should show `Power-cycling DHT22` and readings
   should resume.
