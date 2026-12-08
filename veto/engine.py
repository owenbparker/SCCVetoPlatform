"""The veto state engine: one match's ordered steps, and what applying,
undoing, overriding or resetting a step does to them.

A match's state (a plain dict, stored as JSON):

    game, format, rules     the game's rules (a copy, taken when the match was made)
    teams                   {"A": {...}, "B": {...}}  (A bans first / is blue)
    steps                   [{n, team, action, mode, game_no, target, item, done, auto, by, at}]
    turn                    {"started": t, "deadline": t or None, "paused_left": s or None}
    locked                  [items no step may take]  (LoL fearless: champions played earlier)

Step actions: "ban", "pick", "side" (picks a side on the map of the pick or
decider just before it: "target"), "decider" (the one map left; filled in by
itself when it comes up).

Everything here is pure: no I/O, the caller saves and broadcasts.
"""

import copy
import random
import re
import time

ACTIONS = ("ban", "pick", "side", "decider")
STEP_RE = re.compile(r"^\s*(?:(A|B)\s+)?(ban|pick|side|decider)(?:\s+([a-z]+))?(?:\s+#(\d+))?\s*$")


class VetoError(ValueError):
    pass


# --- building a match --------------------------------------------------------

def parse_step(text):
    m = STEP_RE.match(str(text))
    if not m:
        raise VetoError(f"Can't read the step {text!r} (expected e.g. 'A ban', 'B pick hp #4', 'decider')")
    team, action, mode, game_no = m.groups()
    if action != "decider" and not team:
        raise VetoError(f"Step {text!r} needs a team (A or B)")
    return {"team": team, "action": action, "mode": mode, "game_no": int(game_no) if game_no else None}


def build_steps(rules, fmt):
    formats = rules.get("formats") or {}
    if fmt not in formats:
        raise VetoError(f"{rules.get('name', 'This game')} has no format {fmt!r} (has {', '.join(formats)})")
    steps = []
    for i, text in enumerate(formats[fmt]):
        s = parse_step(text)
        s.update(n=i + 1, target=None, item=None, done=False, auto=False, by=None, at=None)
        if s["action"] == "side":
            prev = next((j for j in range(i - 1, -1, -1) if steps[j]["action"] in ("pick", "decider")), None)
            if prev is None:
                raise VetoError(f"Step {i + 1} picks a side but no map was picked before it")
            s["target"] = prev
        steps.append(s)
    # Maps games without explicit numbers: picks and the decider play in veto order.
    if rules.get("kind") == "maps" and not any(s["game_no"] for s in steps):
        k = 0
        for s in steps:
            if s["action"] in ("pick", "decider"):
                k += 1
                s["game_no"] = k
    return steps


def new_state(rules, fmt, team_a, team_b, timer=None, locked=None):
    rules = copy.deepcopy(rules)
    if timer is not None:
        rules["timer"] = timer
    state = {"game": rules["game"], "format": fmt, "rules": rules,
             "teams": {"A": team_a, "B": team_b},
             "steps": build_steps(rules, fmt), "turn": {}, "locked": list(locked or []), "version": 0}
    _settle(state)
    return state


# --- reading ----------------------------------------------------------------

def current_index(state):
    return next((i for i, s in enumerate(state["steps"]) if not s["done"]), None)


def current(state):
    i = current_index(state)
    return None if i is None else state["steps"][i]


def finished(state):
    return current_index(state) is None


def pool(state, mode=None):
    r = state["rules"]
    if r.get("kind") == "draft":
        return list(r.get("champions") or [])
    if mode and r.get("pools"):
        return list(r["pools"].get(mode) or [])
    return list(r.get("pool") or [])


def available(state, idx=None):
    """What the step at idx (the current one by default) may take, given the
    steps before it."""
    if idx is None:
        idx = current_index(state)
    if idx is None:
        return []
    step = state["steps"][idx]
    if step["action"] == "side":
        return list(state["rules"].get("sides") or [])
    taken = set(state.get("locked") or [])
    for j, s in enumerate(state["steps"][:idx]):   # only what came before it
        if not s["done"] or s["action"] == "side" or s["item"] is None:
            continue
        if state["rules"].get("kind") == "maps" and step["mode"] and s["mode"] != step["mode"]:
            continue   # CoD: a map can come up once in each mode
        taken.add(s["item"])
    return [m for m in pool(state, step["mode"]) if m not in taken]


def side_of(state, idx):
    """The side step for the map step at idx, if any."""
    return next((s for s in state["steps"] if s["action"] == "side" and s["target"] == idx), None)


# --- changing ---------------------------------------------------------------

def apply(state, item, team=None, by="admin", now=None):
    """Takes the current step. team: the captain's team (None: the producer,
    any turn)."""
    idx = current_index(state)
    if idx is None:
        raise VetoError("The veto is finished")
    step = state["steps"][idx]
    if team is not None and step["team"] != team:
        raise VetoError("It isn't your turn")
    if step["action"] == "decider":
        raise VetoError("The decider is the map left: it fills itself in")
    if item is not None and item not in available(state, idx):
        raise VetoError(f"{item!r} can't be taken now")
    if item is None and not (step["action"] == "ban" and by in ("admin", "timeout")):
        raise VetoError("Pick something")
    _set(step, item, by, now)
    _settle(state, now)
    return step


def undo(state, now=None):
    """Takes back the last step a person took (and the decider filled after it)."""
    done = [i for i, s in enumerate(state["steps"]) if s["done"]]
    if not done:
        raise VetoError("Nothing to undo")
    while done:
        s = state["steps"][done.pop()]
        auto = s["auto"]
        _clear(s)
        if not auto:
            break
    _settle(state, now, refill=False)
    _restart_turn(state, now)


def override(state, idx, item, now=None):
    """The producer sets any step: one already taken (changes it) or the
    current one. A later step that the change makes impossible is cleared
    along with everything after it."""
    if not 0 <= idx < len(state["steps"]):
        raise VetoError("No such step")
    cur = current_index(state)
    if cur is not None and idx > cur:
        raise VetoError("Take the steps before it first")
    step = state["steps"][idx]
    if item is not None and item not in available(state, idx):
        raise VetoError(f"{item!r} is already taken or not in the pool")
    _set(step, item, "admin", now)
    step["auto"] = False
    # Anything later that no longer fits goes, with all after it.
    for j in range(idx + 1, len(state["steps"])):
        s = state["steps"][j]
        if s["done"] and s["item"] is not None and s["item"] not in available(state, j):
            for k in range(j, len(state["steps"])):
                _clear(state["steps"][k])
            break
    _settle(state, now)


def reset(state, now=None):
    for s in state["steps"]:
        _clear(s)
    state["turn"] = {}
    _settle(state, now)


def pause(state, on, now=None):
    now = now or time.time()
    t = state.setdefault("turn", {})
    if on and not t.get("paused_left") and t.get("deadline"):
        t["paused_left"] = max(0.0, t["deadline"] - now)
        t["deadline"] = None
    elif not on and t.get("paused_left") is not None:
        t["deadline"] = now + t["paused_left"]
        t["paused_left"] = None


def timeout(state, now=None):
    """The turn ran out: what the rules say (none / skip / random). True when
    it changed something."""
    step = current(state)
    if step is None:
        return False
    what = (state["rules"].get("on_timeout") or {}).get(step["action"], "none")
    if what == "skip" and step["action"] == "ban":
        apply(state, None, by="timeout", now=now)
        return True
    if what == "random":
        options = available(state)
        if options:
            apply(state, random.choice(options), by="timeout", now=now)
            return True
    t = state.setdefault("turn", {})
    if t.get("deadline"):
        t["expired"] = True
        t["deadline"] = None
        return True
    return False


# --- inside -----------------------------------------------------------------

def _set(step, item, by, now):
    step.update(item=item, done=True, by=by, at=now or time.time())


def _clear(step):
    step.update(item=None, done=False, auto=False, by=None, at=None)


def _settle(state, now=None, refill=True):
    """Fills in a decider that has come up, then starts the next turn's timer."""
    while refill:
        idx = current_index(state)
        if idx is None or state["steps"][idx]["action"] != "decider":
            break
        left = available(state, idx)
        if len(left) != 1:
            break
        _set(state["steps"][idx], left[0], "auto", now)
        state["steps"][idx]["auto"] = True
    _restart_turn(state, now)


def _restart_turn(state, now=None):
    now = now or time.time()
    step = current(state)
    paused = (state.get("turn") or {}).get("paused_left") is not None
    if step is None:
        state["turn"] = {}
        return
    secs = (state["rules"].get("timer") or {}).get(step["action"]) or 0
    state["turn"] = {"started": now, "seconds": secs,
                     "deadline": None if paused or not secs else now + secs,
                     "paused_left": secs if paused else None}


# --- what pages and graphics see --------------------------------------------

def public(state, now=None):
    """The state as the pages and graphics get it."""
    now = now or time.time()
    idx = current_index(state)
    t = state.get("turn") or {}
    left = None
    if t.get("deadline"):
        left = max(0.0, t["deadline"] - now)
    elif t.get("paused_left") is not None:
        left = t["paused_left"]
    r = state["rules"]
    return {
        "game": state["game"], "game_name": r.get("name"), "kind": r.get("kind"), "format": state["format"],
        "teams": state["teams"], "modes": r.get("modes"),
        "steps": state["steps"], "current": idx, "finished": idx is None,
        "available": available(state) if idx is not None else [],
        "pool": pool(state) if not r.get("pools") else None, "pools": r.get("pools"),
        "sides": r.get("sides") or [], "locked": state.get("locked") or [],
        "timer": {"left": None if left is None else round(left, 1), "seconds": t.get("seconds") or 0,
                  "paused": t.get("paused_left") is not None, "expired": bool(t.get("expired"))},
        "maps": played_maps(state), "version": state.get("version", 0),
    }


def played_maps(state):
    """Maps games: [{game_no, map, mode, picked_by, side_team, side}] in game order."""
    if state["rules"].get("kind") != "maps":
        return []
    out = []
    for i, s in enumerate(state["steps"]):
        if s["action"] not in ("pick", "decider"):
            continue
        side = side_of(state, i)
        out.append({"game_no": s["game_no"], "map": s["item"], "mode": s["mode"],
                    "picked_by": s["team"] if s["action"] == "pick" else "decider",
                    "side_team": side["team"] if side else None, "side": side["item"] if side else None})
    return sorted(out, key=lambda m: m["game_no"] or 99)
