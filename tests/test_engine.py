import json
import os

import pytest

from veto import engine, sccbe

RULES = os.path.join(os.path.dirname(__file__), "..", "veto", "rules")


def rules(game):
    with open(os.path.join(RULES, f"{game}.json")) as f:
        return json.load(f)


def run(state, picks):
    for item in picks:
        step = engine.current(state)
        engine.apply(state, item, team=step["team"], by="captain")


def test_val_bo3_full():
    s = engine.new_state(rules("valorant"), "bo3", {"name": "Saints"}, {"name": "Fuel"})
    run(s, ["Abyss", "Bind", "Corrode", "attack", "Haven", "defence", "Lotus", "Summit"])
    # decider filled itself in; its side is next
    assert s["steps"][8]["item"] == "Sunset" and s["steps"][8]["auto"]
    assert engine.current(s)["action"] == "side" and engine.current(s)["team"] == "A"
    run(s, ["attack"])
    assert engine.finished(s)
    maps = engine.played_maps(s)
    assert [m["map"] for m in maps] == ["Corrode", "Haven", "Sunset"]
    assert maps[0]["side_team"] == "B" and maps[0]["side"] == "attack"
    ch = sccbe.map_bans_changes(s)["map_bans"]
    assert [x["map"] for x in ch["bo3"]["steps"]] == ["Abyss", "Bind", "Corrode", "Haven", "Lotus", "Summit", "Sunset"]
    assert ch["bo3"]["steps"][2]["side"] == "attack" and ch["bo3"]["steps"][6]["side"] == "attack"


def test_turns_and_taken():
    s = engine.new_state(rules("valorant"), "bo3", {}, {})
    with pytest.raises(engine.VetoError):
        engine.apply(s, "Abyss", team="B")
    engine.apply(s, "Abyss", team="A")
    with pytest.raises(engine.VetoError):
        engine.apply(s, "Abyss", team="B")
    with pytest.raises(engine.VetoError):
        engine.apply(s, "Ascent", team="B")   # not in the pool


def test_undo_takes_back_decider_too():
    s = engine.new_state(rules("valorant"), "bo1", {}, {})
    run(s, ["Abyss", "Bind", "Corrode", "Haven", "Lotus", "Summit"])
    assert s["steps"][6]["auto"]
    engine.undo(s)
    assert engine.current_index(s) == 5 and s["steps"][6]["item"] is None


def test_override_clears_conflicts():
    s = engine.new_state(rules("valorant"), "bo3", {}, {})
    run(s, ["Abyss", "Bind", "Corrode"])
    engine.override(s, 0, "Corrode")      # now step 3's Corrode conflicts
    assert s["steps"][0]["item"] == "Corrode" and engine.current_index(s) == 2
    with pytest.raises(engine.VetoError):
        engine.override(s, 5, "Haven")      # ahead of the veto


def test_cod_bo5():
    s = engine.new_state(rules("cod"), "bo5", {}, {})
    run(s, ["Lotus", "Lithium", "Munition", "Sentry",          # HP: 2 bans, 2 picks
            "Coal", "Lotus", "Munition", "Rooftops",           # SnD: 2 bans, 2 picks (Lotus again is fine in SnD)
            "Lotus", "Lithium"])                               # Hijack bans; decider is Munition
    assert engine.finished(s)
    assert [m["map"] for m in engine.played_maps(s)] == ["Munition", "Munition", "Munition", "Sentry", "Rooftops"]
    assert [m["mode"] for m in engine.played_maps(s)] == ["hp", "snd", "hij", "hp", "snd"]
    ch = sccbe.map_bans_changes(s)["map_bans"]
    assert len(ch["bo5"]["steps"]) == 11 and ch["game"] == "mw4"


def test_r6_bo3_decider_side():
    s = engine.new_state(rules("r6"), "bo3", {}, {})
    run(s, ["Bank", "Border", "Chalet", "Clubhouse", "Fortress", "attack", "Lair", "defence", "Villa", "Kafe Dostoyevsky"])
    assert s["steps"][10]["item"] == "Nighthaven Labs"
    run(s, ["defence"])
    ch = sccbe.map_bans_changes(s)["map_bans"]
    assert ch["bo3"]["decider_side_team"] == "A" and ch["bo3"]["steps"][8]["side"] == "defence"


def test_lol_draft_and_timeout_skip():
    r = rules("lol")
    r["champions"] = ["Ahri", "Annie", "Garen", "Lux", "Jinx", "Thresh", "Zed", "Yasuo", "Sona", "Taric",
                      "Vi", "Jax", "Orianna", "Ezreal", "Leona", "LeeSin", "Azir", "Kaisa", "Nautilus", "Gnar", "Rell"]
    s = engine.new_state(r, "draft", {"players": ["a1", "a2"]}, {})
    engine.timeout(s)                       # blue's first ban runs out: no ban
    assert s["steps"][0]["done"] and s["steps"][0]["item"] is None
    run(s, ["Annie", "Garen", "Lux", "Jinx", "Thresh"])
    run(s, ["Ahri", "Zed", "Yasuo", "Sona", "Taric", "Vi"])
    with pytest.raises(engine.VetoError):
        engine.apply(s, "Ahri", team=engine.current(s)["team"])
    d = sccbe.lol_draft(s, [{"id": c, "key": i + 1} for i, c in enumerate(r["champions"])])
    assert d["blue"]["picks"][0]["champion"] == 1 and d["blue"]["picks"][0]["name"] == "a1"
    assert d["phase"] == "BAN PHASE 2" and d["red"]["active"]


def test_timer_deadline():
    s = engine.new_state(rules("valorant"), "bo1", {}, {}, timer={"ban": 30})
    assert s["turn"]["deadline"] and s["turn"]["seconds"] == 30
    engine.pause(s, True)
    assert s["turn"]["deadline"] is None and s["turn"]["paused_left"] > 29
    engine.pause(s, False)
    assert s["turn"]["deadline"]
