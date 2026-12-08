"""Sends a match's veto to SCC Broadcast Engine's game HUDs, so their own map
bans / champ select graphics show it.

A HUD only takes settings from its own PC, or from a browser that has the
PC's browser code (SCCBE > Settings > Network > Browser control). We hold
that code and send the same cookie a browser would get
(scc_shared/remoteaccess.py: HMAC of the code).

    VALORANT  POST :8778/api/config  {"map_bans": {pool, team_a, bo1|bo3: {steps}}}
    R6        POST :8786/api/config  {"changes": {"map_bans": {pool, team_a, bo1|bo3|bo5: {steps, decider_side_team}}}}
    CoD       POST :8780/api/config  {"changes": {"map_bans": {game, pools, team_a, bo3|bo5|bo7: {steps}}}}
    League    POST :8777/api/draft/ingest  {"draft": {...}}  (as an Observer Client sends it)
"""

import asyncio
import hashlib
import hmac
import time

import httpx

from . import engine

DEFAULT_PORTS = {"valorant": 8778, "r6": 8786, "cod": 8780, "lol": 8777}
SCCBE_FORMATS = {"valorant": ("bo1", "bo3"), "r6": ("bo1", "bo3", "bo5"), "cod": ("bo3", "bo5", "bo7")}


def cookie(code):
    code = "".join(c for c in str(code or "").upper() if c.isalnum())
    return hmac.new(code.encode(), b"scc-browser-control-1", hashlib.sha256).hexdigest() if code else ""


def _sides(state):
    a = state["teams"]["A"].get("sccbe_side") or "left"
    return a, ("right" if a == "left" else "left")


def map_bans_changes(state):
    """The HUD's config["map_bans"] for this veto (None: the HUD has no such format)."""
    game, fmt = state["game"], state["format"]
    if fmt not in SCCBE_FORMATS.get(game, ()):
        return None
    steps = state["steps"]
    out_steps = []
    decider_side_team = None
    for i, s in enumerate(steps):
        if s["action"] == "side":
            continue
        row = {"map": s["item"] or ""}
        if game in ("valorant", "r6") and s["action"] in ("pick", "decider"):
            side = engine.side_of(state, i)
            row["side"] = (side or {}).get("item") or ""
            if s["action"] == "decider" and side:
                decider_side_team = side["team"]
        out_steps.append(row)
    a, _ = _sides(state)
    mb = {"team_a": a, fmt: {"steps": out_steps}}
    r = state["rules"]
    if game == "cod":
        mb["game"] = r.get("sccbe_game", "mw4")
        mb["pools"] = r.get("pools") or {}
    else:
        mb["pool"] = r.get("pool") or []
    if game == "r6":
        mb[fmt]["decider_side_team"] = decider_side_team or "A"
    return {"map_bans": mb}


def lol_draft(state, champions, now=None):
    """The draft as lolhud's /api/draft/ingest takes it (lolhud draft.convert_session's shape)."""
    keys = {c["id"]: c["key"] for c in champions}
    cur = engine.current_index(state)
    pub = engine.public(state, now)
    teams = {"A": {"picks": [], "bans": [], "active": False}, "B": {"picks": [], "bans": [], "active": False}}
    names = {t: [p for p in (state["teams"][t].get("players") or [])] for t in ("A", "B")}
    for i, s in enumerate(state["steps"]):
        t = teams[s["team"]]
        active = i == cur
        champ = keys.get(s["item"], 0) if s["done"] else 0
        if s["action"] == "ban":
            t["bans"].append({"champion": champ, "active": active})
        else:
            k = len(t["picks"])
            t["picks"].append({"champion": champ, "active": active, "spell1": 0, "spell2": 0,
                               "name": names[s["team"]][k] if k < len(names[s["team"]]) else ""})
        t["active"] = t["active"] or active
    phase = ""
    if cur is not None:
        s = state["steps"][cur]
        phase = ("BAN PHASE 1" if cur <= 5 else "BAN PHASE 2") if s["action"] == "ban" else \
                ("PICK PHASE 1" if cur <= 11 else "PICK PHASE 2")
    left = pub["timer"]["left"]
    return {"phase": phase, "active": True, "blue": teams["A"], "red": teams["B"],
            "timer_left": float(left or 0), "timer_infinite": left is None,
            "timer_total": pub["timer"]["seconds"]}


class Pusher:
    """One push in flight per game; a newer state replaces one still waiting."""

    def __init__(self, settings, champions, log):
        self.settings = settings        # () -> {"host", "code", "enabled", "ports": {game: port}}
        self.champions = champions      # () -> [{"id", "key", "name"}]
        self.log = log
        self.status = {}                # game -> {"ok", "at", "message", "match"}
        self._pending = {}
        self._tasks = {}

    def push(self, match_id, state):
        game = state["game"]
        self._pending[game] = (match_id, state)
        t = self._tasks.get(game)
        if not t or t.done():
            self._tasks[game] = asyncio.get_running_loop().create_task(self._run(game))

    async def _run(self, game):
        while game in self._pending:
            match_id, state = self._pending.pop(game)
            try:
                msg = await self._send(state)
                self.status[game] = {"ok": True, "at": time.time(), "message": msg, "match": match_id}
            except Exception as e:
                self.status[game] = {"ok": False, "at": time.time(), "message": str(e) or type(e).__name__,
                                     "match": match_id}
                self.log(f"SCCBE {game}: {self.status[game]['message']}")

    async def _send(self, state):
        cfg = self.settings()
        if not cfg.get("enabled") or not cfg.get("host"):
            return "Off"
        game = state["game"]
        port = (cfg.get("ports") or {}).get(game) or DEFAULT_PORTS.get(game)
        base = f"http://{cfg['host']}:{port}"
        headers = {}
        if cfg.get("code"):
            headers["Cookie"] = f"scc_bc={cookie(cfg['code'])}"
        async with httpx.AsyncClient(timeout=5, headers=headers) as c:
            if game == "lol":
                body = {"draft": lol_draft(state, self.champions())}
                r = await c.post(base + "/api/draft/ingest", json=body)
            else:
                changes = map_bans_changes(state)
                if changes is None:
                    return f"The {game} HUD has no {state['format']} map bans graphic; not sent"
                # VALORANT's HUD takes the changes as the body; CoD's and R6's as {"changes": ...}.
                body = changes if game == "valorant" else {"changes": changes}
                r = await c.post(base + "/api/config", json=body)
        if r.status_code == 403:
            raise RuntimeError("The HUD refused it: check the browser code (SCCBE > Settings > Network > Browser control)")
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
        try:
            body = r.json()
        except ValueError:
            body = {}
        if isinstance(body, dict) and body.get("error"):
            raise RuntimeError(body["error"])
        return f"Sent to {base}"

    async def clear_lol(self):
        """Champ select over (the LoL HUD's draft goes away)."""
        cfg = self.settings()
        if not cfg.get("enabled") or not cfg.get("host"):
            return
        port = (cfg.get("ports") or {}).get("lol") or DEFAULT_PORTS["lol"]
        async with httpx.AsyncClient(timeout=5) as c:
            await c.post(f"http://{cfg['host']}:{port}/api/draft/ingest", json={"draft": None})
