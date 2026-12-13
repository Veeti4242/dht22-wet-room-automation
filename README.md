# Sauna extraction fan automation – Raspberry Pi Pico 2 W

A DHT22 sensor measures humidity and temperature in a sauna / shower room, and a Pico 2 W switches the extraction fan with a relay. The readings go over Wi-Fi with MQTT to Home Assistant (with InfluxDB and Grafana for history). The fan control runs on the Pico itself, so it keeps working without Wi-Fi, MQTT or the server.

![Home Assistant dashboard](docs/dashboard.png)

## How it works

- Reads the sensor every 30 s.
- **Fan on** when RH ≥ 60 % **or** temperature ≥ 31 °C. **Fan off** when RH ≤ 55 % **and** temperature ≤ 30 °C. The temperature trigger keeps the fan running while a warm room dries.
- **Self-recovery:**
  - an 8 s watchdog reboots the Pico if the code hangs
  - the sensor is power-cycled after 5 failed reads
  - the fan turns off after 5 min of sensor failure
  - the fan state survives reboots
  - the Pico reboots if nothing has been published for 1 h (then 2 h, 4 h … up to 24 h)
- MQTT topics: `pico/dht22/humidity`, `pico/dht22/temperature` and `pico/dht22/status` (`online` / `sensor_error` / `offline`).

![IoT pipeline](docs/pipeline.png)

## Wiring

| Pico 2 W          | Connect to                                  |
| ----------------- | ------------------------------------------- |
| GPIO26 (pin 31)   | DHT22 VCC + 4.7 kΩ pull-up                  |
| GPIO27 (pin 32)   | DHT22 SIGNAL                                |
| GND (pin 38)      | DHT22 GND                                   |
| GPIO17 (pin 22)   | relay module SIGNAL (2N2222A + 1N4007)      |
| VBUS 5 V (pin 40) | relay module 5 V                            |
| GND (pin 23)      | relay module GND                            |

The DHT22 is powered from GPIO26 so the code can power-cycle it. The [schematic](schematics/) still shows the older wiring with VCC on 3V3. The fan runs on mains voltage, so get the mains side done by someone qualified.

![Wiring diagram](docs/wiring.png)

## Setup

1. Flash MicroPython for the **Pico 2 W** ([micropython.org](https://micropython.org/download/)): hold BOOTSEL, plug in USB and copy the `.uf2` file to the drive that appears.
2. Copy `secrets.example.py` to `secrets.py` and fill in your Wi-Fi and MQTT details.
3. Upload the code:
   ```bash
   mpremote mip install umqtt.simple
   mpremote cp main.py secrets.py :
   ```
4. In Home Assistant, install the **Mosquitto broker** add-on and the **MQTT** integration.

The thresholds and pins are set at the top of `main.py`. Set `ENABLE_WATCHDOG = False` while developing, or the Pico resets ~8 s after you stop the code.

## Tests

The code was tested in a host simulation: 6 runs of 182 days each with power cuts, network faults and sensor faults. Across 3.1 million fan decisions it never broke the fan rules. See [docs/TEST_REPORT.md](docs/TEST_REPORT.md).

