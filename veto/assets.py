"""Per-game assets kept on disk: map art (shipped in web/assets/maps, plus
anything dropped in <data>/maps/<game>/), and League champions from Riot's
Data Dragon (list and square icons, downloaded once per patch)."""

import json
import os
import re
import threading

import httpx

DDRAGON = "https://ddragon.leagueoflegends.com"
EXTS = (".png", ".jpg", ".jpeg", ".webp")


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")


class Assets:
    def __init__(self, web_dir, data_dir, log):
        self.builtin = os.path.join(web_dir, "assets", "maps")
        self.extra = os.path.join(data_dir, "maps")
        self.lol_dir = os.path.join(data_dir, "lol")
        self.log = log
        self._champs = None
        self._lock = threading.Lock()
        os.makedirs(self.lol_dir, exist_ok=True)

    # maps
    def map_file(self, game, name):
        for folder in (os.path.join(self.extra, game), os.path.join(self.builtin, game)):
            for base in (name, slug(name)):
                for ext in EXTS:
                    p = os.path.join(folder, base + ext)
                    if os.path.isfile(p):
                        return p
        return None

    # League champions
    def champions(self):
        """{"version", "list": [{"id", "key", "name"}]}, from disk, else Data Dragon."""
        with self._lock:
            if self._champs:
                return self._champs
            path = os.path.join(self.lol_dir, "champions.json")
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as f:
                    self._champs = json.load(f)
                return self._champs
        return self.refresh_champions()

    def refresh_champions(self):
        try:
            with httpx.Client(timeout=20) as c:
                version = c.get(f"{DDRAGON}/api/versions.json").json()[0]
                data = c.get(f"{DDRAGON}/cdn/{version}/data/en_US/champion.json").json()["data"]
        except Exception as e:
            self.log(f"Data Dragon: couldn't fetch champions ({e})")
            return self._champs or {"version": "", "list": []}
        out = {"version": version,
               "list": sorted(({"id": c["id"], "key": int(c["key"]), "name": c["name"]} for c in data.values()),
                              key=lambda c: c["name"])}
        tmp = os.path.join(self.lol_dir, "champions.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f)
        os.replace(tmp, os.path.join(self.lol_dir, "champions.json"))
        with self._lock:
            self._champs = out
        self.log(f"Data Dragon: {len(out['list'])} champions, patch {version}")
        return out

    def champion_icon(self, champ_id):
        """Path to the square icon (downloaded the first time it's asked for)."""
        if not re.fullmatch(r"[A-Za-z0-9]+", champ_id or ""):
            return None
        folder = os.path.join(self.lol_dir, "icons")
        path = os.path.join(folder, champ_id + ".png")
        if os.path.isfile(path):
            return path
        version = self.champions().get("version")
        if not version or champ_id not in {c["id"] for c in self.champions()["list"]}:
            return None
        try:
            r = httpx.get(f"{DDRAGON}/cdn/{version}/img/champion/{champ_id}.png", timeout=15)
            r.raise_for_status()
        except Exception as e:
            self.log(f"Data Dragon: no icon for {champ_id} ({e})")
            return None
        os.makedirs(folder, exist_ok=True)
        with open(path + ".tmp", "wb") as f:
            f.write(r.content)
        os.replace(path + ".tmp", path)
        return path

    def champion_splash(self, champ_id):
        """The loading-screen art (tall), for picks on the board."""
        if not re.fullmatch(r"[A-Za-z0-9]+", champ_id or ""):
            return None
        folder = os.path.join(self.lol_dir, "loading")
        path = os.path.join(folder, champ_id + ".jpg")
        if os.path.isfile(path):
            return path
        if champ_id not in {c["id"] for c in self.champions()["list"]}:
            return None
        try:
            r = httpx.get(f"{DDRAGON}/cdn/img/champion/loading/{champ_id}_0.jpg", timeout=20)
            r.raise_for_status()
        except Exception as e:
            self.log(f"Data Dragon: no loading art for {champ_id} ({e})")
            return None
        os.makedirs(folder, exist_ok=True)
        with open(path + ".tmp", "wb") as f:
            f.write(r.content)
        os.replace(path + ".tmp", path)
        return path
