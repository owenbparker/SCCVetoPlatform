// Shared by the admin, captain and view pages: the live connection, the
// board, and the grid a turn picks from.

const V = {};

V.esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

V.api = async (method, url, body) => {
  const r = await fetch(url, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  let data = null;
  try { data = await r.json(); } catch (e) { /* empty */ }
  if (!r.ok) throw new Error((data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) || r.statusText);
  return data;
};

V.toast = (msg) => {
  const t = document.createElement("div");
  t.className = "toast"; t.textContent = msg; document.body.appendChild(t);
  setTimeout(() => t.remove(), 2600);
};

// Live state over the WebSocket (reconnects); key is a match id or "live-<game>".
V.connect = (key, onState, onEmpty) => {
  let ws, ping, closed = false;
  const open = () => {
    ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/${key}`);
    ws.onmessage = (e) => {
      const msg = JSON.parse(e.data);
      if (msg.type === "state") { V.clockOffset = msg.state.server_time * 1000 - Date.now(); onState(msg.state); }
      if (msg.type === "empty" && onEmpty) onEmpty();
    };
    ws.onopen = () => { ping = setInterval(() => ws.readyState === 1 && ws.send("ping"), 20000); };
    ws.onclose = () => { clearInterval(ping); if (!closed) setTimeout(open, 1500); };
  };
  open();
  return { close: () => { closed = true; ws.close(); }, reopen: () => ws.close() };
};

// --- items ------------------------------------------------------------------

V.champs = null;   // id -> {id, key, name}
V.loadChamps = async () => {
  if (V.champs) return V.champs;
  const d = await V.api("GET", "/api/lol/champions");
  V.champs = {}; d.list.forEach((c) => { V.champs[c.id] = c; });
  return V.champs;
};

V.label = (st, item) => {
  if (item == null) return st.kind === "draft" ? "No ban" : "—";
  if (st.kind === "draft") return (V.champs && V.champs[item]?.name) || item;
  return item;
};

V.img = (st, item, tall) => {
  if (item == null) return "";
  if (st.kind === "draft") return `/img/${tall ? "champ-loading" : "champ"}/${encodeURIComponent(item)}`;
  return `/img/map/${st.game}/${encodeURIComponent(item)}`;
};

V.teamName = (st, t) => (t ? (st.teams[t]?.tricode || st.teams[t]?.name || `Team ${t}`) : "Decider");

V.actionWord = { ban: "Ban", pick: "Pick", side: "Side", decider: "Decider" };

V.describeStep = (st, step) => {
  if (!step) return "Veto finished";
  const who = step.team ? (st.teams[step.team]?.name || `Team ${step.team}`) : "";
  const mode = step.mode && st.modes ? ` ${st.modes[step.mode]}` : "";
  if (step.action === "side") {
    const target = st.steps[step.target];
    return `${who} picks a side on ${V.label(st, target.item)}`;
  }
  if (step.action === "decider") return `Decider${mode}`;
  return `${who} ${step.action === "ban" ? "bans" : "picks"} a${mode ? mode : (st.kind === "draft" ? " champion" : " map")}`;
};

// --- timer --------------------------------------------------------------------

V.clockOffset = 0;
V.timerLeft = (st) => {
  if (!st || st.timer.left == null) return null;
  if (st.timer.paused) return st.timer.left;
  const deadline = st.server_time + st.timer.left;
  return Math.max(0, deadline - (Date.now() + V.clockOffset) / 1000);
};
V.timerText = (st) => {
  const left = V.timerLeft(st);
  if (left == null) return st && !st.finished && st.timer.expired ? "0" : "";
  return String(Math.ceil(left));
};

// --- the board ------------------------------------------------------------------

V.teamsHtml = (st) => {
  const t = (k) => {
    const team = st.teams[k] || {};
    const logo = team.logo ? `<img src="${V.esc(team.logo)}" alt="">` : "";
    return `<div class="t ${k.toLowerCase()}" style="${team.color ? `color:${V.esc(team.color)}` : ""}">${k === "A" ? logo : ""}<span>${V.esc(team.name || `Team ${k}`)}</span>${k === "B" ? logo : ""}</div>`;
  };
  const left = V.timerText(st);
  return `<div class="teams">${t("A")}<div class="timer ${left !== "" && +left <= 5 ? "low" : ""}" data-timer>${left}</div>${t("B")}</div>`;
};

V.boardHtml = (st) => {
  if (st.kind === "draft") return `<div class="board">${V.teamsHtml(st)}${V.draftHtml(st)}</div>`;
  const slots = [];
  st.steps.forEach((s, i) => {
    if (s.action === "side") return;
    const side = st.steps.find((x) => x.action === "side" && x.target === i);
    const now = st.current === i || (side && st.current === st.steps.indexOf(side));
    const mode = s.mode && st.modes ? st.modes[s.mode] : "";
    let sub = mode;
    if (side) sub += (sub ? " · " : "") + (side.item ? `${V.teamName(st, side.team)} ${side.item}` : `${V.teamName(st, side.team)} picks side`);
    slots.push(`<div class="slot ${s.action} ${s.done ? "done" : ""} ${now ? "now" : ""}">
      <div class="art" style="${s.item ? `background-image:url('${V.img(st, s.item)}')` : ""}"></div>
      <span class="act pill ${s.action}">${V.actionWord[s.action]}</span>
      ${s.game_no ? `<span class="gno">MAP ${s.game_no}</span>` : ""}
      <div class="info"><div class="who ${s.team || ""}">${V.esc(V.teamName(st, s.team))}</div>
        <div class="name">${s.done ? V.esc(V.label(st, s.item)) : "&nbsp;"}</div>
        <div class="sub">${V.esc(sub)}</div></div></div>`);
  });
  return `<div class="board">${V.teamsHtml(st)}<div class="slots">${slots.join("")}</div></div>`;
};

V.draftHtml = (st) => {
  const side = (k) => {
    const bans = [], picks = [];
    const players = st.teams[k]?.players || [];
    st.steps.forEach((s, i) => {
      if (s.team !== k) return;
      const now = st.current === i ? "now" : "";
      if (s.action === "ban") {
        bans.push(`<div class="ban ${s.done ? "done" : ""} ${now}" title="${V.esc(V.label(st, s.item))}" style="${s.item ? `background-image:url('${V.img(st, s.item)}')` : ""}"></div>`);
      } else {
        const p = players[picks.length] || "";
        picks.push(`<div class="pick ${now}"><div class="ic" style="${s.item ? `background-image:url('${V.img(st, s.item)}')` : ""}"></div>
          <div><div class="n">${s.done ? V.esc(V.label(st, s.item)) : (now ? "Picking…" : "")}</div><div class="p">${V.esc(p)}</div></div></div>`);
      }
    });
    return `<div class="side ${k}"><h3>${k === "A" ? "Blue" : "Red"} · ${V.esc(st.teams[k]?.name || "")}</h3><div class="bans">${bans.join("")}</div><div class="picks">${picks.join("")}</div></div>`;
  };
  return `<div class="draft">${side("A")}${side("B")}</div>`;
};

// The grid of what the current step can take. onPick(item).
V.choicesHtml = (st, filter) => {
  const step = st.steps[st.current];
  if (!step) return "";
  if (step.action === "side") {
    return `<div class="choices">${st.available.map((s) => `<button class="choice side" data-item="${V.esc(s)}">${V.esc(s)}</button>`).join("")}</div>`;
  }
  let items = st.available;
  if (st.kind === "draft" && filter) {
    const f = filter.toLowerCase();
    items = items.filter((c) => V.label(st, c).toLowerCase().includes(f));
  }
  return `<div class="choices ${st.kind === "draft" ? "champs" : ""}">${items.map((m) =>
    `<button class="choice" data-item="${V.esc(m)}" style="background-image:url('${V.img(st, m)}')"><span>${V.esc(V.label(st, m))}</span></button>`).join("")}</div>`;
};

// Keep every [data-timer] ticking.
V.tick = (getState) => setInterval(() => {
  const st = getState();
  if (!st) return;
  document.querySelectorAll("[data-timer]").forEach((el) => {
    const t = V.timerText(st);
    el.textContent = t;
    el.classList.toggle("low", t !== "" && +t <= 5);
  });
}, 250);
