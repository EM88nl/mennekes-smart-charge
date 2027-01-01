# Mennekes SmartCharge

Version 1.1.0.

Smart charging controller for the Mennekes AMTRON Compact and a Kia Niro EV.
Design and decisions: [DESIGN.md](DESIGN.md). Modbus details: [AMTRON-MODBUS.md](AMTRON-MODBUS.md).

## Run

```bash
cp .env.example .env        # set SIMULATION, PORT, DATA_FOLDER
docker compose up -d --build
# web app on http://<this-server>:3001  (first visit: choose a PIN)
```

- `SIMULATION=true` runs a simulated charger, car and P1 meter and never opens the serial port.
  Keep `DATA_FOLDER=data-sim` for it, so test sessions stay out of the real history.
- `SIMULATION=false` talks to the real charger. Only one program may use the serial port:
  the old app (`/home/erik/mennekes`) must be stopped.

## Files

- `data/config.yaml`: price formula (markup, energy tax, VAT), battery size, charging loss,
  MQTT topics, serial settings. Created with defaults on first start. Restart after editing.
- `data/settings.json`: what the app's screens edit (mode, target, deadline, Kia login, PIN hash).
- `data/charger.db`: sessions, prices, decision log (SQLite).

## Changing supplier

Edit `prices` in `data/config.yaml`: `markup_ex_vat`, `energy_tax_ex_vat`, `vat`.
For a supplier with its own price API, add a provider class in `backend/app/prices.py`
and register it in `PROVIDERS`.

## Development

```bash
cd backend && uv sync && uv run pytest          # unit tests and simulated nights
cd frontend && npm install && npm run build     # builds into backend/static
cd backend && SIMULATION=true DATA_DIR=/tmp/charger uv run uvicorn app.main:make_app --factory --port 3001
```
