import { useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, duration, euro, hhmm, Slot, State, toDate } from "./api";

export function Plan({ state, onState }: { state: State; onState: (s: State) => void }) {
  const { plan, car, settings } = state;
  const [soc, setSoc] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  const save = async (changes: Record<string, unknown>) => {
    try {
      await api("settings", "PUT", changes);
      onState(await api<State>("state"));
      setNote("");
    } catch (err) {
      setNote(err instanceof ApiError ? err.message : "Could not save");
    }
  };
  const submitSoc = async (event: React.FormEvent) => {
    event.preventDefault();
    if (soc === "") return;
    try {
      onState(await api<State>("soc", "POST", { soc: Number(soc) }));
      setSoc("");
      setNote("");
    } catch (err) {
      setNote(err instanceof ApiError ? err.message : "Could not save");
    }
  };
  const readCar = async () => {
    setBusy(true);
    setNote("");
    try {
      const result = await api<State["car"]>("car/refresh", "POST");
      setNote(result.kia_ok ? `The car reports ${Math.round(result.soc ?? 0)}%.` : `Could not read the car: ${result.kia_error}. Set the battery level by hand below.`);
      onState(await api<State>("state"));
    } catch (err) {
      setNote(err instanceof ApiError ? err.message : "Could not reach the car service");
    } finally {
      setBusy(false);
    }
  };

  if (!plan) return <div className="center muted">No plan while the charger is offline.</div>;
  const done = plan.minutes_needed === 0;
  // Typing the battery level is the fallback: only offered when the car could not be read.
  const byHand = car.kia_ok === false || car.source === "assumed";

  return (
    <>
      <section className="card">
        <div className="label">{state.mode === "green" ? "Solar only" : `Ready by ${hhmm(plan.deadline)}`}</div>
        {state.mode === "green" ? (
          <p className="message">Green mode charges only on solar surplus. No hours are planned and the ready-by time does not apply.</p>
        ) : done ? (
          <p className="message">The battery is at the target. Nothing to plan.</p>
        ) : (
          <div className="tiles inner">
            <Fact label="Energy needed" value={`${plan.energy_needed_kwh.toFixed(1)} kWh`} />
            <Fact label="Charging time" value={duration(plan.minutes_needed)} />
            <Fact label="Expected cost" value={euro(plan.expected_cost)} />
            <Fact label={`At ${hhmm(plan.deadline)}`} value={`${Math.round(plan.expected_soc)}%`} />
          </div>
        )}
        {plan.will_miss && <p className="warn-text">There is not enough time to reach {state.target.value}% before {hhmm(plan.deadline)}.</p>}
        {!state.charger?.plugged && !done && <p className="muted small">No car connected. This is the plan if you plug in now.</p>}
      </section>

      <section className="card">
        <div className="label">Price per kWh until {hhmm(plan.deadline)}</div>
        <PriceChart prices={state.prices} planned={plan.slots} />
      </section>

      <section className="card rows">
        <div className="row">
          <span>{state.target.source === "car" ? "Target" : "Target (set by hand)"}</span>
          {state.target.source === "car" ? (
            <strong>{state.target.value}%</strong>
          ) : (
            <span className="stepper">
              <button aria-label="Lower target" onClick={() => save({ target_soc: Math.max(20, settings.target_soc - 5) })}>−</button>
              <strong>{settings.target_soc}%</strong>
              <button aria-label="Raise target" onClick={() => save({ target_soc: Math.min(100, settings.target_soc + 5) })}>+</button>
            </span>
          )}
        </div>
        <div className="row">
          <label htmlFor="deadline">Ready by</label>
          <input id="deadline" type="time" defaultValue={settings.deadline} onBlur={(e) => e.target.value && e.target.value !== settings.deadline && save({ deadline: e.target.value })} />
        </div>
        <div className="row">
          <span>Battery now ({car.soc == null || car.source === "assumed" ? "unknown" : `${Math.round(car.soc)}%`})</span>
          <button onClick={readCar} disabled={busy}>{busy ? "Asking the car…" : "Refresh"}</button>
        </div>
        {byHand && (
          <form className="row" onSubmit={submitSoc}>
            <label htmlFor="soc">Set by hand</label>
            <span className="inline">
              <input id="soc" type="number" inputMode="numeric" min={0} max={100} placeholder="%" value={soc} onChange={(e) => setSoc(e.target.value)} />
              <button disabled={soc === ""}>Set</button>
            </span>
          </form>
        )}
        {note && <p className="muted small">{note}</p>}
      </section>
    </>
  );
}

function Fact({ label, value }: { label: string; value: string }) {
  return (
    <div className="tile flat">
      <div className="label">{label}</div>
      <div className="value">{value}</div>
    </div>
  );
}

function PriceChart({ prices, planned }: { prices: Slot[]; planned: Slot[] }) {
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(320);
  const [hover, setHover] = useState<number | null>(null);
  useEffect(() => {
    if (!box.current) return;
    const observer = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width));
    observer.observe(box.current);
    return () => observer.disconnect();
  }, []);

  const data = useMemo(() => {
    const blocks = planned.map((s) => [toDate(s.start).getTime(), toDate(s.end).getTime()]);
    return prices.filter((s) => s.price != null).map((s) => {
      const start = toDate(s.start).getTime();
      const end = toDate(s.end).getTime();
      const mid = (start + end) / 2;
      return { start, end, price: s.price as number, estimated: s.estimated, planned: blocks.some(([a, b]) => mid >= a && mid < b) };
    });
  }, [prices, planned]);

  if (data.length === 0) return <p className="muted">No prices available. Charging is planned in the last hours before the deadline.</p>;

  const height = 190;
  const pad = { left: 34, right: 6, top: 10, bottom: 22 };
  const t0 = data[0].start;
  const t1 = data[data.length - 1].end;
  const max = Math.max(...data.map((d) => d.price), 0.05);
  const min = Math.min(...data.map((d) => d.price), 0);
  const x = (t: number) => pad.left + ((t - t0) / (t1 - t0)) * (width - pad.left - pad.right);
  const y = (p: number) => pad.top + ((max - p) / (max - min)) * (height - pad.top - pad.bottom);
  const step = max - min > 0.3 ? 0.1 : 0.05;
  const ticks: number[] = [];
  for (let v = Math.ceil(min / step) * step; v <= max + 1e-9; v += step) ticks.push(Math.round(v * 100) / 100);
  const hours: number[] = [];
  const spanHours = (t1 - t0) / 3.6e6;
  const every = spanHours > 14 ? 4 : spanHours > 7 ? 2 : 1;
  for (let t = Math.ceil(t0 / 3.6e6) * 3.6e6; t < t1; t += 3.6e6) {
    if (Number(hhmm(new Date(t).toISOString()).slice(0, 2)) % every === 0) hours.push(t);
  }
  const anyEstimated = data.some((d) => d.estimated);
  const point = (clientX: number) => {
    const rect = box.current!.getBoundingClientRect();
    const t = t0 + ((clientX - rect.left - pad.left) / (width - pad.left - pad.right)) * (t1 - t0);
    const index = data.findIndex((d) => t >= d.start && t < d.end);
    setHover(index >= 0 ? index : null);
  };
  const shown = hover != null ? data[hover] : null;

  return (
    <div className="chart" ref={box}>
      <div className="legend">
        <span><i className="swatch planned" /> Planned charging</span>
        <span><i className="swatch other" /> Other times</span>
        {anyEstimated && <span><i className="swatch estimate" /> Estimate (not published yet)</span>}
      </div>
      <svg
        width={width}
        height={height}
        role="img"
        aria-label="Bar chart of the electricity price per time slot, with the planned charging slots highlighted"
        onPointerMove={(e) => point(e.clientX)}
        onPointerDown={(e) => point(e.clientX)}
        onPointerLeave={() => setHover(null)}
      >
        {ticks.map((v) => (
          <g key={v}>
            <line x1={pad.left} x2={width - pad.right} y1={y(v)} y2={y(v)} className={v === 0 ? "axis" : "grid"} />
            <text x={pad.left - 6} y={y(v) + 4} textAnchor="end">{v.toFixed(2)}</text>
          </g>
        ))}
        {data.map((d, i) => {
          const w = Math.max(1, x(d.end) - x(d.start) - 1);
          const top = Math.min(y(d.price), y(0));
          const h = Math.max(1, Math.abs(y(d.price) - y(0)));
          return (
            <rect
              key={d.start}
              x={x(d.start)}
              y={top}
              width={w}
              height={h}
              rx={Math.min(2, w / 2)}
              className={`${d.planned ? "planned" : "other"}${d.estimated ? " estimate" : ""}${hover === i ? " hover" : ""}`}
            />
          );
        })}
        {hours.map((t) => (
          <text key={t} x={x(t)} y={height - 6} textAnchor="middle">{hhmm(new Date(t).toISOString())}</text>
        ))}
      </svg>
      <div className="tooltip" aria-live="polite">
        {shown ? (
          <>
            <strong>{hhmm(new Date(shown.start).toISOString())}–{hhmm(new Date(shown.end).toISOString())}</strong>
            <span>{euro(shown.price, 3)} per kWh{shown.estimated ? " (estimate)" : ""}</span>
            <span>{shown.planned ? "Planned charging" : "Not planned"}</span>
          </>
        ) : (
          <span className="muted">Touch a bar for its time and price.</span>
        )}
      </div>
    </div>
  );
}
