"""P1 smart meter data over MQTT.

`dsmr/electricity-net-flow` is the authoritative source for delivered/returned.
`dsmr/json` is used only for the phase voltages. Stale net-flow data means
"no P1 data"; there is no fallback to the raw totals.
"""
from __future__ import annotations

import json
import logging
import threading
import time

log = logging.getLogger("p1")


class P1Mqtt:
    def __init__(self, cfg: dict):
        import paho.mqtt.client as mqtt

        self.cfg = cfg
        self._lock = threading.Lock()
        self._flow: tuple[float, float] | None = None
        self._flow_at = 0.0
        self._voltage: float | None = None
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="mennekes-smart-charge")
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._client.reconnect_delay_set(1, 60)
        self._client.connect_async(cfg["host"], int(cfg["port"]))
        self._client.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        client.subscribe([(self.cfg["net_flow_topic"], 0), (self.cfg["json_topic"], 0)])

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
            if msg.topic == self.cfg["net_flow_topic"]:
                flow = (float(data["electricity_currently_delivered"]), float(data["electricity_currently_returned"]))
                with self._lock:
                    self._flow, self._flow_at = flow, time.monotonic()
            else:
                volts = [float(data[f"phase_voltage_l{n}"]) for n in (1, 2, 3) if data.get(f"phase_voltage_l{n}")]
                volts = [v for v in volts if 180 <= v <= 260]
                if volts:
                    with self._lock:
                        self._voltage = sum(volts) / len(volts)
        except (ValueError, KeyError, TypeError) as exc:
            log.debug("ignored P1 message on %s: %s", msg.topic, exc)

    def read(self) -> tuple[float, float] | None:
        """(delivered_kw, returned_kw), or None when stale."""
        with self._lock:
            if self._flow is None or time.monotonic() - self._flow_at > float(self.cfg["stale_seconds"]):
                return None
            return self._flow

    def voltage(self) -> float:
        with self._lock:
            return self._voltage or 230.0

    def stop(self) -> None:
        self._client.loop_stop()
        self._client.disconnect()


class P1Sim:
    def __init__(self, world):
        self.world = world

    def read(self):
        return self.world.p1()

    def voltage(self) -> float:
        return 230.0

    def stop(self) -> None:
        pass
