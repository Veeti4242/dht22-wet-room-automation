# Fan control is the primary job and must never depend on the network.
# Wi-Fi/MQTT is optional reporting: if secrets.py or umqtt is missing, the
# router or Home Assistant is down, or the network code fails in any way,
# the humidity -> fan loop keeps running.

import dht
import gc
import json
import machine
import os
import time

# =========================================================
# CONFIG
# =========================================================

MEASUREMENT_INTERVAL_MS = 30_000  # 30s, fixed cadence regardless of network
WIFI_TIMEOUT_MS = 60_000  # reset the Wi-Fi radio if not connected within 60s
WIFI_CONNECT_WAIT_MS = 10_000  # max wait for Wi-Fi in one cycle (first boot only)
MQTT_SOCKET_TIMEOUT_S = 3  # every blocking socket call must stay under the watchdog
MQTT_FAILS_BEFORE_WIFI_RESET = 3  # Wi-Fi "connected" but broker unreachable
# Reboot if nothing has reached the broker for this long, whatever the cause
# (wedged Wi-Fi chip or network stack, or simply no router/HAOS). Each further
# reboot without a successful publish doubles the wait, up to the maximum, so a
# long outage costs only a handful of reboots. The fan state survives reboots.
MAX_NO_PUBLISH_MS = 60 * 60_000  # 60 min before the first reboot
MAX_NO_PUBLISH_BACKOFF_MS = 24 * 60 * 60_000  # never wait longer than 24 h

# Fan on/off memory and reboot backoff are kept here so they survive reboots
# and power cuts. Written only when they change (a few times a day).
STATE_FILE = "fan_state.json"

# Watchdog reboots the Pico if the program hangs or crashes. It cannot be
# stopped once started: with it on, the Pico resets ~8s after you press Ctrl-C
# in the IDE. Set to False while developing on USB.
ENABLE_WATCHDOG = True
WATCHDOG_TIMEOUT_MS = 8_000  # RP2040 max is 8388 ms

# DHT22 can latch up and only recovers when its power is cut. A reset of the
# Pico does not cut the 3V3 rail, so the DHT22 VCC must be wired to this GPIO
# (not to 3V3) and the code power-cycles the sensor when it keeps failing.
# GPIO26 is physical pin 31, right next to the data pin GPIO27 (pin 32).
# If the module has an external pull-up resistor, it must go to this pin too,
# not to 3V3, or the sensor stays powered through the data line.
# Set to None only if the sensor is still powered from 3V3.
DHT_POWER_PIN = 26
SENSOR_FAILS_BEFORE_POWER_CYCLE = 5  # 5 x 30s = 2.5 min

# What the fan does when the sensor has been failing for a while: False = off,
# True = on, None = keep the last state.
FAN_STATE_ON_SENSOR_FAILURE = False
SENSOR_FAILS_BEFORE_FAN_FAILSAFE = 10  # 10 x 30s = 5 min

CLIENT_ID = b"pico-dht22-lohja"  # must be unique per broker

TEMPERATURE_TOPIC = b"pico/dht22/temperature"
HUMIDITY_TOPIC = b"pico/dht22/humidity"
STATUS_TOPIC = b"pico/dht22/status"

# The fan runs while EITHER trigger asks for it, and stops only when both are
# below their OFF level. Each trigger has its own hysteresis band.
HUMIDITY_ON = 60  # % RH
HUMIDITY_OFF = 55

# Temperature backup trigger. A warm room (e.g. sauna door left open to dry)
# lowers relative humidity even though the air still holds a lot of water, so
# RH alone would switch the fan off too early. Set both to None to disable.
TEMPERATURE_ON = 31  # C
TEMPERATURE_OFF = 30

DHT_DATA_PIN = 27
FAN_OUTPUT_PIN = 17

FAN_RELAY_ACTIVE_HIGH = True

# =========================================================
# HARDWARE (set up before anything network-related can fail)
# =========================================================

fan_output = machine.Pin(  # rele -> fan
    FAN_OUTPUT_PIN,
    machine.Pin.OUT,
    value=0 if FAN_RELAY_ACTIVE_HIGH else 1,
)

if DHT_POWER_PIN is not None:
    dht_power = machine.Pin(DHT_POWER_PIN, machine.Pin.OUT, value=1)
else:
    dht_power = None

# Internal pull-up as a fallback; a bare DHT22 still needs an external 4.7-10k.
dht_data = machine.Pin(DHT_DATA_PIN, machine.Pin.IN, machine.Pin.PULL_UP)
sensor = dht.DHT22(dht_data)

wdt = None


def log(message):
    try:
        print(message)
    except Exception:
        pass


# =========================================================
# OPTIONAL NETWORK MODULES
# =========================================================

network_enabled = True

try:
    import network
    import secrets
    from umqtt.simple import MQTTClient as SimpleMQTTClient

    class MQTTClient(SimpleMQTTClient):
        def wait_msg(self):
            # This sensor only publishes, so the only expected reply is PUBACK.
            # Keep the socket timeout: the library's wait_msg disables it,
            # which could block forever.
            reply = self.sock.read(1)
            if reply != b"@":
                raise OSError("Missing or unexpected MQTT acknowledgement")
            return 0x40

    secrets.WIFI_SSID, secrets.WIFI_PASSWORD, secrets.HAIP  # fail early if missing
    wifi = network.WLAN(network.STA_IF)

except Exception as error:
    log("Network disabled, running fan control only: {}".format(error))
    network_enabled = False
    wifi = None


def feed():
    if wdt is not None:
        wdt.feed()


def sleep_ms(duration_ms):
    # Sleep in short chunks so the watchdog keeps getting fed.
    deadline = time.ticks_add(time.ticks_ms(), duration_ms)
    while True:
        feed()
        remaining = time.ticks_diff(deadline, time.ticks_ms())
        if remaining <= 0:
            return
        time.sleep_ms(min(remaining, 1000))


def set_fan(is_activated):
    if FAN_RELAY_ACTIVE_HIGH:
        fan_output.value(1 if is_activated else 0)
    else:
        fan_output.value(0 if is_activated else 1)


def fan_is_on():
    pin_value = fan_output.value()

    if FAN_RELAY_ACTIVE_HIGH:
        return pin_value == 1
    else:
        return pin_value == 0


# =========================================================
# TAKE MEASUREMENT
# =========================================================

sensor_fail_count = 0


def power_cycle_sensor():
    if dht_power is None:
        return

    log("Power-cycling DHT22")
    # Drive the data line low while the supply is off; with the pull-up left on
    # the sensor would keep running on current through its data pin.
    dht_data.init(machine.Pin.OUT, value=0)
    dht_power.value(0)
    sleep_ms(3_000)
    dht_power.value(1)
    dht_data.init(machine.Pin.IN, machine.Pin.PULL_UP)
    sleep_ms(2_000)  # DHT22 needs time after power-up before the first read


def take_measurement():
    global sensor_fail_count

    try:
        sensor.measure()
        temperature = sensor.temperature()
        humidity = sensor.humidity()

        if not (-40 <= temperature <= 80 and 0 <= humidity <= 100):
            raise ValueError("out of range: {} C {}%".format(temperature, humidity))

    except Exception as error:
        sensor_fail_count += 1
        log("Sensor error ({} in a row): {}".format(sensor_fail_count, error))

        if sensor_fail_count % SENSOR_FAILS_BEFORE_POWER_CYCLE == 0:
            power_cycle_sensor()

        return None, None

    sensor_fail_count = 0
    log("Temp: {:.1f} C  Humidity: {:.1f}%".format(temperature, humidity))
    return temperature, humidity


# =========================================================
# HUMIDITY -> FAN
# =========================================================


# =========================================================
# PERSISTENT STATE (survives reboots and power cuts)
# =========================================================


def load_state():
    try:
        with open(STATE_FILE) as f:
            state = json.loads(f.read())
        if isinstance(state, dict):
            return state
    except Exception:
        pass
    return {}


def save_state():
    # Write to a temp file and rename, so a power cut mid-write never leaves a
    # corrupt file (rename is atomic on the Pico's littlefs).
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write(json.dumps(state))
        try:
            os.rename(tmp, STATE_FILE)
        except OSError:  # filesystems that refuse to rename over a file
            os.remove(STATE_FILE)
            os.rename(tmp, STATE_FILE)
    except Exception as error:
        log("Could not save state: {}".format(error))


def set_state(**values):
    changed = False
    for key, value in values.items():
        if state.get(key) != value:
            state[key] = value
            changed = True
    if changed:
        save_state()


state = load_state()

# Hysteresis memory restored from flash: if the fan was running because of
# humidity or temperature before a reboot, it keeps running while the value is
# still between the ON and OFF levels.
humidity_demand = bool(state.get("humidity_demand", False))
temperature_demand = bool(state.get("temperature_demand", False))


def hysteresis(value, demand, on_level, off_level):
    if on_level is None or off_level is None:
        return False
    if value >= on_level:
        return True
    if value <= off_level:
        return False
    return demand  # between the levels: keep the previous decision


def update_humidity_output(humidity, temperature=None):
    global humidity_demand, temperature_demand

    previous_state = fan_is_on()
    fan_on = previous_state

    if humidity is None or temperature is None:
        if (
            FAN_STATE_ON_SENSOR_FAILURE is not None
            and sensor_fail_count >= SENSOR_FAILS_BEFORE_FAN_FAILSAFE
        ):
            fan_on = FAN_STATE_ON_SENSOR_FAILURE
            humidity_demand = temperature_demand = fan_on
    else:
        humidity_demand = hysteresis(
            humidity, humidity_demand, HUMIDITY_ON, HUMIDITY_OFF)
        temperature_demand = hysteresis(
            temperature, temperature_demand, TEMPERATURE_ON, TEMPERATURE_OFF)
        fan_on = humidity_demand or temperature_demand

    set_fan(fan_on)
    set_state(humidity_demand=humidity_demand, temperature_demand=temperature_demand)

    if fan_on != previous_state:
        reasons = []
        if humidity_demand:
            reasons.append("humidity")
        if temperature_demand:
            reasons.append("temperature")
        log("Fan reason: {}".format(", ".join(reasons) or "none"))

    if fan_on != previous_state:
        log("Fan changed to: {}".format("ON" if fan_on else "OFF"))


# =========================================================
# CONNECT WIFI
# =========================================================

wifi_attempt_started = None
wifi_ever_connected = False


def start_wifi():
    global wifi_attempt_started

    try:
        wifi.active(True)

        try:  # power saving drops connections on the CYW43 chip
            wifi.config(pm=getattr(network.WLAN, "PM_NONE", 0xA11140))
        except Exception:
            pass

        log("Starting Wi-Fi connection...")
        wifi.connect(secrets.WIFI_SSID, secrets.WIFI_PASSWORD)

    except Exception as error:
        log("Wi-Fi connection attempt failed: {}".format(error))

    wifi_attempt_started = time.ticks_ms()


def reset_wifi():
    global wifi_attempt_started

    log("Resetting Wi-Fi radio")

    for step in (wifi.disconnect, lambda: wifi.active(False)):
        try:
            step()
        except Exception:
            pass

    sleep_ms(1_000)
    wifi_attempt_started = None


def connect_wifi():
    global wifi_ever_connected, wifi_attempt_started

    if wifi.isconnected():
        # Forget the old attempt time: ticks_ms wraps every ~12.4 days, so a
        # timestamp from days ago would make ticks_diff() go negative and the
        # next drop would never trigger a reconnect.
        wifi_attempt_started = None
        return True

    if wifi_attempt_started is None:
        start_wifi()

    elif time.ticks_diff(time.ticks_ms(), wifi_attempt_started) > WIFI_TIMEOUT_MS:
        reset_wifi()
        start_wifi()

    # Only block for Wi-Fi on the very first connection; after that, an offline
    # network must not stretch the measurement cycle.
    wait_ms = 0 if wifi_ever_connected else WIFI_CONNECT_WAIT_MS
    deadline = time.ticks_add(time.ticks_ms(), wait_ms)

    while not wifi.isconnected():
        if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
            return False

        sleep_ms(250)

    wifi_ever_connected = True
    log("Wi-Fi connected: {}".format(wifi.ifconfig()[0]))
    return True


# =========================================================
# CONNECT MQTT
# =========================================================


def close_client(client):
    if client is None:
        return

    feed()

    try:
        client.disconnect()
    except Exception:
        pass

    try:  # disconnect() skips close() if its write fails
        client.sock.close()
    except Exception:
        pass

    feed()


def connect_mqtt():
    client = None

    try:
        log("Connecting to MQTT...")
        feed()

        client = MQTTClient(
            CLIENT_ID,
            server=secrets.HAIP,
            port=secrets.MQTT_PORT,
            user=secrets.MQTT_USERNAME,
            password=secrets.MQTT_PASSWORD,
            keepalive=120,
        )

        client.set_last_will(STATUS_TOPIC, b"offline", retain=True)

        client.connect(timeout=MQTT_SOCKET_TIMEOUT_S)
        feed()

        log("MQTT connected")
        return client

    except Exception as error:
        log("MQTT connection failed: {}".format(error))
        close_client(client)
        return None


# =========================================================
# PUBLISH LATEST SAMPLE
# =========================================================


def publish_mqtt(client, topic, message):
    # QoS 1: the broker must answer with PUBACK, so a dead connection (e.g.
    # HAOS lost power and never sent a TCP reset) is detected within
    # MQTT_SOCKET_TIMEOUT_S instead of after minutes of buffered writes.
    feed()
    client.sock.settimeout(MQTT_SOCKET_TIMEOUT_S)
    client.publish(topic, message, retain=True, qos=1)


def publish_latest(client, temperature, humidity):
    # Status goes out every cycle: it keeps the MQTT keepalive alive even when
    # the sensor fails, and tells Home Assistant the sensor is broken instead
    # of leaving the last good reading on screen.
    status = b"online" if temperature is not None else b"sensor_error"
    publish_mqtt(client, STATUS_TOPIC, status)

    if temperature is not None:
        publish_mqtt(client, TEMPERATURE_TOPIC, str(round(temperature, 2)).encode())

    if humidity is not None:
        publish_mqtt(client, HUMIDITY_TOPIC, str(round(humidity, 2)).encode())


# =========================================================
# NETWORK REPORTING (best effort, never raises)
# =========================================================


def no_publish_limit_ms():
    # 60 min, then 2 h, 4 h, ... after each reboot that didn't help, max 24 h.
    limit = MAX_NO_PUBLISH_MS
    for _ in range(int(state.get("no_publish_reboots", 0))):
        limit *= 2
        if limit >= MAX_NO_PUBLISH_BACKOFF_MS:
            return MAX_NO_PUBLISH_BACKOFF_MS
    return limit


class Reporter:
    def __init__(self):
        self.client = None
        self.mqtt_fail_count = 0
        # Accumulated per cycle from short ticks_diff() steps, so it never hits
        # the ~12.4-day ticks_ms wrap-around however long an outage lasts.
        self.no_publish_ms = 0
        self.last_tick = time.ticks_ms()

    def drop_client(self):
        close_client(self.client)
        self.client = None

    def report(self, temperature, humidity):
        now = time.ticks_ms()
        self.no_publish_ms += max(0, time.ticks_diff(now, self.last_tick))
        self.last_tick = now

        try:
            self._report(temperature, humidity)

        except Exception as error:
            log("Network error: {}".format(error))
            self.drop_client()

        # Outside the try: a broken network path must not stop the reboot.
        limit = no_publish_limit_ms()
        if self.no_publish_ms > limit:
            reboots = int(state.get("no_publish_reboots", 0)) + 1
            log("Nothing published for {} min, rebooting (#{})".format(
                limit // 60_000, reboots))
            set_state(no_publish_reboots=reboots)
            sleep_ms(500)
            machine.reset()

    def _report(self, temperature, humidity):
        if not connect_wifi():
            self.drop_client()
            return

        if self.client is None:
            self.client = connect_mqtt()

            if self.client is None:
                self.mqtt_fail_count += 1

                if self.mqtt_fail_count >= MQTT_FAILS_BEFORE_WIFI_RESET:
                    # Wi-Fi says connected but nothing gets through.
                    self.mqtt_fail_count = 0
                    reset_wifi()

        if self.client is not None:
            try:
                feed()
                publish_latest(self.client, temperature, humidity)
                self.mqtt_fail_count = 0
                self.no_publish_ms = 0
                set_state(no_publish_reboots=0)  # writes flash only if it was > 0

            except Exception as error:
                log("MQTT publish error: {}".format(error))
                self.drop_client()


# =========================================================
# MAIN LOOP
# =========================================================


def control_fan():
    temperature, humidity = take_measurement()
    update_humidity_output(humidity, temperature)
    return temperature, humidity


def main():
    global wdt

    log("Starting Pico DHT22...")
    log("DHT22: GPIO{}; fan relay: GPIO{}".format(DHT_DATA_PIN, FAN_OUTPUT_PIN))

    # Put the relay back the way it was before the reboot straight away; the
    # first measurement a moment later confirms or changes it.
    if humidity_demand or temperature_demand:
        set_fan(True)
        log("Restored fan ON from saved state")

    if ENABLE_WATCHDOG:
        wdt = machine.WDT(timeout=WATCHDOG_TIMEOUT_MS)

    reporter = Reporter() if network_enabled else None

    while True:
        cycle_start = time.ticks_ms()
        feed()

        # 1) Primary job, always first and independent of the network.
        temperature = humidity = None

        try:
            temperature, humidity = control_fan()

        except Exception as error:
            log("Fan control error: {}".format(error))

        feed()

        # 2) Optional reporting.
        if reporter is not None:
            reporter.report(temperature, humidity)

        try:
            gc.collect()
        except Exception:
            pass

        # Fixed cadence: time spent on the network comes out of the sleep.
        elapsed = time.ticks_diff(time.ticks_ms(), cycle_start)
        sleep_ms(max(1_000, MEASUREMENT_INTERVAL_MS - elapsed))


if __name__ == "__main__":
    try:
        main()

    except KeyboardInterrupt:
        raise

    except Exception as error:
        log("Fatal error: {}".format(error))
        time.sleep_ms(2_000)
        machine.reset()
