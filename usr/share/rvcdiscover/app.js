// SPDX-License-Identifier: AGPL-3.0-only
"use strict";
// Names and values come from the network of the coach: they are only ever shown with textContent.
const $ = (id) => document.getElementById(id);
const items = new Map();     // key: what the server says about it
const devices = new Map();   // key: a device of the coach file
const cards = new Map();     // key: its row on the page
const groups = new Map();    // room: its part of the page
const rows = new Map();      // key: its row on the page
const waiting = new Map();   // id of a request: what to do with the answer
let types = {}, socket = null, lastId = 0, retry = 1000, identifying = null;

const UNITS = { percent: "%", voltage: " V", temperature: " °F" };
const SURE = { high: "very likely", medium: "likely", low: "a guess" };
const LISTS = ["new", "added", "dismissed", "known", "nodata", "other"];

function make(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

// --- Connection ---

async function connect() {
  const address = location.origin.replace(/^http/, "ws") + "/ws";
  let opened = false;
  socket = new WebSocket(address);
  socket.onopen = () => { opened = true; retry = 1000; };
  socket.onmessage = (event) => receive(JSON.parse(event.data));
  socket.onclose = () => {
    for (const answer of waiting.values()) answer({ ok: false, error: "The connection was lost" });
    waiting.clear();
    setText($("status"), "Not connected. Trying again…");
    if (!opened && $("app").hidden) $("login").hidden = false;
    if (!$("login").hidden) return;
    setTimeout(connect, retry);
    retry = Math.min(retry * 2, 15000);
  };
}

function ask(wish) {
  return new Promise((resolve) => {
    if (!socket || socket.readyState !== WebSocket.OPEN) return resolve({ ok: false, error: "Not connected" });
    const id = ++lastId;
    waiting.set(id, resolve);
    socket.send(JSON.stringify({ ...wish, id }));
  });
}

function receive(message) {
  if (message.id) {
    const answer = waiting.get(message.id);
    waiting.delete(message.id);
    if (answer) answer(message);
    return;
  }
  if (message.types) {              // the first message of a connection
    types = message.types;
    $("coach-name").hidden = message.config;
    $("file").hidden = !message.config;
    $("login").hidden = true;
    $("app").hidden = false;
  }
  for (const item of message.items || []) items.set(item.key, item);
  for (const device of message.devices || []) devices.set(device.key, device);
  if ((message.devices || []).length) renderDevices();
  for (const event of message.events || []) changed(event);
  if ((message.items || []).length) render();
  if (message.status) showStatus(message.status);
}

function showStatus(status) {
  setText($("status"), !status.broker ? "No connection to the MQTT broker"
    : !status.coach ? "Connected, but the coach is silent"
    : `Listening, ${status.rate} messages per second`);
}

$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target, error = form.querySelector(".error");
  setText(error, "");
  try {
    const answer = await fetch("login", { method: "POST", body: new FormData(form) });
    if (!answer.ok) return setText(error, "That password is not right.");
  } catch {
    return setText(error, "The server cannot be reached.");
  }
  form.reset();
  form.hidden = true;
  connect();
});

// --- Rows ---

function title(item) {
  const other = items.get((item.decision?.state === "added" ? item.decision : item.guess).partner);
  const own = item.message === "GENERATOR_STATUS_1" ? item.label : `${item.label} ${item.instance}`;
  return other ? `${own} + ${other.label === item.label ? "" : other.label + " "}${other.instance}` : own;
}

function valueText(item) {
  if (item.value === null) return "no data";
  if (typeof item.value !== "number") return String(item.value);
  if (item.unit) return `${Math.round(item.value * 100) / 100}${UNITS[item.unit] || ""}`;
  return item.value === 0 ? "off" : item.value === 100 ? "on" : `on, ${item.value}%`;
}

function liveText(item) {
  const parts = [`Now ${valueText(item)}`];
  const other = items.get((item.decision || item.guess).partner);
  if (other) parts[0] += ` / ${valueText(other)}`;
  if (item.group === "other") {
    parts[0] = Object.entries(item.fields).slice(0, 6).map(([name, value]) => `${name}: ${value}`).join(", ");
  }
  if (item.changes) parts.push(`changed ${item.changes} ${item.changes === 1 ? "time" : "times"}`);
  if (item.source) parts.push(`module ${item.source}`);
  return parts.join(" · ");
}

function createRow(key) {
  const row = { key, li: make("li"), name: make("strong"), kind: make("span"), sure: make("span", { className: "sure" }),
    why: make("p", { className: "why" }), live: make("p", { className: "live" }), buttons: make("div", { className: "actions" }),
    form: null, group: null };
  row.li.append(make("div", { className: "row" },
    make("div", { className: "what" }, row.name, row.kind, " ", row.sure, row.why, row.live), row.buttons));
  rows.set(key, row);
  return row;
}

function button(text, action, primary = false) {
  const node = make("button", { type: "button", textContent: text, className: primary ? "primary" : "" });
  node.addEventListener("click", action);
  return node;
}

async function decide(key, state) {
  const answer = await ask({ do: "decide", key, state });
  if (!answer.ok) alert(answer.error);
}

function setButtons(row, group) {
  const key = row.key;
  row.buttons.replaceChildren(...{
    new: () => [button("Add", () => openForm(key), true), button("Dismiss", () => decide(key, "dismissed"))],
    added: () => [button("Change", () => openForm(key)), button("Remove", () => decide(key, "new"))],
    dismissed: () => [button("Put back", () => decide(key, "new"))],
  }[group]?.() || []);
}

function render() {
  const sorted = [...items.values()].sort((a, b) => order(a) - order(b)
    || a.message.localeCompare(b.message) || a.instance - b.instance);
  const wanted = Object.fromEntries(LISTS.map((name) => [name, []]));
  for (const item of sorted) if (wanted[item.group]) wanted[item.group].push(item);
  for (const name of LISTS) {
    const list = $("list-" + name);
    const keys = new Set(wanted[name].map((item) => item.key));
    for (const li of [...list.children]) if (!keys.has(li.dataset.key)) li.remove();
    wanted[name].forEach((item, index) => {
      const row = rows.get(item.key) || createRow(item.key);
      row.li.dataset.key = item.key;
      if (row.group !== name) {
        row.group = name;
        closeForm(row);
        setButtons(row, name);
      }
      const decision = item.decision?.state === "added" ? item.decision : null;
      setText(row.name, decision ? decision.name : title(item));
      const kind = types[(decision || item.guess).type];
      setText(row.kind, name === "other" || name === "known" ? "" : decision
        ? `${kind.label}${decision.room ? ", " + decision.room : ""} · ${title(item)}` : kind ? kind.label : "");
      setText(row.sure, name === "new" && !item.unit && item.message !== "GENERATOR_STATUS_1" ? SURE[item.guess.confidence] || "" : "");
      setText(row.why, name === "new" && item.guess.why && !item.unit ? sentence(item.guess.why) : "");
      setText(row.live, liveText(item));
      // Moving a row would take the focus from what the user is typing
      if (list.children[index] !== row.li) list.insertBefore(row.li, list.children[index] || null);
    });
    setText($("count-" + name), String(wanted[name].length));
    const empty = $("empty-" + name);
    if (empty) empty.hidden = wanted[name].length > 0;
  }
  if (identifying) renderIdentify();
}

function order(item) {
  // What was switched comes first, then the standard readings, then the rest
  if (item.unit || item.message === "GENERATOR_STATUS_1") return 1;
  return item.changes ? 0 : 2;
}

function sentence(parts) {
  const text = parts.join("; ");
  return text.charAt(0).toUpperCase() + text.slice(1) + ".";
}

// --- The devices of the coach file ---

const MAIN = "Without a room";

function fits(device) {
  const words = $("find").value.toLowerCase().split(/\s+/).filter(Boolean);
  const text = `${device.name} ${device.room} ${device.kind} ${device.where}`.toLowerCase();
  return words.every((word) => /^\d+$/.test(word) ? new RegExp(`(^|\\D)${word}(\\D|$)`).test(text) : text.includes(word))
    && !($("unseen").checked && (device.seen || device.edit === "removed" || device.state === "button"));
}

function createCard(key) {
  const card = { key, li: make("li"), name: make("strong"), kind: make("span"), mark: make("span", { className: "mark" }),
    live: make("p", { className: "live" }), buttons: make("div", { className: "actions" }), form: null, shows: null };
  card.li.append(make("div", { className: "row" },
    make("div", { className: "what" }, card.name, card.kind, card.mark, card.live), card.buttons));
  cards.set(key, card);
  return card;
}

function group(room) {
  if (!groups.has(room)) {
    const count = make("span", { className: "count" }), list = make("ul", { className: "rows" });
    const box = make("details", { className: "group" }, make("summary", {}, room + " ", count), list);
    groups.set(room, { box, count, list });
    const after = [...groups.keys()].sort((a, b) => (b === MAIN) - (a === MAIN) || a.localeCompare(b));
    $("groups").insertBefore(box, groups.get(after[after.indexOf(room) + 1])?.box || null);
  }
  return groups.get(room);
}

function renderDevices() {
  const byRoom = new Map([...groups.keys()].map((room) => [room, []]));
  for (const device of devices.values()) {
    const room = device.room || MAIN;
    if (!byRoom.has(room)) byRoom.set(room, []);
    byRoom.get(room).push(device);
  }
  let shown = 0;
  for (const [room, members] of byRoom) {
    const { box, count, list } = group(room), wanted = members.filter(fits);
    shown += wanted.length;
    box.hidden = !wanted.length;
    const missing = members.filter((device) => !device.seen && device.state !== "button" && device.edit !== "removed").length;
    setText(count, `${wanted.length}${missing ? ` · ${missing} not seen yet` : ""}`);
    const keys = new Set(wanted.map((device) => device.key));
    for (const li of [...list.children]) if (!keys.has(li.dataset.key)) li.remove();
    wanted.forEach((device, index) => {
      const card = cards.get(device.key) || createCard(device.key);
      card.li.dataset.key = device.key;
      card.li.classList.toggle("removed", device.edit === "removed");
      setText(card.name, device.name);
      setText(card.kind, device.where ? `${device.kind} · ${device.where}` : device.kind);
      setText(card.mark, device.edit || "");
      setText(card.live, device.state === "button" ? "" : device.state === null
        ? (device.seen ? "Seen, but its state is not known yet" : "Not seen yet") : `Now ${device.state}`);
      const shows = device.fixed ? "fixed" : device.edit || "file";
      if (card.shows !== shows) {
        card.shows = shows;
        closeForm(card);
        const back = button("Put back", () => changeDevice(device.key, { state: "file" }));
        const change = button("Change", () => openDeviceForm(device.key));
        const remove = button("Remove", () => changeDevice(device.key, { state: "removed" }));
        card.buttons.replaceChildren(...{ fixed: [], file: [change, remove], changed: [change, back, remove], removed: [back] }[shows]);
      }
      if (list.children[index] !== card.li) list.insertBefore(card.li, list.children[index] || null);
    });
  }
  const all = [...devices.values()], seen = all.filter((device) => device.seen).length;
  setText($("count-devices"), String(all.length));
  setText($("file-help"), `These are the devices of your coach file, as Home Assistant would show them. ${seen} were seen so far. `
    + "Many loads only report while they are on, so use an item before you remove it as missing.");
  $("empty-devices").hidden = shown > 0;
}

async function changeDevice(key, wish) {
  const answer = await ask({ do: "device", key, ...wish });
  if (!answer.ok) alert(answer.error);
}

function fillRooms() {
  let rooms = $("rooms");
  if (!rooms) document.body.append(rooms = make("datalist", { id: "rooms" }));
  const names = [...[...items.values()].map((item) => item.decision?.room), ...[...devices.values()].map((device) => device.room)];
  rooms.replaceChildren(...[...new Set(names.filter(Boolean))].sort().map((value) => make("option", { value })));
}

function openDeviceForm(key) {
  const device = devices.get(key), card = cards.get(key);
  if (card.form) return closeForm(card);
  const name = make("input", { required: true, maxLength: 60, value: device.name });
  const room = make("input", { maxLength: 60, value: device.room });
  room.setAttribute("list", "rooms");
  const error = make("p", { className: "error wide" });
  error.setAttribute("role", "alert");
  const form = make("form", { className: "add" }, make("label", {}, "Name", name), make("label", {}, "Room (optional)", room),
    make("p", { className: "wide hint", textContent:
      "Wrong type or load number? Remove it here. Its loads then appear under New once they are used, and you can add them again." }),
    error, make("div", { className: "actions wide" }, make("button", { className: "primary", textContent: "Save" }),
      button("Cancel", () => closeForm(card))));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const answer = await ask({ do: "device", key, state: "changed", name: name.value, room: room.value });
    if (answer.ok) closeForm(card); else setText(error, answer.error);
  });
  fillRooms();
  card.form = form;
  card.li.append(form);
  name.focus();
}

function showDevice(key) {
  const device = devices.get(key);
  if (!fits(device)) {
    $("find").value = "";
    $("unseen").checked = false;
    renderDevices();
  }
  groups.get(device.room || MAIN).box.open = true;
  cards.get(key).li.scrollIntoView({ block: "center" });
}

function deviceOf(key) {
  const using = [...devices.values()].filter((device) => device.edit !== "removed" && device.items.includes(key));
  // A load of a thermostat is also a source of its state: the device that has it as its own comes first
  return using.sort((a, b) => a.items.length - b.items.length)[0];
}

for (const [id, event] of [["find", "input"], ["unseen", "change"]]) {
  $(id).addEventListener(event, () => {
    renderDevices();
    if ($("find").value || $("unseen").checked) for (const { box } of groups.values()) box.open = true;
  });
}

// --- Adding ---

function closeForm(row) {
  row.form?.remove();
  row.form = null;
}

function openForm(key) {
  const item = items.get(key), row = rows.get(key);
  if (row.form) return closeForm(row);
  const start = item.decision?.state === "added" ? item.decision : item.guess;
  const name = make("input", { required: true, maxLength: 60, value: start.name || "", placeholder: "Hall light" });
  const room = make("input", { maxLength: 60, value: start.room || "", placeholder: "Bedroom" });
  room.setAttribute("list", "rooms");
  const type = make("select"), partner = make("select");
  for (const [value, kind] of Object.entries(types)) {
    if (kind.message === item.message || (value === "reading" && start.type === "reading")) {
      type.append(make("option", { value, textContent: kind.label }));
    }
  }
  type.value = start.type;
  // Which of the two loads comes first: the one that opens, or the low speed
  const first = make("select"), firstText = make("span");
  const own = make("option", { value: "own", textContent: `Load ${item.instance}` }), second = make("option", { value: "other" });
  first.append(own, second);
  first.value = start.swap ? "other" : "own";
  const partnerLabel = make("label", {}, "Second load", partner), firstLabel = make("label", {}, firstText, first);
  const safety = make("p", { className: "wide warn", textContent:
    "Do not add slides, steps or levelling jacks this way. Use “Status only, no control” for them: moving them unseen can hurt someone. The travel time is how long the motor was switched on. If it stops earlier by itself, correct that in the coach file." });
  const error = make("p", { className: "error wide" });
  error.setAttribute("role", "alert");

  function update() {
    const pair = types[type.value].pair, ac = type.value === "switch_ac";
    const chosen = partner.value || start.partner;
    const message = ac ? types.ac_status.message : item.message;
    partner.replaceChildren(make("option", { value: "", textContent: "Choose…" }),
      ...[...items.values()].filter((other) => other.message === message && other.key !== key
          && other.group !== "known" && other.group !== "added")
        .sort((a, b) => a.instance - b.instance)
        .map((other) => make("option", { value: other.key, textContent: `${other.label} ${other.instance}` })));
    if ([...partner.options].some((option) => option.value === chosen)) partner.value = chosen;
    partner.required = pair;
    partnerLabel.hidden = !pair;
    firstLabel.hidden = !pair || ac;
    firstText.textContent = type.value === "speed_fan" ? "Low speed" : "Opens, extends or goes up";
    second.textContent = items.has(partner.value) ? `Load ${items.get(partner.value).instance}` : "The second load";
    safety.hidden = !pair || ac || type.value === "speed_fan";
  }
  type.addEventListener("change", update);
  partner.addEventListener("change", update);

  const form = make("form", { className: "add" },
    make("label", {}, "Name", name), make("label", {}, "Room (optional)", room), make("label", {}, "Type", type),
    partnerLabel, firstLabel, safety, error,
    make("div", { className: "actions wide" }, make("button", { className: "primary", textContent: "Save" }),
      button("Cancel", () => closeForm(row))));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const pair = types[type.value].pair;
    const answer = await ask({ do: "decide", key, state: "added", name: name.value, room: room.value, type: type.value,
      partner: pair ? partner.value : null, swap: pair && first.value === "other" });
    if (answer.ok) closeForm(row); else setText(error, answer.error);
  });
  fillRooms();
  row.form = form;
  row.li.append(form);
  update();
  name.focus();
}

// --- Identify: what changes while the user presses a switch ---

const DEVICE = "device:";

function changed(event) {
  const device = deviceOf(event.key);
  for (const row of [rows.get(event.key), device && cards.get(device.key)].filter(Boolean)) {
    row.li.classList.add("changed");
    clearTimeout(row.timer);
    row.timer = setTimeout(() => row.li.classList.remove("changed"), 4000);
  }
  if (identifying) {
    const key = device ? DEVICE + device.key : items.get(event.key)?.guess.part_of || event.key;
    identifying.set(key, (identifying.get(key) || 0) + 1);
    renderIdentify();
  }
}

function renderIdentify() {
  const found = [...identifying].sort((a, b) => b[1] - a[1]).filter(([key]) => items.has(key) || key.startsWith(DEVICE));
  const count = (times) => `Changed ${times} ${times === 1 ? "time" : "times"} · now `;
  $("identify-list").replaceChildren(...found.map(([key, times]) => {
    if (key.startsWith(DEVICE)) {
      const device = devices.get(key.slice(DEVICE.length));
      return make("li", {}, make("div", { className: "row" },
        make("div", { className: "what" }, make("strong", { textContent: device.name }),
          make("span", { textContent: `${device.room ? device.room + " · " : ""}${device.kind} · in the coach file` }),
          make("p", { className: "live", textContent: count(times) + (device.state ?? "not known") })),
        make("div", { className: "actions" }, button(device.fixed ? "Show" : "Change", () => {
          stopIdentify();
          showDevice(device.key);
          if (!device.fixed && !cards.get(device.key).form) openDeviceForm(device.key);
        }))));
    }
    const item = items.get(key), usable = item.group === "new" || item.group === "added";
    const name = item.decision?.name || title(item);
    return make("li", {}, make("div", { className: "row" },
      make("div", { className: "what" }, make("strong", { textContent: name }),
        make("span", { textContent: item.group === "known" ? "already in the coach file" : types[item.guess.type]?.label || "" }),
        make("p", { className: "live", textContent: count(times) + valueText(item) })),
      make("div", { className: "actions" }, ...(usable ? [button("This is it", () => {
        stopIdentify();
        const row = rows.get(key);
        if (!row.form) openForm(key);
        row.li.scrollIntoView({ block: "center" });
      }, true)] : []))));
  }));
}

function stopIdentify() {
  identifying = null;
  setText($("identify-button"), "Start");
  $("identify-button").setAttribute("aria-pressed", "false");
}

$("identify-button").addEventListener("click", () => {
  if (identifying) return stopIdentify();
  identifying = new Map();
  setText($("identify-button"), "Stop");
  $("identify-button").setAttribute("aria-pressed", "true");
  renderIdentify();
});

// --- Coach file ---

$("preview-button").addEventListener("click", async () => {
  const answer = await ask({ do: "preview", name: $("coach-name").querySelector("input").value });
  $("preview").hidden = false;
  const { yaml = "", error, entities, present, changed: renamed, removed, added } = answer.preview || { error: answer.error };
  setText($("preview").querySelector("pre"), yaml || "Nothing added yet.");
  $("preview-result").className = error ? "error" : "";
  setText($("preview-result"), error ? `There is a mistake: ${error}`
    : present ? `Your coach file with ${added} added, ${renamed} changed and ${removed} removed. That is ${entities} entities in Home Assistant.`
    : `A complete coach file with ${entities} entities for Home Assistant.`);
});

$("copy").addEventListener("click", async () => {
  const pre = $("preview").querySelector("pre");
  try {
    await navigator.clipboard.writeText(pre.textContent);
    setText($("copy"), "Copied");
  } catch {                         // only allowed on https or localhost
    getSelection().selectAllChildren(pre);
    setText($("copy"), "Selected, press Ctrl+C");
  }
  setTimeout(() => setText($("copy"), "Copy"), 3000);
});

connect();
