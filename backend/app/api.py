"""HTTP API, WebSocket push, PIN login, and the static web app."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

COOKIE = "charger_session"
COOKIE_AGE = 365 * 86400


def hash_pin(pin: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}:{digest.hex()}"


def verify_pin(pin: str, stored: str) -> bool:
    try:
        salt_hex, _ = stored.split(":")
        return hmac.compare_digest(hash_pin(pin, bytes.fromhex(salt_hex)), stored)
    except ValueError:
        return False


class Throttle:
    """Slows down PIN guessing: after 5 wrong tries per address, lock out with doubling delays."""

    def __init__(self):
        self.fails: dict[str, tuple[int, float]] = {}

    def locked_for(self, ip: str) -> int:
        count, until = self.fails.get(ip, (0, 0.0))
        return max(0, int(until - time.monotonic()))

    def fail(self, ip: str) -> None:
        count = self.fails.get(ip, (0, 0.0))[0] + 1
        delay = min(3600, 30 * 2 ** (count - 5)) if count >= 5 else 0
        self.fails[ip] = (count, time.monotonic() + delay)

    def ok(self, ip: str) -> None:
        self.fails.pop(ip, None)


class PinBody(BaseModel):
    pin: str


class ModeBody(BaseModel):
    mode: str


class SocBody(BaseModel):
    soc: float


class SettingsBody(BaseModel):
    target_soc: int | None = None
    deadline: str | None = None
    surplus_share: float | None = None
    kia_username: str | None = None
    kia_password: str | None = None
    kia_pin: str | None = None
    new_pin: str | None = None


class SimBody(BaseModel):
    plugged: bool | None = None
    scan: bool | None = None
    soc: float | None = None
    car_limit: float | None = None
    fault: bool | None = None
    house_net_w: float | None = None
    offline: bool | None = None
    kia_fail: bool | None = None
    report_limit: bool | None = None
    p1_stale: bool | None = None


def create_app(ctx, lifespan=None) -> FastAPI:
    app = FastAPI(title="Charger", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    settings, db, controller = ctx.settings, ctx.db, ctx.controller
    throttle = Throttle()
    sockets: set[WebSocket] = set()

    def token_valid(token: str | None) -> bool:
        if not token:
            return False
        digest = hashlib.sha256(token.encode()).hexdigest()
        return db.one("SELECT 1 AS ok FROM auth_tokens WHERE token_hash = ?", (digest,)) is not None

    def auth(request: Request) -> None:
        if not token_valid(request.cookies.get(COOKIE)):
            raise HTTPException(401, "Not logged in")

    def issue(response: Response) -> None:
        token = secrets.token_urlsafe(32)
        db.execute("INSERT INTO auth_tokens(token_hash, created) VALUES(?,?)",
                   (hashlib.sha256(token.encode()).hexdigest(), int(time.time())))
        response.set_cookie(COOKIE, token, max_age=COOKIE_AGE, httponly=True, samesite="lax")

    def check_pin_format(pin: str) -> None:
        if not re.fullmatch(r"\d{4,12}", pin):
            raise HTTPException(400, "The PIN must be 4 to 12 digits")

    def public_settings() -> dict:
        return {
            "target_soc": settings.get("target_soc"),
            "deadline": settings.get("deadline"),
            "surplus_share": settings.get("surplus_share"),
            "kia_username": settings.get("kia_username"),
            "kia_password_set": bool(settings.get("kia_password")),
            "kia_pin_set": bool(settings.get("kia_pin")),
        }

    async def tick_now() -> dict:
        return await asyncio.to_thread(controller.tick)

    # --- login -----------------------------------------------------------------
    @app.get("/api/health")
    def health():
        return {"ok": True, "online": controller.public.get("online", False),
                "heartbeat": controller.heartbeat_ok, "simulation": ctx.config.simulation}

    @app.get("/api/auth")
    def auth_status(request: Request):
        return {"setup_needed": not settings.get("pin_hash"),
                "authenticated": token_valid(request.cookies.get(COOKIE))}

    @app.post("/api/setup")
    def setup(body: PinBody, response: Response):
        if settings.get("pin_hash"):
            raise HTTPException(409, "A PIN is already set")
        check_pin_format(body.pin)
        settings.update(pin_hash=hash_pin(body.pin))
        issue(response)
        return {"ok": True}

    @app.post("/api/login")
    def login(body: PinBody, request: Request, response: Response):
        ip = request.client.host if request.client else "?"
        locked = throttle.locked_for(ip)
        if locked:
            raise HTTPException(429, f"Too many wrong tries. Wait {locked} s.")
        if not verify_pin(body.pin, settings.get("pin_hash") or ""):
            throttle.fail(ip)
            raise HTTPException(401, "Wrong PIN")
        throttle.ok(ip)
        issue(response)
        return {"ok": True}

    @app.post("/api/logout", dependencies=[Depends(auth)])
    def logout(request: Request, response: Response):
        digest = hashlib.sha256(request.cookies[COOKIE].encode()).hexdigest()
        db.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (digest,))
        response.delete_cookie(COOKIE)
        return {"ok": True}

    # --- state and control ---------------------------------------------------------
    @app.get("/api/state", dependencies=[Depends(auth)])
    def state():
        return controller.public

    @app.post("/api/mode", dependencies=[Depends(auth)])
    async def set_mode(body: ModeBody):
        try:
            controller.set_mode(body.mode)
        except ValueError:
            raise HTTPException(400, "Unknown mode")
        return await tick_now()

    @app.post("/api/soc", dependencies=[Depends(auth)])
    async def set_soc(body: SocBody):
        if not 0 <= body.soc <= 100:
            raise HTTPException(400, "SOC must be between 0 and 100")
        with controller.lock:
            ctx.tracker.set_manual(body.soc, ctx.clock())
        return await tick_now()

    @app.post("/api/car/refresh", dependencies=[Depends(auth)])
    async def car_refresh():
        # Ask the car itself, but not twice within five minutes: every request wakes it.
        now, last = ctx.clock(), ctx.tracker._last_forced
        ctx.tracker.request_poll(now, force=last is None or (now - last).total_seconds() >= 300)
        for _ in range(120):  # wait up to 60 s for the answer
            await asyncio.sleep(0.5)
            if not ctx.tracker._busy:
                break
        state = await tick_now()
        return state["car"]

    @app.get("/api/settings", dependencies=[Depends(auth)])
    def get_settings():
        return public_settings()

    @app.put("/api/settings", dependencies=[Depends(auth)])
    async def put_settings(body: SettingsBody):
        changes: dict = {}
        if body.target_soc is not None:
            if not 20 <= body.target_soc <= 100:
                raise HTTPException(400, "Target must be between 20 and 100%")
            changes["target_soc"] = body.target_soc
        if body.deadline is not None:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", body.deadline):
                raise HTTPException(400, "Deadline must be a time like 07:00")
            changes["deadline"] = body.deadline
        if body.surplus_share is not None:
            if not 0.1 <= body.surplus_share <= 1.0:
                raise HTTPException(400, "Surplus threshold must be between 10 and 100%")
            changes["surplus_share"] = body.surplus_share
        if body.kia_username is not None:
            changes["kia_username"] = body.kia_username.strip()
        if body.kia_password:
            changes["kia_password"] = body.kia_password
        if body.kia_pin:
            changes["kia_pin"] = body.kia_pin
        if body.new_pin is not None:
            check_pin_format(body.new_pin)
            changes["pin_hash"] = hash_pin(body.new_pin)
        if changes:
            settings.update(**changes)
            controller.settings_changed()
            await tick_now()
        return public_settings()

    # --- history -----------------------------------------------------------------
    @app.get("/api/sessions", dependencies=[Depends(auth)])
    def sessions(limit: int = 100):
        return ctx.recorder.list(min(limit, 500))

    @app.get("/api/sessions/{session_id}", dependencies=[Depends(auth)])
    def session_detail(session_id: int):
        detail = ctx.recorder.detail(session_id)
        if detail is None:
            raise HTTPException(404, "No such session")
        return detail

    @app.get("/api/totals", dependencies=[Depends(auth)])
    def totals(group: str = "month"):
        if group not in ("day", "month", "year"):
            raise HTTPException(400, "group must be day, month or year")
        return ctx.recorder.totals(group, ctx.config.tz)

    # --- simulation only -------------------------------------------------------------
    @app.post("/api/sim", dependencies=[Depends(auth)])
    async def sim(body: SimBody):
        world = ctx.world
        if world is None:
            raise HTTPException(404, "Not in simulation")
        with controller.lock:
            if body.plugged is not None:
                world.set_plugged(body.plugged)
            if body.scan:
                world.scan_card()
            for field in ("soc", "car_limit", "fault", "house_net_w", "offline", "kia_fail", "report_limit", "p1_stale"):
                value = getattr(body, field)
                if value is not None:
                    setattr(world, field, value)
        return await tick_now()

    # --- live updates ----------------------------------------------------------------
    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        if not token_valid(socket.cookies.get(COOKIE)):
            await socket.close(code=4401)
            return
        await socket.accept()
        sockets.add(socket)
        try:
            await socket.send_json(controller.public)
            while True:
                await socket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            sockets.discard(socket)

    async def broadcast(state: dict) -> None:
        for socket in list(sockets):
            try:
                await socket.send_json(state)
            except Exception:
                sockets.discard(socket)

    app.state.broadcast = broadcast

    # --- web app -------------------------------------------------------------------
    static = Path(ctx.static_dir) if ctx.static_dir else None
    if static and static.is_dir():
        @app.get("/{path:path}")
        def web(path: str):
            if path.startswith(("api/", "ws")):
                raise HTTPException(404)
            file = (static / path).resolve()
            if path and file.is_file() and static.resolve() in file.parents:
                return FileResponse(file)
            return FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})

    return app
