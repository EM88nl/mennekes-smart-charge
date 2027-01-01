import { useState } from "react";
import { ago, api, euro, hhmm, kw, State } from "./api";

const icon = (children: React.ReactNode) => (
  <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    {children}
  </svg>
);

const MODES: { id: State["mode"]; label: string; hint: string; icon: React.ReactNode }[] = [
  { id: "smart", label: "Smart", hint: "Cheap hours", icon: icon(<><circle cx="12" cy="12" r="8.5" /><path d="M12 7.5V12l3 2" /></>) },
  { id: "green", label: "Green", hint: "Solar only", icon: icon(<><circle cx="12" cy="12" r="3.8" /><path d="M12 2.5v2.4M12 19.1v2.4M2.5 12h2.4M19.1 12h2.4M5.3 5.3 7 7M17 17l1.7 1.7M5.3 18.7 7 17M17 7l1.7-1.7" /></>) },
  { id: "boost", label: "Boost", hint: "Full power", icon: icon(<path d="M13.5 2.5 5 13.5h6l-.5 8L19 10.5h-6z" />) },
  { id: "pause", label: "Pause", hint: "No charging", icon: icon(<path d="M8.5 5v14M15.5 5v14" />) },
];

export function Home({ state, onState }: { state: State; onState: (s: State) => void }) {
  const [busy, setBusy] = useState(false);
  const { charger, car, plan, session, guards, p1 } = state;
  const target = state.target.value;

  const setMode = async (mode: State["mode"]) => {
    setBusy(true);
    try {
      onState(await api<State>("mode", "POST", { mode }));
    } finally {
      setBusy(false);
    }
  };

  // The strip on top of the panel works like the status light on a wallbox.
  const led = state.code === "charger_error" || state.code === "offline" ? "error"
    : state.code === "rfid" || (plan?.will_miss && state.mode === "smart" && charger?.plugged) ? "attention"
    : charger && charger.power_w > 100 ? "charging"
    : charger?.plugged ? "idle" : "off";
  // Battery level colour: red below 20%, amber below 50%, green from 50%.
  const socLevel = car.soc == null || car.source === "assumed" ? "unknown" : car.soc < 20 ? "low" : car.soc < 50 ? "medium" : "high";
  const net = p1.ok ? (p1.delivered_w ?? 0) - (p1.returned_w ?? 0) : null;

  return (
    <>
      <section className={`wallbox led-${led}`}>
        <div className="led" aria-hidden="true" />
        <div className="soc-row">
          <div>
            <div className={`hero soc-${socLevel}`}>{car.soc == null ? "–" : Math.round(car.soc)}<span>%</span></div>
            <div className="muted small">
              State of Charge ({car.soc == null || car.source === "assumed" ? "unknown" : car.estimated ? "estimated" : ago(car.reading_at, state.time)})
            </div>
            {car.range != null && <div className="range">Range about {car.range} {car.range_unit}</div>}
          </div>
          <div className="right">
            <div className="label">Target</div>
            <div className="value">{target}%</div>
            {plan && <div className="muted small">by {hhmm(plan.deadline)}</div>}
          </div>
        </div>
        <div className="bar" role="img" aria-label={`Battery ${Math.round(car.soc ?? 0)} percent, target ${target} percent`}>
          <div className={`fill soc-${socLevel}`} style={{ width: `${car.soc ?? 0}%` }} />
          <div className="tick" style={{ left: `${target}%` }} />
        </div>
        <p className="message">{state.message}</p>
        {plan?.will_miss && state.mode === "smart" && charger?.plugged && (
          <p className="warn-text">Not enough time: about {Math.round(plan.expected_soc)}% expected at {hhmm(plan.deadline)}.</p>
        )}
        {car.kia_ok === false && <p className="muted small">Kia Connect: {car.kia_error}</p>}
      </section>

      <section className="card readings">
        <Tile label="Power" value={kw(charger?.power_w)} unit="kW" />
        <Tile label="This session" value={session ? session.kwh.toFixed(1) : "–"} unit="kWh" />
        <Tile label="Session cost" value={session ? euro(session.cost) : "–"} />
        <Tile label="Price now" value={euro(state.price_now, 3)} unit="/kWh" level={state.price_level} />
      </section>

      <section className="card rows">
        <Row label="Charger" value={charger ? charger.status_text : "No data"} />
        <Row label="Current limit" value={charger ? `${charger.current_limit.toFixed(1)} A` : "–"} />
        <Row
          label="Grid"
          value={net == null ? "No P1 data" : net >= 0 ? `Importing ${kw(net)} kW` : `Exporting ${kw(-net)} kW`}
        />
        {guards.current_wait_s > 0 && <Row label="Next current change" value={`in ${guards.current_wait_s} s`} />}
        {guards.release_wait_s > 0 && <Row label="Next start or stop" value={`in ${guards.release_wait_s} s`} />}
      </section>

      {state.sim && <SimPanel state={state} onState={onState} />}

      <div className="dock" role="group" aria-label="Charging mode">
        {MODES.map((m) => (
          <button key={m.id} disabled={busy} className={state.mode === m.id ? `mode on ${m.id}` : "mode"} aria-pressed={state.mode === m.id} onClick={() => setMode(m.id)}>
            {m.icon}
            <strong>{m.label}</strong>
            <span>{m.hint}</span>
          </button>
        ))}
      </div>
    </>
  );
}

function Tile({ label, value, unit, level }: { label: string; value: string; unit?: string; level?: string | null }) {
  return (
    <div className={`tile${level ? ` level-${level}` : ""}`}>
      <div className="label">
        {label}
        {level && <span className="level">{level}</span>}
      </div>
      <div className="value">
        {value}
        {unit && <span className="unit"> {unit}</span>}
      </div>
    </div>
  );
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="row">
      <span className="muted">{label}</span>
      <span>{value}</span>
    </div>
  );
}

function SimPanel({ state, onState }: { state: State; onState: (s: State) => void }) {
  const sim = state.sim!;
  const send = async (body: Record<string, unknown>) => onState(await api<State>("sim", "POST", body));
  return (
    <section className="card sim">
      <div className="label">Simulator</div>
      <div className="buttons">
        <button onClick={() => send({ plugged: !sim.plugged })}>{sim.plugged ? "Unplug car" : "Plug in car"}</button>
        <button disabled={!sim.plugged || !!sim.authorized} onClick={() => send({ scan: true })}>Scan RFID</button>
        <button onClick={() => send({ fault: !sim.fault })}>{sim.fault ? "Clear error" : "Charger error"}</button>
        <button onClick={() => send({ offline: !sim.offline })}>{sim.offline ? "Modbus back" : "Modbus down"}</button>
        <button onClick={() => send({ kia_fail: !sim.kia_fail })}>{sim.kia_fail ? "Kia back" : "Kia down"}</button>
        <button onClick={() => send({ p1_stale: !sim.p1_stale })}>{sim.p1_stale ? "P1 back" : "P1 stale"}</button>
      </div>
      <label>
        Car SOC {String(sim.soc)}%
        <input type="range" min={0} max={100} defaultValue={Number(sim.soc)} onMouseUp={(e) => send({ soc: Number(e.currentTarget.value) })} onTouchEnd={(e) => send({ soc: Number(e.currentTarget.value) })} />
      </label>
      <label>
        House net {Number(sim.house_net_w) >= 0 ? "import" : "export"} {Math.abs(Number(sim.house_net_w))} W
        <input type="range" min={-10000} max={3000} step={100} defaultValue={Number(sim.house_net_w)} onMouseUp={(e) => send({ house_net_w: Number(e.currentTarget.value) })} onTouchEnd={(e) => send({ house_net_w: Number(e.currentTarget.value) })} />
      </label>
    </section>
  );
}
