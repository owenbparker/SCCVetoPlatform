# Veto platform

Map vetoes (VALORANT, Rainbow Six Siege, Call of Duty) and League of Legends
champ select, run by a producer with one link per team captain, shown live on a
board and pushed into SCC Broadcast Engine's own map bans / champ select graphics.

FastAPI + uvicorn, SQLite, WebSocket, plain HTML/JS (no build step).
Runs on nexus-server as `veto-platform.service`, port **2017**.

## Pages

| URL | What |
| --- | --- |
| `/admin` | Producer: make matches, run the veto for either team, undo, reset, pause/restart the timer, override any step taken, captain links, which match is on air, SCCBE settings, rules editor |
| `/captain/<token>` | One per team: the captain only gets the grid on their turn, picks, then "Lock in" |
| `/view/<match>` | The board for one match (1920×1080, `?bg=0` for transparent) |
| `/live/<game>` | The board of whichever match is on air for that game (`valorant`, `r6`, `cod`, `lol`): a fixed browser source URL |

API: `GET /api/matches/<id>/state`, `GET /api/live/<game>`, WebSocket `/ws/<id>` or `/ws/live-<game>`
(sends `{"type": "state", "state": ...}` on every change). Interactive docs at `/api/docs`.

## Rules

`veto/rules/<game>.json` are the defaults; the editable copies live in
`<data>/rules/` and are edited on the Rules tab. Pools, timers (seconds per
action, 0 = none), what happens when time runs out (`none`, `skip` a ban,
`random`), and each format's order, one step per string:

- `A ban`, `B pick`, `B side` (side on the map picked just before it), `decider` (the last map, filled in by itself)
- CoD adds the mode and the game it decides: `A pick hp #1`, `decider hij #3`

The orders are the ones in SCCBE (`apps/valhud`, `apps/r6hud`, `apps/codhud` `mapbans.py`): VCT for VALORANT,
BLAST R6 (four bans before the first pick), CDL 2027 (MW4 pool) for CoD, tournament draft for League.

## SCC Broadcast Engine

Graphics tab: the graphics PC's address and its **browser code** (SCCBE > Settings > Network > Browser control).
Every change to the on-air match of a game is sent to that game's HUD:

- VALORANT `:8778`, R6 `:8786`, CoD `:8780`: `POST /api/config` with the HUD's `map_bans` (Bo1/Bo3 for VALORANT,
  Bo1/3/5 for R6, Bo3/5/7 for CoD), so `/map-bans` on the HUD shows it.
- League `:8777`: `POST /api/draft/ingest`, as an Observer Client sends champ select. Switch off the HUD's
  draft delay (it's there for the spectator delay) or the draft shows up that much later.

## Install / update

    sudo deploy/install.sh

Config `/etc/veto-platform.json` (`port`, `host`, `data_dir`, `admin_password`, `public_url`).

## Tests

    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
    .venv/bin/python -m pytest tests
