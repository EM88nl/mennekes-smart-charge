import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, State } from "./api";
import { Home } from "./Home";
import { Plan } from "./Plan";
import { History } from "./History";
import { SettingsPage } from "./SettingsPage";

type Auth = { setup_needed: boolean; authenticated: boolean };
type Tab = "home" | "plan" | "history" | "settings";
const icon = (children: React.ReactNode) => (
  <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    {children}
  </svg>
);
const TABS: { id: Tab; label: string; icon: React.ReactNode }[] = [
  { id: "home", label: "Home", icon: icon(<path d="M4 11.5 12 4l8 7.5V20h-5.5v-5.5h-5V20H4z" />) },
  { id: "plan", label: "Plan", icon: icon(<path d="M4 20h16M7 20v-6M12 20V6M17 20v-9" />) },
  { id: "history", label: "History", icon: icon(<path d="M8 7h12M8 12h12M8 17h12M4 7h.01M4 12h.01M4 17h.01" />) },
  { id: "settings", label: "Settings", icon: icon(<><path d="M4 7h9M17 7h3M4 17h3M11 17h9" /><circle cx="15" cy="7" r="2" /><circle cx="9" cy="17" r="2" /></>) },
];

export function App() {
  const [auth, setAuth] = useState<Auth | null>(null);
  const [state, setState] = useState<State | null>(null);
  const [live, setLive] = useState(true);
  const [tab, setTab] = useState<Tab>("home");

  const checkAuth = useCallback(() => {
    api<Auth>("auth").then(setAuth).catch(() => setLive(false));
  }, []);

  useEffect(() => {
    checkAuth();
    const onLogout = () => setAuth((a) => (a ? { ...a, authenticated: false } : a));
    window.addEventListener("charger-logout", onLogout);
    return () => window.removeEventListener("charger-logout", onLogout);
  }, [checkAuth]);

  // Live updates over a WebSocket, reconnecting when it drops.
  const authenticated = auth?.authenticated ?? false;
  const socket = useRef<WebSocket | null>(null);
  useEffect(() => {
    if (!authenticated) return;
    let closed = false;
    let retry: number | undefined;
    const connect = () => {
      const proto = location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(`${proto}://${location.host}/ws`);
      socket.current = ws;
      ws.onopen = () => setLive(true);
      ws.onmessage = (event) => setState(JSON.parse(event.data));
      ws.onclose = (event) => {
        if (closed) return;
        if (event.code === 4401) return checkAuth();
        setLive(false);
        retry = window.setTimeout(connect, 3000);
      };
    };
    connect();
    return () => {
      closed = true;
      window.clearTimeout(retry);
      socket.current?.close();
    };
  }, [authenticated, checkAuth]);

  if (!auth) return <div className="center muted">{live ? "Loading…" : "Cannot reach the charger server."}</div>;
  if (!auth.authenticated) return <Login setup={auth.setup_needed} onDone={checkAuth} />;

  return (
    <div className="app">
      <header>
        <Logo />
        <div className="pills">
          {state?.simulation && <span className="pill warn">Simulation</span>}
          {!live && <span className="pill bad">No connection to server</span>}
          {live && state?.ready && !state.online && <span className="pill bad">Charger offline</span>}
        </div>
      </header>
      <main>
        {!state?.ready ? (
          <div className="center muted">Waiting for the first reading…</div>
        ) : tab === "home" ? (
          <Home state={state} onState={setState} />
        ) : tab === "plan" ? (
          <Plan state={state} onState={setState} />
        ) : tab === "history" ? (
          <History />
        ) : (
          <SettingsPage state={state} onLogout={checkAuth} />
        )}
      </main>
      <nav className="tabs">
        {TABS.map((t) => (
          <button key={t.id} className={tab === t.id ? "active" : ""} onClick={() => setTab(t.id)}>
            {t.icon}
            <span>{t.label}</span>
          </button>
        ))}
      </nav>
    </div>
  );
}

function Login({ setup, onDone }: { setup: boolean; onDone: () => void }) {
  const [pin, setPin] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await api(setup ? "setup" : "login", "POST", { pin });
      onDone();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Cannot reach the server");
      setPin("");
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="login" onSubmit={submit}>
      <Logo />
      <p className="muted">{setup ? "Choose a PIN for this app (4 to 12 digits)." : "Enter your PIN."}</p>
      <input
        type="password"
        inputMode="numeric"
        autoComplete={setup ? "new-password" : "current-password"}
        autoFocus
        value={pin}
        onChange={(e) => setPin(e.target.value.replace(/\D/g, ""))}
        aria-label="PIN"
      />
      {error && <p className="error">{error}</p>}
      <button className="primary" disabled={busy || pin.length < 4}>
        {setup ? "Set PIN" : "Log in"}
      </button>
    </form>
  );
}

function Logo() {
  return (
    <h1 className="logo" aria-label="Mennekes SmartCharge">
      <svg className="logo-mark" viewBox="0 0 100 100" aria-hidden="true">
        <rect width="100" height="100" fill="#c4012b" />
        <path d="M-4 96 50 26 43 62 104 2" fill="none" stroke="var(--ground)" strokeWidth="9" strokeLinejoin="miter" />
      </svg>
      <span className="logo-text" aria-hidden="true">
        <span className="logo-brand">MENNEKES</span>
        <span className="logo-product">
          Smart<b>Charge</b>
          <svg viewBox="0 0 30 30" fill="none" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
            <rect x="4" y="3" width="13" height="24" rx="2.5" stroke="#1a1a1a" />
            <path d="M11.5 9 8 15.5h4.5L10 21" stroke="#c4012b" />
            <path d="M17 19h3.5a2.5 2.5 0 0 0 2.500-2.500V11M20.500 11h5M21.800 11V7.500M24.200 11V7.500" stroke="#1a1a1a" />
          </svg>
        </span>
      </span>
    </h1>
  );
}
