"""Independent MQTT workers: a simulated board and a local cloud gateway."""

import logging
import math
import threading
import time

from local_mqtt import MqttClient
from storage import DEVICE, INTERVAL, check_limits, utc_now

PREFIX = f"campus/{DEVICE}/"
TELEMETRY = PREFIX + "telemetry"
HELLO = PREFIX + "hello"
DESIRED = PREFIX + "desired"
REPORTED = PREFIX + "reported"


def sample(scenario, index):
    # Fixed waveforms make the demonstration repeatable on any laptop.
    baseline_temp = 35 if scenario == "heat" else 24
    baseline_rh = 82 if scenario == "humidity" else 48
    temp = baseline_temp + 0.8 * math.sin(index * 0.43)
    humidity = baseline_rh + 2.2 * math.cos(index * 0.31)
    return {"device_id": DEVICE, "timestamp": utc_now(),
            "temperature": round(temp, 1), "humidity": round(humidity, 1)}


class Pipeline:
    def __init__(self, store, port):
        self.store = store
        self.port = port
        self.stop = threading.Event()
        self.gateway_ready = threading.Event()
        self.desired_changed = threading.Event()
        self.threads = []

    def start(self):
        for target in (self.gateway, self.device):
            worker = threading.Thread(target=target, name=target.__name__, daemon=True)
            worker.start()
            self.threads.append(worker)

    def close(self):
        self.stop.set()
        for worker in self.threads:
            worker.join(timeout=4)

    def gateway(self):
        while not self.stop.is_set():
            client = None
            try:
                client = MqttClient(self.port, "roompulse-gateway", (TELEMETRY, REPORTED, HELLO))
                self.gateway_ready.set()
                next_refresh = 0
                while not self.stop.is_set():
                    incoming = client.receive(0.12)
                    if incoming:
                        topic, message = incoming
                        if topic == TELEMETRY:
                            self.store.record(message)
                        elif topic == HELLO and message.get("device_id") == DEVICE:
                            client.publish(DESIRED, self.store.desired())
                        elif topic == REPORTED and message.get("device_id") == DEVICE:
                            self.store.report(message)
                    # Reannounce periodically because this broker has no retained messages.
                    if self.desired_changed.is_set() or time.monotonic() >= next_refresh:
                        self.desired_changed.clear()
                        client.publish(DESIRED, self.store.desired())
                        next_refresh = time.monotonic() + 15
                    self.store.check_silence()
            except (OSError, ValueError, EOFError) as exc:
                if not self.stop.is_set():
                    logging.warning("Gateway MQTT connection interrupted: %s", exc)
            finally:
                self.gateway_ready.clear()
                if client:
                    client.close()
            self.stop.wait(0.3)

    def device(self):
        index = 0
        while not self.stop.is_set():
            if self.store.scenario_name() == "offline" or not self.gateway_ready.is_set():
                self.stop.wait(0.1)
                continue
            client = None
            try:
                client = MqttClient(self.port, DEVICE, (DESIRED,))
                client.publish(HELLO, {"device_id": DEVICE})
                previous_scenario = None
                next_sample = 0
                config = None
                while not self.stop.is_set():
                    scenario = self.store.scenario_name()
                    if scenario == "offline":
                        break
                    incoming = client.receive(0.1)
                    if self.store.scenario_name() == "offline":
                        break
                    if incoming:
                        _, desired = incoming
                        try:
                            temp, rh = check_limits(desired)
                        except ValueError:
                            continue
                        version = desired.get("version")
                        if type(version) is int and version > 0:
                            config = {"temperature_limit": temp, "humidity_limit": rh, "version": version}
                            client.publish(REPORTED, dict(config, device_id=DEVICE))
                    # Wait for initial settings before taking the first measurement.
                    if config and (scenario != previous_scenario or time.monotonic() >= next_sample):
                        client.publish(TELEMETRY, sample(scenario, index))
                        index += 1
                        previous_scenario = scenario
                        next_sample = time.monotonic() + INTERVAL
            except (OSError, ValueError, EOFError) as exc:
                if not self.stop.is_set():
                    logging.warning("Virtual board MQTT connection interrupted: %s", exc)
            finally:
                if client:
                    client.close()
            self.stop.wait(0.1)
