/* Voice Asset Manager frontend. Talks to the FastAPI backend in ../app.py. */
"use strict";

let catalog = null;          // latest /api/catalog response
let voices = null;           // available voice names, loaded lazily
let currentSystem = null;    // selected system name
let currentView = "system";  // "system" | "voices"
let batchTimer = null;

const $ = (sel) => document.querySelector(sel);

// ── helpers ───────────────────────────────────────────────────────────────────
function toast(message, isError = false) {
  const el = $("#toast");
  el.textContent = message;
  el.className = isError ? "error" : "";
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, isError ? 6000 : 2500);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch {}
    throw new Error(detail);
  }
  return res.json();
}

function setCatalog(data) {
  catalog = data;
  render();
}

function autoGrow(textarea) {
  textarea.style.height = "auto";
  textarea.style.height = textarea.scrollHeight + 2 + "px";
}

function mediaUrl(status) {
  // Cache-bust with the file's mtime so regenerated audio replays fresh.
  return "/media/" + status.file.split("/").map(encodeURIComponent).join("/")
       + "?v=" + status.mtime;
}

function closeAllMenus() {
  document.querySelectorAll(".menu").forEach((m) => { m.hidden = true; });
}
document.addEventListener("click", closeAllMenus);

function menuButton(title, items, label = "☰", cls = "small") {
  // A dropdown button with {label, action, disabled} items.
  const wrap = document.createElement("span");
  wrap.className = "menu-wrap";
  const btn = document.createElement("button");
  btn.className = cls;
  btn.textContent = label;
  btn.title = title;
  const menu = document.createElement("div");
  menu.className = "menu";
  menu.hidden = true;
  for (const item of items) {
    const b = document.createElement("button");
    b.className = "menu-item";
    b.textContent = item.label;
    b.disabled = !!item.disabled;
    b.onclick = (ev) => { ev.stopPropagation(); menu.hidden = true; item.action(); };
    menu.appendChild(b);
  }
  btn.onclick = (ev) => {
    ev.stopPropagation();
    const wasHidden = menu.hidden;
    closeAllMenus();
    menu.hidden = !wasHidden;
  };
  wrap.append(btn, menu);
  return wrap;
}

const STATE_LABELS = { ok: "up to date", stale: "outdated", missing: "not generated",
                       empty: "no text" };

// ── rendering ─────────────────────────────────────────────────────────────────
function render() {
  renderSystemList();
  const showVoices = currentView === "voices";
  const system = !showVoices && catalog.systems.find((s) => s.name === currentSystem);
  $("#voices-panel").hidden = !showVoices;
  $("#system-panel").hidden = !system;
  $("#empty-hint").hidden = !!system || showVoices;
  $("#custom-voices-nav").classList.toggle("active", showVoices);
  if (showVoices) renderVoicesPanel();
  if (system) renderSystem(system);
}

function renderSystemList() {
  const list = $("#system-list");
  list.innerHTML = "";
  for (const system of catalog.systems) {
    const btn = document.createElement("button");
    btn.className = "system-item" +
      (currentView === "system" && system.name === currentSystem ? " active" : "");
    btn.textContent = system.name;
    btn.onclick = () => { currentSystem = system.name; currentView = "system"; render(); };
    list.appendChild(btn);
  }
}

function renderSystem(system) {
  $("#system-title").textContent = system.name;
  $("#system-short").textContent = "short name: " + system.short_name;
  renderVoiceSettings(system);

  const container = $("#categories");
  container.innerHTML = "";
  for (const category of system.categories) {
    container.appendChild(renderCategory(system, category));
  }
}

function renderVoiceSettings(system) {
  const wrap = $("#voice-selects");
  wrap.innerHTML = "";
  const settingsWrap = $("#system-voice-settings");
  settingsWrap.innerHTML = "";
  for (const lang of catalog.languages) {
    const label = document.createElement("label");
    const tag = document.createElement("span");
    tag.className = "lang-tag";
    tag.textContent = lang;
    const select = document.createElement("select");
    select.dataset.lang = lang;
    fillVoiceSelect(select, system.voices[lang]);
    select.onchange = async () => {
      const voicesCfg = { ...system.voices, [lang]: select.value };
      try {
        setCatalog(await api(`/api/systems/${encodeURIComponent(system.name)}`,
          { method: "PUT", body: JSON.stringify({ voices: voicesCfg }) }));
        toast(`Voice for ${lang} set to ${select.value}`);
      } catch (e) { toast(e.message, true); }
    };
    label.append(tag, select);
    wrap.appendChild(label);
    const selected = system.voices[lang];
    if (selected && !selected.startsWith("custom:")) {
      const settings = (system.voice_settings || {})[lang] || {};
      const key = JSON.stringify(["system", system.name, lang]);
      const path = `/api/systems/${encodeURIComponent(system.name)}/voice-settings/${encodeURIComponent(lang)}`;
      const panel = renderGenerationSettings(settings, key, async (updated) => {
        return api(path, { method: "PUT", body: JSON.stringify({ settings: updated }) });
      }, `Generation settings (${lang})`);
      settingsWrap.appendChild(panel);
    }
  }
  ensureVoices();
}

function fillVoiceSelect(select, selected) {
  select.innerHTML = "";
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = voices ? "— choose voice —" : "loading voices…";
  select.appendChild(placeholder);
  const custom = catalog.custom_voices || [];
  if (custom.length) {
    const group = document.createElement("optgroup");
    group.label = "Custom voices";
    for (const cv of custom) {
      const opt = document.createElement("option");
      opt.value = "custom:" + cv.name;
      opt.textContent = `★ ${cv.name} (${cv.language})`;
      opt.selected = opt.value === selected;
      group.appendChild(opt);
    }
    select.appendChild(group);
  }
  const builtinSelected = selected && !selected.startsWith("custom:");
  for (const v of voices || (builtinSelected ? [selected] : [])) {
    const opt = document.createElement("option");
    opt.value = opt.textContent = v;
    opt.selected = v === selected;
    select.appendChild(opt);
  }
}

async function ensureVoices() {
  if (voices || ensureVoices._loading) return;
  ensureVoices._loading = true;
  try {
    const data = await api("/api/voices");   // first call loads the model
    voices = data.voices;
    const h = document.querySelector("#voice-settings h3 .muted");
    if (data.backend) h.textContent += ` — engine: ${data.backend}` +
      (data.backend === "mlx" ? " (Apple GPU)" : ` on ${data.device}`);
    document.querySelectorAll("#voice-selects select").forEach((select) => {
      const system = catalog.systems.find((s) => s.name === currentSystem);
      if (system) fillVoiceSelect(select, system.voices[select.dataset.lang]);
    });
  } catch (e) {
    toast("Could not load voices: " + e.message, true);
  } finally {
    ensureVoices._loading = false;
  }
}

function renderCategory(system, category) {
  const box = document.createElement("div");
  box.className = "category";

  const header = document.createElement("header");
  const title = document.createElement("h3");
  title.textContent = category.name;
  const headerTools = document.createElement("div");
  headerTools.className = "header-tools";
  const del = document.createElement("button");
  del.className = "danger small";
  del.textContent = "Delete category";
  del.onclick = async () => {
    if (!confirm(`Delete category "${category.name}" and its asset texts?`)) return;
    try {
      setCatalog(await api(`/api/systems/${encodeURIComponent(system.name)}` +
        `/categories/${encodeURIComponent(category.name)}`, { method: "DELETE" }));
    } catch (e) { toast(e.message, true); }
  };
  headerTools.append(del, menuButton("Category options", [{
    label: "Rename category…",
    action: async () => {
      const newName = prompt("New category name:", category.name);
      if (!newName || newName.trim() === category.name) return;
      try {
        setCatalog(await api(`/api/systems/${encodeURIComponent(system.name)}` +
          `/categories/${encodeURIComponent(category.name)}`, {
            method: "PUT", body: JSON.stringify({ name: newName.trim() }),
          }));
        toast(`Renamed to "${newName.trim()}"`);
      } catch (e) { toast(e.message, true); }
    },
  }]));
  header.append(title, headerTools);
  box.appendChild(header);

  if (category.assets.length) {
    const table = document.createElement("table");
    table.className = "asset-grid";
    const thead = table.createTHead().insertRow();
    for (const col of ["Asset", ...catalog.languages.map((l) => l.toUpperCase()), ""]) {
      const th = document.createElement("th");
      th.textContent = col;
      thead.appendChild(th);
    }
    const tbody = table.createTBody();
    for (const asset of category.assets) {
      tbody.appendChild(renderAssetRow(system, category, asset));
    }
    box.appendChild(table);
  }

  const form = document.createElement("form");
  form.className = "add-asset-form";
  form.innerHTML = `
    <input name="name" placeholder="New asset name" required>
    <input name="short" placeholder="short_name" required
           pattern="[a-z0-9]+([_-][a-z0-9]+)*" title="lowercase, digits, _ -">
    <button type="submit">+ Add asset</button>`;
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      setCatalog(await api(`/api/systems/${encodeURIComponent(system.name)}` +
        `/categories/${encodeURIComponent(category.name)}/assets`, {
          method: "POST",
          body: JSON.stringify({ name: form.name.value,
                                 short_name: form.short.value }),
        }));
    } catch (e) { toast(e.message, true); }
  };
  box.appendChild(form);
  return box;
}

function renderAssetRow(system, category, asset) {
  const row = document.createElement("tr");

  const nameCell = row.insertCell();
  nameCell.className = "asset-name";
  nameCell.innerHTML = `<strong>${asset.name}</strong>
    <span class="short muted">${system.short_name}_${asset.short_name}_…</span>`;

  for (const lang of catalog.languages) {
    row.appendChild(renderLangCell(system, category, asset, lang));
  }

  const toolCell = row.insertCell();
  toolCell.className = "row-tools";
  const del = document.createElement("button");
  del.className = "danger small";
  del.textContent = "✕";
  del.title = "Delete asset";
  del.onclick = async () => {
    if (!confirm(`Delete asset "${asset.name}"?`)) return;
    try {
      setCatalog(await api(`/api/systems/${encodeURIComponent(system.name)}` +
        `/categories/${encodeURIComponent(category.name)}` +
        `/assets/${encodeURIComponent(asset.name)}`, { method: "DELETE" }));
    } catch (e) { toast(e.message, true); }
  };
  const others = system.categories.filter((c) => c.name !== category.name);
  const moveItems = others.length
    ? others.map((c) => ({
        label: `Move to "${c.name}"`,
        action: async () => {
          try {
            setCatalog(await api(`/api/systems/${encodeURIComponent(system.name)}` +
              `/categories/${encodeURIComponent(category.name)}` +
              `/assets/${encodeURIComponent(asset.name)}/move`, {
                method: "POST",
                body: JSON.stringify({ to_category: c.name }),
              }));
            toast(`Moved "${asset.name}" to "${c.name}"`);
          } catch (e) { toast(e.message, true); }
        },
      }))
    : [{ label: "No other categories", disabled: true, action: () => {} }];
  toolCell.append(del, menuButton("Move asset", moveItems));
  return row;
}

function renderLangCell(system, category, asset, lang) {
  const cell = document.createElement("td");
  cell.className = "lang-cell";
  const status = asset.status[lang];

  const textarea = document.createElement("textarea");
  textarea.rows = 1;
  textarea.placeholder = `Text (${lang})…`;
  textarea.title = "Tip: [[en]] / [[nl]] switches the voice mid-text, e.g. " +
    "\"Welkom. [[en]] For English, press nine. [[nl]] De praktijk is…\"";
  textarea.value = (asset.texts || {})[lang] || "";
  textarea.oninput = () => autoGrow(textarea);
  textarea.onchange = async () => {
    try {
      // Update in place rather than re-rendering the whole page, so the
      // layout (and scroll position) doesn't jump when leaving the cell.
      const data = await api(`/api/systems/${encodeURIComponent(system.name)}` +
        `/categories/${encodeURIComponent(category.name)}` +
        `/assets/${encodeURIComponent(asset.name)}`, {
          method: "PUT",
          body: JSON.stringify({ texts: { [lang]: textarea.value } }),
        });
      catalog = data;   // keep state fresh without a re-render
      const fresh = data.systems.find((s) => s.name === system.name)
        ?.categories.find((c) => c.name === category.name)
        ?.assets.find((a) => a.name === asset.name);
      if (fresh) {
        asset.texts = fresh.texts;
        const st = fresh.status[lang];
        badge.className = "badge " + st.state;
        badge.textContent = STATE_LABELS[st.state];
        gen.disabled = st.state === "empty";
      }
    } catch (e) { toast(e.message, true); }
  };
  cell.appendChild(textarea);
  requestAnimationFrame(() => autoGrow(textarea));

  const tools = document.createElement("div");
  tools.className = "cell-tools";

  const badge = document.createElement("span");
  badge.className = "badge " + status.state;
  badge.textContent = STATE_LABELS[status.state];
  tools.appendChild(badge);

  const gen = document.createElement("button");
  gen.className = "small";
  gen.textContent = "Generate";
  gen.disabled = status.state === "empty";
  gen.onclick = async () => {
    gen.disabled = true;
    gen.textContent = "Generating…";
    try {
      // Update this cell in place — a full re-render makes the page jump.
      const data = await api("/api/generate", {
        method: "POST",
        body: JSON.stringify({ system: system.name, category: category.name,
                               asset: asset.name, language: lang }),
      });
      catalog = data;
      const fresh = data.systems.find((s) => s.name === system.name)
        ?.categories.find((c) => c.name === category.name)
        ?.assets.find((a) => a.name === asset.name);
      if (fresh) {
        asset.status[lang] = fresh.status[lang];
        const st = fresh.status[lang];
        badge.className = "badge " + st.state;
        badge.textContent = STATE_LABELS[st.state];
        if (st.file) updateMedia(st);
      }
      toast(`Generated ${asset.name} [${lang}]`);
    } catch (e) {
      toast(e.message, true);
    } finally {
      gen.disabled = false;
      gen.textContent = "Generate";
    }
  };
  tools.appendChild(gen);

  let audio = null, dl = null;
  function updateMedia(st) {
    if (!audio) {
      audio = document.createElement("audio");
      audio.controls = true;
      audio.preload = "none";
      tools.appendChild(audio);
      dl = document.createElement("a");
      dl.className = "download-link";
      dl.textContent = "⬇ MP3";
      tools.appendChild(dl);
    }
    audio.src = mediaUrl(st);          // mtime query busts the old cache
    dl.href = mediaUrl(st);
    dl.download = st.file.split("/").pop();   // e.g. jamil_welcome_nl.mp3
    dl.title = "Download " + dl.download;
  }
  if (status.file) updateMedia(status);
  cell.appendChild(tools);
  return cell;
}

// ── custom voices ─────────────────────────────────────────────────────────────
function renderVoicesPanel() {
  const list = $("#voice-list");
  list.innerHTML = "";
  const custom = catalog.custom_voices || [];
  if (!custom.length) {
    list.innerHTML = '<p class="muted">No custom voices yet.</p>';
  }
  for (const cv of custom) {
    const card = document.createElement("div");
    card.className = "voice-card";
    const head = document.createElement("div");
    head.className = "voice-card-head";
    head.innerHTML = `<strong>★ ${cv.name}</strong>
      <span class="lang-tag">${cv.language}</span>
      <span class="muted">${cv.seconds ? cv.seconds + " s reference" : ""}</span>`;
    const del = document.createElement("button");
    del.className = "danger small";
    del.textContent = "Delete";
    del.onclick = async () => {
      if (!confirm(`Delete custom voice "${cv.name}"?`)) return;
      try {
        setCatalog(await api(`/api/custom-voices/${encodeURIComponent(cv.name)}`,
          { method: "DELETE" }));
      } catch (e) { toast(e.message, true); }
    };
    head.appendChild(del);
    card.appendChild(head);

    const audio = document.createElement("audio");
    audio.controls = true;
    audio.preload = "none";
    audio.src = "/voice-media/" + cv.file.split("/").slice(1)
      .map(encodeURIComponent).join("/");
    card.appendChild(audio);

    if (cv.reference_text) {
      const text = document.createElement("p");
      text.className = "muted voice-ref-text";
      text.textContent = "“" + cv.reference_text + "”";
      card.appendChild(text);
    }
    const path = `/api/custom-voices/${encodeURIComponent(cv.name)}`;
    card.appendChild(renderGenerationSettings(cv.settings || {},
      JSON.stringify(["custom", cv.name]),
      async (updated) => api(path, { method: "PUT",
        body: JSON.stringify({ settings: updated }) })));
    list.appendChild(card);
  }

  const langSelect = $("#add-voice-form select[name=language]");
  if (!langSelect.options.length) {
    for (const lang of catalog.languages) {
      const opt = document.createElement("option");
      opt.value = opt.textContent = lang;
      langSelect.appendChild(opt);
    }
  }
}

const VOICE_SETTING_FIELDS = [
  { key: "speed", label: "Speed", hint: "0.5–2.0 · 1.0 = normal, higher = faster",
    attrs: { type: "number", step: "0.05", min: "0.5", max: "2" } },
  { key: "preset", label: "Preset", hint: "decoding style", select: ["", "stable", "expressive"] },
  { key: "temperature", label: "Temperature", hint: "0.05–2.0 · higher = more varied",
    attrs: { type: "number", step: "0.05", min: "0.05", max: "2" } },
  { key: "top_p", label: "Top-p", hint: "0.05–1.0",
    attrs: { type: "number", step: "0.05", min: "0.05", max: "1" } },
  { key: "top_k", label: "Top-k", hint: "1–500",
    attrs: { type: "number", step: "1", min: "1", max: "500" } },
  { key: "min_p", label: "Min-p", hint: "0–1",
    attrs: { type: "number", step: "0.01", min: "0", max: "1" } },
  { key: "seed", label: "Seed", hint: "fixed number = reproducible output",
    attrs: { type: "number", step: "1", min: "0" } },
];

const openSettings = new Set();   // keep settings panels open across re-renders

function renderGenerationSettings(settings, key, saveSettings, title = "Generation settings") {
  const details = document.createElement("details");
  details.className = "voice-settings";
  details.open = openSettings.has(key);
  details.ontoggle = () => {
    if (details.open) openSettings.add(key);
    else openSettings.delete(key);
  };
  const changed = Object.keys(settings).length;
  const summary = document.createElement("summary");
  summary.textContent = title + (changed ? ` (${changed} customized)` : "");
  details.appendChild(summary);
  const grid = document.createElement("div");
  grid.className = "voice-settings-grid";
  const inputs = {};
  for (const field of VOICE_SETTING_FIELDS) {
    const label = document.createElement("label");
    label.innerHTML = `${field.label} <span class="muted">${field.hint}</span>`;
    let input;
    if (field.select) {
      input = document.createElement("select");
      for (const v of field.select) {
        const opt = document.createElement("option");
        opt.value = v;
        opt.textContent = v || "(model default)";
        input.appendChild(opt);
      }
      input.value = settings[field.key] ?? "";
    } else {
      input = document.createElement("input");
      Object.assign(input, field.attrs);
      input.placeholder = field.key === "speed" ? "1.0" : "model default";
      input.value = settings[field.key] ?? "";
    }
    inputs[field.key] = input;
    label.appendChild(input);
    grid.appendChild(label);
  }
  const save = document.createElement("button");
  save.className = "primary small";
  save.textContent = "Save settings";
  save.onclick = async () => {
    const body = {};
    for (const [key, input] of Object.entries(inputs)) body[key] = input.value;
    try {
      setCatalog(await saveSettings(body));
      toast("Settings saved — regenerate assets to hear the difference.");
    } catch (e) { toast(e.message, true); }
  };
  const reset = document.createElement("button");
  reset.className = "small";
  reset.textContent = "Reset to defaults";
  reset.onclick = async () => {
    try {
      setCatalog(await saveSettings({}));
      toast("Settings reset to model defaults.");
    } catch (e) { toast(e.message, true); }
  };
  const row = document.createElement("div");
  row.className = "voice-settings-actions";
  row.append(save, reset);
  details.append(grid, row);
  return details;
}

$("#custom-voices-nav").onclick = () => { currentView = "voices"; render(); };

$("#add-voice-form").onsubmit = async (ev) => {
  ev.preventDefault();
  const form = ev.target;
  const data = new FormData(form);
  const btn = form.querySelector("button[type=submit]");
  btn.disabled = true;
  btn.textContent = "Uploading…";
  try {
    const res = await fetch("/api/custom-voices", { method: "POST", body: data });
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail || detail; } catch {}
      throw new Error(detail);
    }
    setCatalog(await res.json());
    form.reset();
    toast("Custom voice added — it is now selectable as a system voice.");
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "Add voice";
  }
};

// ── batch generation ──────────────────────────────────────────────────────────
async function startBatch() {
  try {
    const job = await api("/api/batch", {
      method: "POST",
      body: JSON.stringify({ system: currentSystem,
                             only_pending: $("#only-pending").checked }),
    });
    if (!job.started) { toast("Nothing to generate — everything is up to date."); return; }
    pollBatch();
  } catch (e) { toast(e.message, true); }
}

function pollBatch() {
  clearInterval(batchTimer);
  batchTimer = setInterval(async () => {
    let job;
    try { job = await api("/api/batch"); } catch { return; }
    const panel = $("#batch-progress");
    panel.hidden = !job.running && job.done === 0;
    $("#batch-bar").max = Math.max(job.total, 1);
    $("#batch-bar").value = job.done;
    $("#batch-label").textContent = job.running
      ? `${job.done}/${job.total} — ${job.current}`
      : `Done: ${job.done}/${job.total}` +
        (job.errors.length ? `, ${job.errors.length} error(s)` : "");
    if (!job.running) {
      clearInterval(batchTimer);
      setTimeout(() => { panel.hidden = true; }, 4000);
      if (job.errors.length) toast(job.errors.join("\n"), true);
      setCatalog(await api("/api/catalog"));
    }
  }, 1000);
}

// ── top-level wiring ──────────────────────────────────────────────────────────
$("#add-system-form").onsubmit = async (ev) => {
  ev.preventDefault();
  try {
    setCatalog(await api("/api/systems", {
      method: "POST",
      body: JSON.stringify({ name: $("#new-system-name").value,
                             short_name: $("#new-system-short").value }),
    }));
    currentSystem = $("#new-system-name").value.trim();
    $("#new-system-name").value = $("#new-system-short").value = "";
    render();
  } catch (e) { toast(e.message, true); }
};

$("#add-category-form").onsubmit = async (ev) => {
  ev.preventDefault();
  try {
    setCatalog(await api(`/api/systems/${encodeURIComponent(currentSystem)}/categories`, {
      method: "POST",
      body: JSON.stringify({ name: $("#new-category-name").value }),
    }));
    $("#new-category-name").value = "";
  } catch (e) { toast(e.message, true); }
};

$("#delete-system-btn").onclick = async () => {
  if (!confirm(`Delete system "${currentSystem}" and all its asset texts?`)) return;
  try {
    setCatalog(await api(`/api/systems/${encodeURIComponent(currentSystem)}`,
      { method: "DELETE" }));
    currentSystem = null;
    render();
  } catch (e) { toast(e.message, true); }
};

$("#batch-btn").onclick = startBatch;
$("#batch-cancel").onclick = () => api("/api/batch", { method: "DELETE" });
$("#export-btn").onclick = () => {
  window.location = `/api/systems/${encodeURIComponent(currentSystem)}/export.xlsx`;
};
async function downloadZip(layout) {
  // Pre-check so a missing-files 404 shows as a toast, not a broken download.
  const url = `/api/systems/${encodeURIComponent(currentSystem)}` +
              `/download.zip?layout=${layout}`;
  const head = await fetch(url, { headers: { Range: "bytes=0-0" } });
  if (!head.ok) {
    let detail = head.statusText;
    try { detail = (await head.json()).detail || detail; } catch {}
    toast(detail, true);
    return;
  }
  window.location = url;
}
$("#zip-btn").replaceWith(menuButton("Download all MP3s of this system", [
  { label: "Flat ZIP — only nl/ and en/ folders",
    action: () => downloadZip("flat") },
  { label: "Deep ZIP — full folder structure",
    action: () => downloadZip("deep") },
], "Download ZIP ▾", ""));

api("/api/catalog").then(setCatalog)
  .catch((e) => toast("Could not load catalog: " + e.message, true));
