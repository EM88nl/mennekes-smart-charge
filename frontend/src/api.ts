export type Slot = { start: string; end: string; price: number | null; estimated: boolean };

export type State = {
  ready: boolean;
  time: string;
  simulation: boolean;
  mode: "smart" | "green" | "boost" | "pause";
  message: string;
  code: string;
  online: boolean;
  charger: {
    status: number; status_text: string; auth: number; current_limit: number; power_w: number;
    session_kwh: number; session_seconds: number; release: number; plugged: boolean;
  } | null;
  car: { soc: number | null; source: string | null; estimated: boolean; reading_at: string | null; kia_ok: boolean | null; kia_error: string; range: number | null; range_unit: string };
  p1: { ok: boolean; delivered_w: number | null; returned_w: number | null; surplus_w: number | null };
  plan: {
    release: boolean; amps: number; deadline: string; energy_needed_kwh: number; minutes_needed: number;
    expected_soc: number; expected_cost: number | null; will_miss: boolean; slots: Slot[];
  } | null;
  prices: Slot[];
  price_now: number | null;
  price_level: "low" | "medium" | "high" | null;
  session: { id: number; started: number; kwh: number; cost: number; unpriced_kwh: number } | null;
  target: { value: number; source: "car" | "setting" };
  guards: { current_wait_s: number; release_wait_s: number };
  settings: { target_soc: number; deadline: string; surplus_share: number };
  sim: Record<string, number | boolean> | null;
};

export type Session = {
  id: number; started: number; ended: number | null; kwh: number; solar_kwh: number; cost: number; unpriced_kwh: number;
  soc_start: number | null; soc_end: number | null; modes: string; end_reason: string | null;
};

export type SessionDetail = Session & {
  slots: { slot_start: number; kwh: number; price: number | null }[];
  samples: { ts: number; power_w: number; soc: number | null }[];
  decisions: { ts: number; code: string; message: string }[];
};

export type Settings = {
  target_soc: number; deadline: string; surplus_share: number;
  kia_username: string; kia_password_set: boolean; kia_pin_set: boolean;
};

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

export async function api<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const res = await fetch(`/api/${path}`, {
    method,
    credentials: "same-origin",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let message = res.statusText;
    try {
      message = (await res.json()).detail ?? message;
    } catch {
      /* not JSON */
    }
    if (res.status === 401 && path !== "login") window.dispatchEvent(new Event("charger-logout"));
    throw new ApiError(res.status, String(message));
  }
  return res.json();
}

const TZ = "Europe/Amsterdam";
const timeFmt = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: TZ });
const dateFmt = new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short", timeZone: TZ });

export const toDate = (value: string | number) => new Date(typeof value === "number" ? value * 1000 : value);
export const hhmm = (value: string | number) => timeFmt.format(toDate(value));
export const dayLabel = (value: string | number) => dateFmt.format(toDate(value));
export const euro = (value: number | null | undefined, digits = 2) =>
  value == null ? "–" : `€ ${value.toFixed(digits)}`;
export const kw = (watts: number | null | undefined) => (watts == null ? "–" : (watts / 1000).toFixed(1));
export function ago(value: string | null, now: string): string {
  if (!value) return "unknown";
  const minutes = Math.max(0, (toDate(now).getTime() - toDate(value).getTime()) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${Math.floor(minutes)}m ago`;
  if (minutes < 1440) return `${Math.floor(minutes / 60)}h ago`;
  return `${Math.floor(minutes / 1440)}d ago`;
}
export const solarShare = (solar: number, total: number) => (total > 0.05 ? `${Math.round((solar / total) * 100)}%` : "–");
export function duration(minutes: number): string {
  const h = Math.floor(minutes / 60);
  const m = Math.round(minutes % 60);
  return h ? `${h} h ${m} min` : `${m} min`;
}
