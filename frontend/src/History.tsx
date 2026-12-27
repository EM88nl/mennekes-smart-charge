import { useEffect, useState } from "react";
import { api, dayLabel, duration, euro, hhmm, Session, SessionDetail, solarShare } from "./api";

type Total = { period: string; kwh: number; solar_kwh: number; cost: number; sessions: number };
type Group = "day" | "month" | "year";

const END_TEXT: Record<string, string> = {
  target_reached: "Target reached",
  stopped_by_car: "Stopped by the car",
  unplugged: "Unplugged",
};

export function History() {
  const [group, setGroup] = useState<Group>("month");
  const [totals, setTotals] = useState<Total[] | null>(null);
  const [sessions, setSessions] = useState<Session[] | null>(null);
  const [open, setOpen] = useState<SessionDetail | null>(null);

  useEffect(() => {
    api<Session[]>("sessions").then(setSessions).catch(() => setSessions([]));
  }, []);
  useEffect(() => {
    api<Total[]>(`totals?group=${group}`).then(setTotals).catch(() => setTotals([]));
  }, [group]);

  if (open) return <Detail session={open} onBack={() => setOpen(null)} />;

  return (
    <>
      <section className="card">
        <div className="row head">
          <div className="label">Totals</div>
          <div className="segmented">
            {(["day", "month", "year"] as Group[]).map((g) => (
              <button key={g} className={group === g ? "active" : ""} onClick={() => setGroup(g)}>{g}</button>
            ))}
          </div>
        </div>
        {totals && totals.length === 0 && <p className="muted">No charging sessions yet.</p>}
        {totals && totals.length > 0 && (
          <table>
            <thead><tr><th>Period</th><th className="num">kWh</th><th className="num">Solar</th><th className="num">Cost</th></tr></thead>
            <tbody>
              {totals.slice(0, 31).map((t) => (
                <tr key={t.period}><td>{t.period}</td><td className="num">{t.kwh.toFixed(1)}</td><td className="num">{solarShare(t.solar_kwh, t.kwh)}</td><td className="num">{euro(t.cost)}</td></tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section className="card">
        <div className="label">Sessions</div>
        {sessions && sessions.length === 0 && <p className="muted">Sessions appear here after the car has charged.</p>}
        <ul className="sessions">
          {sessions?.map((s) => (
            <li key={s.id}>
              <button onClick={() => api<SessionDetail>(`sessions/${s.id}`).then(setOpen)}>
                <span>
                  <strong>{dayLabel(s.started)}</strong>
                  <span className="muted small"> {hhmm(s.started)}{s.ended ? `–${hhmm(s.ended)}` : " · in progress"}</span>
                </span>
                <span className="num">
                  <strong>{euro(s.cost)}</strong>
                  <span className="muted small"> {s.kwh.toFixed(1)} kWh, {solarShare(s.solar_kwh, s.kwh)} solar</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      </section>
    </>
  );
}

function Detail({ session: s, onBack }: { session: SessionDetail; onBack: () => void }) {
  const average = s.kwh - s.unpriced_kwh > 0 ? s.cost / (s.kwh - s.unpriced_kwh) : null;
  const minutes = ((s.ended ?? Date.now() / 1000) - s.started) / 60;
  return (
    <>
      <button className="back" onClick={onBack}>‹ All sessions</button>
      <section className="card">
        <div className="label">{dayLabel(s.started)}, {hhmm(s.started)}{s.ended ? `–${hhmm(s.ended)}` : " (in progress)"}</div>
        <div className="tiles inner">
          <div className="tile flat"><div className="label">Energy</div><div className="value">{s.kwh.toFixed(1)} kWh</div></div>
          <div className="tile flat"><div className="label">Cost</div><div className="value">{euro(s.cost)}</div></div>
          <div className="tile flat"><div className="label">Solar share</div><div className="value">{solarShare(s.solar_kwh, s.kwh)}</div></div>
          <div className="tile flat"><div className="label">Average price</div><div className="value">{euro(average, 3)}</div></div>
          <div className="tile flat"><div className="label">Battery</div><div className="value">{s.soc_start == null ? "?" : Math.round(s.soc_start)}% → {s.soc_end == null ? "?" : Math.round(s.soc_end)}%</div></div>
        </div>
        <p className="muted small">
          Plugged in for {duration(minutes)}. Mode: {s.modes.split(",").join(", ")}.
          {s.ended ? ` ${END_TEXT[s.end_reason ?? ""] ?? "Ended"}.` : ""}
          {s.unpriced_kwh > 0.01 ? ` ${s.unpriced_kwh.toFixed(1)} kWh has no price yet and is not in the cost.` : ""}
        </p>
      </section>

      {s.samples.length > 1 && (
        <section className="card">
          <div className="label">Charging power (kW)</div>
          <PowerChart samples={s.samples} />
        </section>
      )}

      <section className="card">
        <div className="label">Energy per price slot</div>
        <table>
          <thead><tr><th>From</th><th className="num">kWh</th><th className="num">Price</th><th className="num">Cost</th></tr></thead>
          <tbody>
            {s.slots.map((slot) => (
              <tr key={slot.slot_start}>
                <td>{hhmm(slot.slot_start)}</td>
                <td className="num">{slot.kwh.toFixed(2)}</td>
                <td className="num">{euro(slot.price, 3)}</td>
                <td className="num">{slot.price == null ? "–" : euro(slot.kwh * slot.price)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>

      <section className="card">
        <div className="label">What the app did, and why</div>
        <ul className="log">
          {s.decisions.map((d, i) => (
            <li key={i}><span className="muted">{hhmm(d.ts)}</span> {d.message}</li>
          ))}
        </ul>
      </section>
    </>
  );
}

function PowerChart({ samples }: { samples: SessionDetail["samples"] }) {
  const width = 600;
  const height = 150;
  const pad = { left: 28, right: 8, top: 8, bottom: 20 };
  const t0 = samples[0].ts;
  const t1 = samples[samples.length - 1].ts;
  const max = Math.max(12, ...samples.map((p) => p.power_w / 1000));
  const x = (t: number) => pad.left + ((t - t0) / Math.max(1, t1 - t0)) * (width - pad.left - pad.right);
  const y = (v: number) => pad.top + (1 - v / max) * (height - pad.top - pad.bottom);
  const line = samples.map((p, i) => `${i ? "L" : "M"}${x(p.ts).toFixed(1)},${y(p.power_w / 1000).toFixed(1)}`).join(" ");
  const area = `${line} L${x(t1)},${y(0)} L${x(t0)},${y(0)} Z`;
  return (
    <div className="chart">
      <svg viewBox={`0 0 ${width} ${height}`} width="100%" role="img" aria-label="Charging power over the session">
        {[0, 4, 8, 12].map((v) => (
          <g key={v}>
            <line x1={pad.left} x2={width - pad.right} y1={y(v)} y2={y(v)} className={v === 0 ? "axis" : "grid"} />
            <text x={pad.left - 6} y={y(v) + 4} textAnchor="end">{v}</text>
          </g>
        ))}
        <path d={area} className="area" />
        <path d={line} className="line" />
        <text x={pad.left} y={height - 4}>{hhmm(t0)}</text>
        <text x={width - pad.right} y={height - 4} textAnchor="end">{hhmm(t1)}</text>
      </svg>
    </div>
  );
}
