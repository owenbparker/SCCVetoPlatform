"""The veto platform's web server (FastAPI): pages, the JSON API, the live
WebSocket, the turn timer, and pushing to SCC Broadcast Engine.

Config: $VETO_CONFIG (default /etc/veto-platform.json), all optional:
    {"host": "0.0.0.0", "port": 2017, "data_dir": "/var/lib/veto-platform",
     "admin_password": "", "public_url": ""}
"""

import asyncio
import contextlib
import copy
import glob
import hashlib
import hmac
import json
import os
import shutil
import sys
import time

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import engine, sccbe
from .assets import Assets
from .store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WEB = os.path.join(ROOT, "web")
BUILTIN_RULES = os.path.join(HERE, "rules")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, file=sys.stderr, flush=True)


def load_config():
    path = os.environ.get("VETO_CONFIG", "/etc/veto-platform.json")
    cfg = {"host": "0.0.0.0", "port": 2017, "data_dir": os.path.join(ROOT, "data"), "admin_password": "",
           "public_url": ""}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    if os.environ.get("VETO_DATA"):
        cfg["data_dir"] = os.environ["VETO_DATA"]
    return cfg


CFG = load_config()
DATA = CFG["data_dir"]
RULES_DIR = os.path.join(DATA, "rules")
os.makedirs(RULES_DIR, exist_ok=True)
for f in glob.glob(os.path.join(BUILTIN_RULES, "*.json")):
    if not os.path.isfile(os.path.join(RULES_DIR, os.path.basename(f))):
        shutil.copy(f, RULES_DIR)

store = Store(os.path.join(DATA, "veto.sqlite3"))
assets = Assets(WEB, DATA, log)
GAMES = ("valorant", "r6", "cod", "lol")


def sccbe_settings():
    s = {"enabled": False, "host": "", "code": "", "ports": dict(sccbe.DEFAULT_PORTS)}
    s.update(store.setting("sccbe", {}) or {})
    return s


def live_matches():
    return store.setting("live", {}) or {}


pusher = sccbe.Pusher(sccbe_settings, lambda: assets.champions()["list"], log)
app = FastAPI(title="Veto platform", docs_url="/api/docs", redoc_url=None, lifespan=lambda a: lifespan(a))
app.mount("/assets", StaticFiles(directory=os.path.join(WEB, "assets")), name="assets")
app.mount("/static", StaticFiles(directory=os.path.join(WEB, "static")), name="static")
LOCK = asyncio.Lock()


# --- rules ------------------------------------------------------------------

def rules(game):
    path = os.path.join(RULES_DIR, f"{game}.json")
    if game not in GAMES or not os.path.isfile(path):
        raise HTTPException(404, f"No rules for {game!r}")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def check_rules(game, r):
    if not isinstance(r, dict) or r.get("game") != game:
        raise engine.VetoError(f"The rules need \"game\": \"{game}\"")
    if r.get("kind") not in ("maps", "draft"):
        raise engine.VetoError('"kind" is "maps" or "draft"')
    if not r.get("formats"):
        raise engine.VetoError("No formats")
    for fmt in r["formats"]:
        test = copy.deepcopy(r)
        if r["kind"] == "draft":
            test["champions"] = [f"c{i}" for i in range(200)]
        engine.new_state(test, fmt, {}, {})


# --- auth -------------------------------------------------------------------

def _admin_token():
    pw = CFG.get("admin_password") or ""
    return hmac.new(pw.encode(), b"veto-admin-1", hashlib.sha256).hexdigest() if pw else ""


def is_admin(request):
    tok = _admin_token()
    return not tok or hmac.compare_digest(request.cookies.get("veto_admin", ""), tok)


def need_admin(request):
    if not is_admin(request):
        raise HTTPException(401, "Log in first")


# --- live updates -----------------------------------------------------------

class Hub:
    def __init__(self):
        self.rooms = {}

    async def join(self, mid, ws):
        self.rooms.setdefault(mid, set()).add(ws)

    def leave(self, mid, ws):
        self.rooms.get(mid, set()).discard(ws)

    async def send(self, mid, payload):
        text = json.dumps(payload)
        for ws in list(self.rooms.get(mid, ())):
            try:
                await ws.send_text(text)
            except Exception:
                self.leave(mid, ws)


hub = Hub()


def view_of(m, now=None):
    out = engine.public(m["state"], now)
    out.update(id=m["id"], title=m["title"], live=live_matches().get(m["game"]) == m["id"],
               server_time=time.time())
    return out


async def changed(m, who, what):
    store.save(m["id"], m["state"])
    store.log(m["id"], who, what)
    await hub.send(m["id"], {"type": "state", "state": view_of(m)})
    if live_matches().get(m["game"]) == m["id"]:
        pusher.push(m["id"], copy.deepcopy(m["state"]))


def describe(state, step):
    team = state["teams"].get(step["team"] or "", {}).get("name") or step["team"] or "Decider"
    return f"{team} {step['action']}: {step['item'] if step['item'] is not None else '(none)'}"


async def timer_loop():
    while True:
        await asyncio.sleep(0.5)
        try:
            now = time.time()
            for m in store.list():
                t = m["state"].get("turn") or {}
                if t.get("deadline") and t["deadline"] <= now:
                    async with LOCK:
                        m = store.get(m["id"])
                        t = m["state"].get("turn") or {}
                        if not (t.get("deadline") and t["deadline"] <= time.time()):
                            continue
                        step = engine.current(m["state"])
                        engine.timeout(m["state"])
                        await changed(m, "timer", f"Time ran out ({step['action']})")
        except Exception as e:
            log(f"timer: {e}")


@contextlib.asynccontextmanager
async def lifespan(app):
    loop = asyncio.get_running_loop()
    task = loop.create_task(timer_loop())
    loop.run_in_executor(None, assets.champions)
    log(f"Veto platform on port {CFG['port']}, data in {DATA}")
    yield
    task.cancel()


# --- pages ------------------------------------------------------------------

def page(name):
    return FileResponse(os.path.join(WEB, name), headers={"Cache-Control": "no-cache"})


@app.get("/")
def index():
    return RedirectResponse("/admin")


@app.get("/login")
def login_page():
    return page("login.html")


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    pw = CFG.get("admin_password") or ""
    if pw and hmac.compare_digest(str(form.get("password", "")).encode(), pw.encode()):
        r = RedirectResponse("/admin", 303)
        r.set_cookie("veto_admin", _admin_token(), max_age=30 * 86400, httponly=True, samesite="strict")
        return r
    return RedirectResponse("/login?wrong=1", 303)


@app.get("/admin")
def admin_page(request: Request):
    if not is_admin(request):
        return RedirectResponse("/login")
    return page("admin.html")


@app.get("/captain/{token}")
def captain_page(token: str):
    return page("captain.html")


@app.get("/view/{mid}")
def view_page(mid: str):
    return page("view.html")


@app.get("/live/{game}")
def live_page(game: str):
    """The board of whichever match is on air for this game (a fixed OBS / engine URL)."""
    return page("view.html")


# --- public API -------------------------------------------------------------

@app.get("/api/matches/{mid}/state")
def match_state(mid: str):
    m = store.get(mid)
    if not m:
        raise HTTPException(404, "No such match")
    return view_of(m)


@app.get("/api/live/{game}")
def live_state(game: str):
    mid = live_matches().get(game)
    m = store.get(mid) if mid else None
    if not m:
        return {"id": None, "game": game, "empty": True}
    return view_of(m)


@app.websocket("/ws/{mid}")
async def ws(websocket: WebSocket, mid: str):
    await websocket.accept()
    if mid.startswith("live-"):
        game = mid[5:]
        mid = live_matches().get(game) or ""
    m = store.get(mid)
    if not m:
        await websocket.send_text(json.dumps({"type": "empty"}))
        await websocket.close()
        return
    await hub.join(mid, websocket)
    try:
        await websocket.send_text(json.dumps({"type": "state", "state": view_of(m)}))
        while True:
            await websocket.receive_text()   # pings
    except WebSocketDisconnect:
        pass
    finally:
        hub.leave(mid, websocket)


@app.get("/api/rules")
def all_rules():
    return {g: rules(g) for g in GAMES}


@app.get("/api/lol/champions")
def lol_champions():
    return assets.champions()


@app.get("/img/map/{game}/{name}")
def map_img(game: str, name: str):
    p = assets.map_file(game, name)
    if not p:
        raise HTTPException(404)
    return FileResponse(p, headers={"Cache-Control": "max-age=86400"})


@app.get("/img/champ/{champ}")
async def champ_icon(champ: str):
    p = await asyncio.get_running_loop().run_in_executor(None, assets.champion_icon, champ)
    if not p:
        raise HTTPException(404)
    return FileResponse(p, headers={"Cache-Control": "max-age=604800"})


@app.get("/img/champ-loading/{champ}")
async def champ_loading(champ: str):
    p = await asyncio.get_running_loop().run_in_executor(None, assets.champion_splash, champ)
    if not p:
        raise HTTPException(404)
    return FileResponse(p, headers={"Cache-Control": "max-age=604800"})


# --- captains ---------------------------------------------------------------

@app.get("/api/captain/{token}")
def captain_info(token: str):
    m, team = store.by_token(token)
    if not m:
        raise HTTPException(404, "This link isn't valid any more. Ask the producer for a new one.")
    return {"match": m["id"], "team": team, "state": view_of(m)}


@app.post("/api/captain/{token}/act")
async def captain_act(token: str, request: Request):
    body = await request.json()
    async with LOCK:
        m, team = store.by_token(token)
        if not m:
            raise HTTPException(404, "This link isn't valid any more")
        if m["archived"]:
            raise HTTPException(400, "This match is closed")
        try:
            step = engine.apply(m["state"], body.get("item"), team=team, by=f"captain {team}")
        except engine.VetoError as e:
            raise HTTPException(400, str(e))
        await changed(m, f"captain {team}", describe(m["state"], step))
        return view_of(m)


# --- admin ------------------------------------------------------------------

def match_row(m):
    st = m["state"]
    base = (CFG.get("public_url") or "").rstrip("/")
    return {"id": m["id"], "title": m["title"], "game": m["game"], "format": st["format"],
            "teams": st["teams"], "archived": m["archived"], "created": m["created"], "updated": m["updated"],
            "finished": engine.finished(st), "current": engine.current_index(st), "steps": len(st["steps"]),
            "live": live_matches().get(m["game"]) == m["id"],
            "links": {"A": f"{base}/captain/{m['token_a']}", "B": f"{base}/captain/{m['token_b']}",
                      "view": f"{base}/view/{m['id']}"}}


@app.get("/api/admin/matches")
def admin_matches(request: Request, archived: bool = False):
    need_admin(request)
    return [match_row(m) for m in store.list(archived)]


def _team(t, default):
    t = t if isinstance(t, dict) else {}
    out = {"name": str(t.get("name") or default)[:60], "tricode": str(t.get("tricode") or "")[:6].upper(),
           "color": str(t.get("color") or "")[:9], "logo": str(t.get("logo") or "")[:500],
           "players": [str(p)[:30] for p in (t.get("players") or [])][:5]}
    if t.get("sccbe_side") in ("left", "right"):
        out["sccbe_side"] = t["sccbe_side"]
    return out


@app.post("/api/admin/matches")
async def create_match(request: Request):
    need_admin(request)
    body = await request.json()
    game = body.get("game")
    r = rules(game)
    if r["kind"] == "draft":
        r["champions"] = [c["id"] for c in assets.champions()["list"]]
        if not r["champions"]:
            raise HTTPException(503, "Couldn't load the champion list from Data Dragon")
    team_a, team_b = _team(body.get("team_a"), "Team A"), _team(body.get("team_b"), "Team B")
    team_a["sccbe_side"] = "right" if body.get("team_a_side") == "right" else "left"
    try:
        state = engine.new_state(r, body.get("format") or next(iter(r["formats"])), team_a, team_b,
                                 timer=body.get("timer"), locked=body.get("locked"))
    except engine.VetoError as e:
        raise HTTPException(400, str(e))
    title = str(body.get("title") or f"{team_a['name']} vs {team_b['name']}")[:100]
    m = store.create(title, game, state)
    store.log(m["id"], "admin", f"Match created: {r['name']} {state['format']}")
    if body.get("live", True) or not live_matches().get(game):
        await set_live_inner(m)
    return match_row(m)


async def set_live_inner(m):
    live = live_matches()
    live[m["game"]] = m["id"]
    store.set_setting("live", live)
    pusher.push(m["id"], copy.deepcopy(m["state"]))
    await hub.send(m["id"], {"type": "state", "state": view_of(m)})


@app.post("/api/admin/matches/{mid}/live")
async def set_live(mid: str, request: Request):
    need_admin(request)
    m = store.get(mid)
    if not m:
        raise HTTPException(404)
    await set_live_inner(m)
    return match_row(m)


@app.post("/api/admin/matches/{mid}/act")
async def admin_act(mid: str, request: Request):
    need_admin(request)
    body = await request.json()
    op = body.get("op")
    async with LOCK:
        m = store.get(mid)
        if not m:
            raise HTTPException(404)
        st = m["state"]
        try:
            if op == "apply":
                step = engine.apply(st, body.get("item"), team=None, by="admin")
                what = "Producer: " + describe(st, step)
            elif op == "undo":
                engine.undo(st)
                what = "Undo"
            elif op == "reset":
                engine.reset(st)
                what = "Reset"
            elif op == "override":
                idx = int(body.get("step"))
                engine.override(st, idx, body.get("item"))
                what = "Override: " + describe(st, st["steps"][idx])
            elif op in ("pause", "resume"):
                engine.pause(st, op == "pause")
                what = op.capitalize()
            elif op == "restart_timer":
                engine._restart_turn(st)
                what = "Timer restarted"
            elif op == "teams":
                st["teams"]["A"] = {**_team(body.get("team_a"), "Team A"),
                                    "sccbe_side": "right" if body.get("team_a_side") == "right" else "left"}
                st["teams"]["B"] = _team(body.get("team_b"), "Team B")
                what = "Teams changed"
            else:
                raise engine.VetoError(f"Unknown op {op!r}")
        except engine.VetoError as e:
            raise HTTPException(400, str(e))
        await changed(m, "admin", what)
        return view_of(m)


@app.get("/api/admin/matches/{mid}")
def admin_match(mid: str, request: Request):
    need_admin(request)
    m = store.get(mid)
    if not m:
        raise HTTPException(404)
    return {"match": match_row(m), "state": view_of(m), "log": store.history(mid)}


@app.post("/api/admin/matches/{mid}/archive")
async def archive(mid: str, request: Request):
    need_admin(request)
    body = await request.json()
    store.set_archived(mid, bool(body.get("archived", True)))
    return {"ok": True}


@app.post("/api/admin/matches/{mid}/new-links")
async def new_links(mid: str, request: Request):
    need_admin(request)
    store.new_tokens(mid)
    store.log(mid, "admin", "New captain links")
    return match_row(store.get(mid))


@app.delete("/api/admin/matches/{mid}")
async def delete_match(mid: str, request: Request):
    need_admin(request)
    store.delete(mid)
    live = live_matches()
    for g, v in list(live.items()):
        if v == mid:
            del live[g]
    store.set_setting("live", live)
    return {"ok": True}


@app.get("/api/admin/settings")
def get_settings(request: Request):
    need_admin(request)
    return {"sccbe": sccbe_settings(), "status": pusher.status, "live": live_matches(),
            "public_url": CFG.get("public_url") or ""}


@app.put("/api/admin/settings")
async def put_settings(request: Request):
    need_admin(request)
    body = await request.json()
    s = body.get("sccbe") or {}
    ports = {g: int(p) for g, p in (s.get("ports") or {}).items() if g in GAMES and str(p).isdigit()}
    store.set_setting("sccbe", {"enabled": bool(s.get("enabled")), "host": str(s.get("host") or "").strip(),
                                "code": str(s.get("code") or "").strip(),
                                "ports": {**sccbe.DEFAULT_PORTS, **ports}})
    return get_settings(request)


@app.post("/api/admin/sccbe/push")
async def push_now(request: Request):
    """Sends every on-air match again, and waits for the answers."""
    need_admin(request)
    for game, mid in live_matches().items():
        m = store.get(mid)
        if m:
            pusher.push(mid, copy.deepcopy(m["state"]))
    for t in list(pusher._tasks.values()):
        try:
            await asyncio.wait_for(asyncio.shield(t), 8)
        except Exception:
            pass
    return {"status": pusher.status}


@app.put("/api/admin/rules/{game}")
async def put_rules(game: str, request: Request):
    need_admin(request)
    rules(game)
    try:
        r = await request.json()
        check_rules(game, r)
    except (ValueError, engine.VetoError) as e:
        raise HTTPException(400, str(e))
    path = os.path.join(RULES_DIR, f"{game}.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(r, f, indent=2)
    os.replace(path + ".tmp", path)
    return {"ok": True}


@app.post("/api/admin/rules/{game}/default")
async def default_rules(game: str, request: Request):
    need_admin(request)
    rules(game)
    shutil.copy(os.path.join(BUILTIN_RULES, f"{game}.json"), os.path.join(RULES_DIR, f"{game}.json"))
    return rules(game)


@app.exception_handler(engine.VetoError)
async def veto_error(request, exc):
    return JSONResponse({"detail": str(exc)}, 400)


def main():
    import uvicorn
    uvicorn.run(app, host=CFG["host"], port=int(CFG["port"]), log_level="warning", ws="websockets-sansio")


if __name__ == "__main__":
    main()
