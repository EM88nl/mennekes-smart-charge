"""Configuration: config.yaml for rarely changed values, settings.json for what the app edits."""
from __future__ import annotations

import copy
import json
import os
import threading
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

DEFAULT_CONFIG: dict = {
    "timezone": "Europe/Amsterdam",
    "serial": {
        "port": "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0",
        "baudrate": 57600,
        "unit": 50,
        "timeout": 1.0,
    },
    "mqtt": {
        "host": "localhost",
        "port": 1883,
        "net_flow_topic": "dsmr/electricity-net-flow",
        "json_topic": "dsmr/json",
        "stale_seconds": 60,
    },
    "car": {
        "battery_kwh": 64.0,
        "kia_region": 1,  # 1 = Europe
        "kia_brand": 1,  # 1 = Kia
        "poll_minutes": 30,  # while plugged in
        "unplugged_poll_minutes": 120,
    },
    "charging": {
        "loss": 0.10,
        "min_amps": 6.0,
        "max_amps": 16.0,
        "phases": 3,
        "default_power_w": 11000.0,
        "margin_minutes": 15,
        "unknown_soc": 20.0,
    },
    "prices": {
        # Provider "epex_formula": all-in = (EPEX + markup + energy tax) x (1 + VAT).
        # Defaults are for Zonneplan. To switch supplier, change the numbers below.
        "provider": "epex_formula",
        "sources": ["energy_charts", "energyzero"],
        "markup_ex_vat": 0.01653,  # EUR/kWh; Zonneplan charges 0.02 incl. VAT
        "energy_tax_ex_vat": [
            {"from": "2026-01-01", "value": 0.09157},
            {"from": "2027-01-01", "value": 0.08800},
        ],
        "vat": 0.21,
    },
}

DEFAULT_SETTINGS: dict = {
    "mode": "smart",
    "target_soc": 80,
    "deadline": "07:00",
    "surplus_share": 0.6,
    "kia_username": "",
    "kia_password": "",
    "kia_pin": "",
    "pin_hash": "",
}

CONFIG_HEADER = """# Charger controller configuration. Restart the container after editing.
# Values you change often (target, deadline, Kia login, PIN) are in the app's settings.
"""


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / "config.yaml"
        if path.exists():
            loaded = yaml.safe_load(path.read_text()) or {}
        else:
            loaded = {}
            path.write_text(CONFIG_HEADER + yaml.safe_dump(DEFAULT_CONFIG, sort_keys=False))
        self.values = _merge(DEFAULT_CONFIG, loaded)
        self.tz = ZoneInfo(self.values["timezone"])
        self.simulation = os.environ.get("SIMULATION", "false").lower() == "true"

    def __getitem__(self, key: str):
        return self.values[key]

    def energy_tax(self, day: date) -> float:
        rate = 0.0
        for entry in sorted(self.values["prices"]["energy_tax_ex_vat"], key=lambda e: str(e["from"])):
            if str(entry["from"]) <= day.isoformat():
                rate = float(entry["value"])
        return rate


class JsonStore:
    """Small JSON file with defaults, written atomically."""

    def __init__(self, path: Path, defaults: dict, private: bool = False):
        self.path = path
        self.private = private
        self._lock = threading.Lock()
        data = {}
        if path.exists():
            try:
                data = json.loads(path.read_text())
            except (ValueError, OSError):
                data = {}
        self.data = {**copy.deepcopy(defaults), **data}

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def update(self, **changes) -> None:
        with self._lock:
            self.data.update(changes)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1))
            if self.private:
                os.chmod(tmp, 0o600)
            tmp.replace(self.path)
