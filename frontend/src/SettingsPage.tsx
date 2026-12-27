import { useEffect, useState } from "react";
import { api, ApiError, Settings, State } from "./api";

declare const __APP_VERSION__: string;

export function SettingsPage({ state, onLogout }: { state: State; onLogout: () => void }) {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [share, setShare] = useState(60);
  const [user, setUser] = useState("");
  const [password, setPassword] = useState("");
  const [kiaPin, setKiaPin] = useState("");
  const [newPin, setNewPin] = useState("");
  const [note, setNote] = useState<{ where: string; text: string; bad?: boolean } | null>(null);

  useEffect(() => {
    api<Settings>("settings").then((s) => {
      setSettings(s);
      setShare(Math.round(s.surplus_share * 100));
      setUser(s.kia_username);
    });
  }, []);

  const save = async (where: string, changes: Record<string, unknown>, done = "Saved.") => {
    try {
      setSettings(await api<Settings>("settings", "PUT", changes));
      setNote({ where, text: done });
      return true;
    } catch (err) {
      setNote({ where, text: err instanceof ApiError ? err.message : "Could not save", bad: true });
      return false;
    }
  };
  const saveKia = async (event: React.FormEvent) => {
    event.preventDefault();
    const ok = await save("kia", { kia_username: user, kia_password: password || undefined, kia_pin: kiaPin || undefined }, "Saved. Asking Kia Connect…");
    if (!ok) return;
    setPassword("");
    setKiaPin("");
    try {
      const car = await api<State["car"]>("car/refresh", "POST");
      setNote(car.kia_ok
        ? { where: "kia", text: `Connected. The car reports ${Math.round(car.soc ?? 0)}%.` }
        : { where: "kia", text: `Kia Connect failed: ${car.kia_error}`, bad: true });
    } catch {
      setNote({ where: "kia", text: "Could not reach the car service.", bad: true });
    }
  };
  const savePin = async (event: React.FormEvent) => {
    event.preventDefault();
    if (await save("pin", { new_pin: newPin }, "PIN changed.")) setNewPin("");
  };
  const logout = async () => {
    await api("logout", "POST");
    onLogout();
  };
  const message = (where: string) =>
    note?.where === where ? <p className={note.bad ? "error" : "muted small"}>{note.text}</p> : null;

  if (!settings) return <div className="center muted">Loading…</div>;
  const minPower = 6 * 3 * 230;

  return (
    <>
      <section className="card">
        <div className="label">Solar surplus</div>
        <p className="muted small">
          Used by Smart and Green. Solar charging starts when the surplus covers this share of the charger's 4.1 kW minimum. The rest comes from the grid; at 100% nothing does.
        </p>
        <div className="row">
          <input type="range" min={10} max={100} step={5} value={share} onChange={(e) => setShare(Number(e.target.value))}
            onMouseUp={() => save("solar", { surplus_share: share / 100 })} onTouchEnd={() => save("solar", { surplus_share: share / 100 })}
            aria-label="Surplus threshold" />
          <strong>{share}% · {((share / 100) * minPower / 1000).toFixed(1)} kW</strong>
        </div>
        {message("solar")}
      </section>

      <section className="card">
        <div className="label">Target when the car does not report one</div>
        <p className="muted small">The target is the charge limit set in the car. This value is used when Kia Connect cannot read it.</p>
        <div className="row">
          <span>Target</span>
          <span className="stepper">
            <button aria-label="Lower target" onClick={() => save("target", { target_soc: Math.max(20, settings.target_soc - 5) })}>−</button>
            <strong>{settings.target_soc}%</strong>
            <button aria-label="Raise target" onClick={() => save("target", { target_soc: Math.min(100, settings.target_soc + 5) })}>+</button>
          </span>
        </div>
        {message("target")}
      </section>

      <form className="card" onSubmit={saveKia}>
        <div className="label">Kia Connect</div>
        <p className="muted small">Used to read the battery level. The login is stored on your server only.</p>
        <label>Email<input type="email" autoComplete="username" value={user} onChange={(e) => setUser(e.target.value)} /></label>
        <label>Password<input type="password" autoComplete="off" placeholder={settings.kia_password_set ? "Saved. Type to replace." : ""} value={password} onChange={(e) => setPassword(e.target.value)} /></label>
        <label>Kia PIN<input type="password" inputMode="numeric" autoComplete="off" placeholder={settings.kia_pin_set ? "Saved. Type to replace." : ""} value={kiaPin} onChange={(e) => setKiaPin(e.target.value)} /></label>
        <button className="primary" disabled={!user}>Save and test</button>
        {message("kia")}
      </form>

      <form className="card" onSubmit={savePin}>
        <div className="label">App PIN</div>
        <label>New PIN (4 to 12 digits)<input type="password" inputMode="numeric" autoComplete="new-password" value={newPin} onChange={(e) => setNewPin(e.target.value.replace(/\D/g, ""))} /></label>
        <button disabled={newPin.length < 4}>Change PIN</button>
        {message("pin")}
      </form>

      <section className="card rows">
        <div className="row"><span className="muted">Ready-by time</span><span>On the Plan tab</span></div>
        <div className="row"><span className="muted">Prices, battery size, serial port</span><span>config.yaml on the server</span></div>
        <div className="row"><span className="muted">Mode</span><span>{state.simulation ? "Simulation" : "Live charger"}</span></div>
        <div className="row"><span className="muted">Version</span><span>{__APP_VERSION__}</span></div>
        <button onClick={logout}>Log out on this device</button>
      </section>
    </>
  );
}
