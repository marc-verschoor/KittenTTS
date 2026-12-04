"""Voice Asset Manager — a small FastAPI app that maintains TTS voice assets.

Assets are organized by system / category / asset, each in multiple languages.
Every system chooses one voice per language; MP3s land in

    data/MP3/<system name>/<category>/<asset>/<language code>/
        <short system name>_<short asset name>_<language>.mp3

Run with:  .venv/bin/python -m uvicorn app:app --app-dir voice_asset_manager
"""
import io
import json
import re
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

DATA_ROOT = Path(__file__).resolve().parent / "data"
MP3_ROOT = DATA_ROOT / "MP3"
VOICES_DIR = DATA_ROOT / "voices"
CATALOG_PATH = DATA_ROOT / "catalog.json"
STATIC_DIR = Path(__file__).resolve().parent / "static"

DEFAULT_CATALOG = {"languages": ["nl", "en"], "systems": []}

app = FastAPI(title="Voice Asset Manager")

_catalog_lock = threading.RLock()   # guards catalog reads/writes
_model_lock = threading.Lock()      # the TTS model is not re-entrant
_model = None

# One batch job at a time; polled by the frontend.
_job = {"running": False, "total": 0, "done": 0, "current": "", "errors": [],
        "cancel": False}


# ── catalog ───────────────────────────────────────────────────────────────────
def load_catalog():
    if CATALOG_PATH.exists():
        with open(CATALOG_PATH, encoding="utf-8") as f:
            return json.load(f)
    return json.loads(json.dumps(DEFAULT_CATALOG))


def save_catalog(catalog):
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = CATALOG_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    tmp.replace(CATALOG_PATH)


def clean_name(name, what):
    """A safe path component: no separators, no traversal, not empty."""
    name = str(name or "").strip()
    if not name or not re.fullmatch(r"[\w][\w .&()-]*", name, re.UNICODE):
        raise HTTPException(422, f"Invalid {what}: {name!r}. Use letters, digits, "
                                 "spaces, and . _ - & ( ) only.")
    return name


def clean_short(name, what):
    name = str(name or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9]+(?:[_-][a-z0-9]+)*", name):
        raise HTTPException(422, f"Invalid {what}: {name!r}. Use lowercase "
                                 "letters, digits, _ and - only.")
    return name


def find_system(catalog, name):
    for s in catalog["systems"]:
        if s["name"] == name:
            return s
    raise HTTPException(404, f"Unknown system {name!r}")


def find_category(system, name):
    for c in system["categories"]:
        if c["name"] == name:
            return c
    raise HTTPException(404, f"Unknown category {name!r}")


def find_asset(category, name):
    for a in category["assets"]:
        if a["name"] == name:
            return a
    raise HTTPException(404, f"Unknown asset {name!r}")


def asset_path(system, category, asset, lang):
    """MP3/<system>/<category>/<asset>/<lang>/<short_sys>_<short_asset>_<lang>.mp3"""
    filename = f"{system['short_name']}_{asset['short_name']}_{lang}.mp3"
    return MP3_ROOT / system["name"] / category["name"] / asset["name"] / lang / filename


def asset_status(catalog, system, category, asset):
    """Per-language file/staleness info, for the UI."""
    out = {}
    for lang in catalog["languages"]:
        path = asset_path(system, category, asset, lang)
        text = (asset.get("texts") or {}).get(lang, "")
        generated = (asset.get("generated") or {}).get(lang)
        exists = path.is_file()
        if not text.strip():
            state = "empty"
        elif not exists:
            state = "missing"
        # Compare stripped: generation records the stripped text.
        elif generated and generated.get("text") != text.strip():
            state = "stale"
        else:
            state = "ok"
        out[lang] = {
            "state": state,
            "file": str(path.relative_to(MP3_ROOT)) if exists else None,
            "mtime": path.stat().st_mtime if exists else None,
        }
    return out


def catalog_view(catalog):
    """The catalog plus derived per-asset status, as sent to the frontend."""
    view = json.loads(json.dumps(catalog))
    view.setdefault("custom_voices", [])
    for system in view["systems"]:
        for category in system["categories"]:
            for asset in category["assets"]:
                asset["status"] = asset_status(catalog, system, category, asset)
    return view


# ── TTS ───────────────────────────────────────────────────────────────────────
# Built-in voices named after a non-English language (e.g. "Dutch",
# "DutchBaker", "GermanProfessor"). These must never go through the model's
# English-tuned text normalizer, which mangles other languages.
NON_ENGLISH_VOICE_PREFIXES = (
    "Arabic", "Chinese", "Dutch", "French", "German", "Hindi", "Indonesian",
    "Italian", "Japanese", "Korean", "Polish", "Portuguese", "Russian",
    "Spanish", "Turkish",
)


def should_normalize(lang, voice):
    """Normalize only English text spoken by an English voice."""
    return lang == "en" and not str(voice).startswith(NON_ENGLISH_VOICE_PREFIXES)


CUSTOM_PREFIX = "custom:"

# Per-voice generation settings, validated on save.
# speed is applied after generation as a pitch-preserving time stretch;
# the rest map onto model.generate's decoding arguments.
VOICE_SETTINGS = {
    "speed":       (0.5, 2.0, float),
    "temperature": (0.05, 2.0, float),
    "top_p":       (0.05, 1.0, float),
    "min_p":       (0.0, 1.0, float),
    "top_k":       (1, 500, int),
    "seed":        (0, 2**31 - 1, int),
}
VOICE_PRESETS = ("stable", "expressive")


def clean_voice_settings(raw):
    """Validate a settings dict; empty values mean 'use the model default'."""
    if not isinstance(raw, dict):
        raise HTTPException(422, "settings must be an object")
    out = {}
    for key, value in raw.items():
        if value in (None, ""):
            continue
        if key == "preset":
            if value not in VOICE_PRESETS:
                raise HTTPException(422, f"preset must be one of {VOICE_PRESETS}")
            out[key] = value
            continue
        if key not in VOICE_SETTINGS:
            raise HTTPException(422, f"Unknown setting {key!r}. Valid: "
                                     f"{['preset', *VOICE_SETTINGS]}")
        lo, hi, cast = VOICE_SETTINGS[key]
        try:
            value = cast(float(value))
        except (TypeError, ValueError):
            raise HTTPException(422, f"{key} must be a number")
        if not lo <= value <= hi:
            raise HTTPException(422, f"{key} must be between {lo} and {hi}")
        out[key] = value
    return out


def speaker_kwargs(catalog, voice_name, lang):
    """How to pass this voice to `model.generate`: (speaker kwargs, normalize,
    per-voice generation settings).

    Built-in voices go through `voice=`. A "custom:<name>" voice becomes a
    cloning call with `reference=` / `reference_text=`.
    """
    voice_name = str(voice_name)
    if not voice_name.startswith(CUSTOM_PREFIX):
        return {"voice": voice_name}, should_normalize(lang, voice_name), {}
    name = voice_name[len(CUSTOM_PREFIX):]
    for cv in catalog.get("custom_voices", []):
        if cv["name"] == name:
            ref = DATA_ROOT / cv["file"]
            if not ref.is_file():
                raise HTTPException(422, f"Reference audio for custom voice "
                                         f"{name!r} is missing on disk")
            return ({"reference": str(ref),
                     "reference_text": (cv.get("reference_text") or "").strip() or None},
                    lang == "en" and cv.get("language") == "en",
                    cv.get("settings") or {})
    raise HTTPException(422, f"Unknown custom voice {name!r}")


# App-level language directives: "[[en]] For English press nine. [[nl]] De praktijk…"
# switches the remainder of the text to that language's configured system voice.
LANG_DIRECTIVE = re.compile(r"\[\[\s*([a-z]{2}(?:-[a-z]{2})?)\s*\]\]", re.IGNORECASE)


def split_language_segments(text, default_lang):
    """[(lang, chunk), …] — the text split on [[xx]] directives."""
    segments, pos, lang = [], 0, default_lang
    for m in LANG_DIRECTIVE.finditer(text):
        chunk = text[pos:m.start()].strip()
        if chunk:
            segments.append((lang, chunk))
        lang, pos = m.group(1).lower(), m.end()
    chunk = text[pos:].strip()
    if chunk:
        segments.append((lang, chunk))
    return segments or [(default_lang, text.strip())]


def detect_backend():
    """The fastest available backend, with the checks spelled out:
    MLX on an Apple-silicon Mac that has mlx installed, otherwise PyTorch
    (which uses CUDA by itself when available)."""
    import platform
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        try:
            import mlx.core as mx
            if mx.metal.is_available():
                return "mlx"
        except ImportError:
            pass
    try:
        import torch
        if torch.cuda.is_available():
            return "torch"          # KittenTTS puts the model on CUDA itself
    except ImportError:
        pass
    return "torch"                  # CPU fallback


def get_model():
    global _model
    with _model_lock:
        if _model is None:
            from kittenml import KittenTTS
            backend = detect_backend()
            print(f"[voice-asset-manager] loading KittenTTS 2, backend={backend}")
            _model = KittenTTS("KittenML/kitten-tts-2", backend=backend)
            print(f"[voice-asset-manager] backend={_model.backend}, "
                  f"audio decoding on {_model.device}")
        return _model


def generate_one(system, category, asset, lang):
    """Synthesize one asset in one language and write its MP3. Returns the path."""
    text = (asset.get("texts") or {}).get(lang, "").strip()
    if not text:
        raise HTTPException(422, f"No text for {asset['name']!r} in {lang!r}")
    voices_cfg = system.get("voices") or {}
    segments = split_language_segments(text, lang)
    for seg_lang, _ in segments:
        if not voices_cfg.get(seg_lang):
            raise HTTPException(422, f"System {system['name']!r} has no voice "
                                     f"configured for language {seg_lang!r}")
    import numpy as np
    import soundfile as sf
    with _catalog_lock:
        fresh = load_catalog()      # custom-voice definitions live here
    model = get_model()
    waves = []
    with _model_lock:
        for seg_lang, seg_text in segments:
            kwargs, normalize, vs = speaker_kwargs(fresh, voices_cfg[seg_lang], seg_lang)
            if not str(voices_cfg[seg_lang]).startswith(CUSTOM_PREFIX):
                vs = (system.get("voice_settings") or {}).get(seg_lang, {})
            gen_kw = {k: vs[k] for k in ("preset", "temperature", "top_k",
                                         "top_p", "min_p") if k in vs}
            if "seed" in vs:
                gen_kw["advanced"] = {"seed": vs["seed"]}
            wav = model.generate(seg_text, normalize=normalize, **kwargs, **gen_kw)
            speed = vs.get("speed")
            if speed and abs(speed - 1.0) > 1e-3:
                import librosa
                # Pitch-preserving: >1 is faster, <1 slower.
                wav = librosa.effects.time_stretch(wav, rate=float(speed))
            waves.append(wav)
        sample_rate = model.sample_rate
    gap = np.zeros(int(0.25 * sample_rate), dtype=waves[0].dtype)
    audio = waves[0] if len(waves) == 1 else np.concatenate(
        [w for pair in zip(waves, [gap] * len(waves)) for w in pair][:-1])
    path = asset_path(system, category, asset, lang)
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), audio, sample_rate)
    asset.setdefault("generated", {})[lang] = {"text": text, "at": time.time(),
                                               "voice": voices_cfg.get(lang)}
    return path


# ── API: catalog & settings ───────────────────────────────────────────────────
@app.get("/api/catalog")
def api_catalog():
    with _catalog_lock:
        return catalog_view(load_catalog())


@app.get("/api/voices")
def api_voices():
    model = get_model()
    return {"voices": model.available_voices,
            "backend": model.backend, "device": str(model.device)}


# ── API: systems ──────────────────────────────────────────────────────────────
@app.post("/api/systems")
def api_add_system(body: dict = Body(...)):
    name = clean_name(body.get("name"), "system name")
    short = clean_short(body.get("short_name"), "short system name")
    with _catalog_lock:
        catalog = load_catalog()
        if any(s["name"] == name for s in catalog["systems"]):
            raise HTTPException(409, f"System {name!r} already exists")
        catalog["systems"].append({"name": name, "short_name": short,
                                   "voices": body.get("voices") or {},
                                   "categories": []})
        save_catalog(catalog)
        return catalog_view(catalog)


@app.put("/api/systems/{system}")
def api_update_system(system: str, body: dict = Body(...)):
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
        if "short_name" in body:
            sys_["short_name"] = clean_short(body["short_name"], "short system name")
        if "voices" in body:
            sys_["voices"] = {k: v for k, v in dict(body["voices"]).items() if v}
        save_catalog(catalog)
        return catalog_view(catalog)


@app.put("/api/systems/{system}/voice-settings/{lang}")
def api_update_system_voice_settings(system: str, lang: str, body: dict = Body(...)):
    settings = clean_voice_settings(body.get("settings"))
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
        if lang not in catalog["languages"]:
            raise HTTPException(422, f"Unknown language {lang!r}")
        voice_settings = sys_.setdefault("voice_settings", {})
        if settings:
            voice_settings[lang] = settings
        else:
            voice_settings.pop(lang, None)
        save_catalog(catalog)
        return catalog_view(catalog)


@app.delete("/api/systems/{system}")
def api_delete_system(system: str):
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
        catalog["systems"].remove(sys_)
        save_catalog(catalog)
        return catalog_view(catalog)


# ── API: categories ───────────────────────────────────────────────────────────
@app.post("/api/systems/{system}/categories")
def api_add_category(system: str, body: dict = Body(...)):
    name = clean_name(body.get("name"), "category name")
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
        if any(c["name"] == name for c in sys_["categories"]):
            raise HTTPException(409, f"Category {name!r} already exists")
        sys_["categories"].append({"name": name, "assets": []})
        save_catalog(catalog)
        return catalog_view(catalog)


@app.put("/api/systems/{system}/categories/{category}")
def api_rename_category(system: str, category: str, body: dict = Body(...)):
    new_name = clean_name(body.get("name"), "category name")
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
        cat = find_category(sys_, category)
        if new_name == category:
            return catalog_view(catalog)
        if any(c["name"] == new_name for c in sys_["categories"]):
            raise HTTPException(409, f"Category {new_name!r} already exists")
        old_dir = MP3_ROOT / sys_["name"] / category
        new_dir = MP3_ROOT / sys_["name"] / new_name
        if new_dir.exists():
            raise HTTPException(409, f"Folder {new_dir.name!r} already exists on disk")
        cat["name"] = new_name
        if old_dir.is_dir():
            old_dir.rename(new_dir)      # keeps all generated MP3s
        save_catalog(catalog)
        return catalog_view(catalog)


@app.delete("/api/systems/{system}/categories/{category}")
def api_delete_category(system: str, category: str):
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
        sys_["categories"].remove(find_category(sys_, category))
        save_catalog(catalog)
        return catalog_view(catalog)


# ── API: assets ───────────────────────────────────────────────────────────────
@app.post("/api/systems/{system}/categories/{category}/assets")
def api_add_asset(system: str, category: str, body: dict = Body(...)):
    name = clean_name(body.get("name"), "asset name")
    short = clean_short(body.get("short_name"), "short asset name")
    with _catalog_lock:
        catalog = load_catalog()
        cat = find_category(find_system(catalog, system), category)
        if any(a["name"] == name for a in cat["assets"]):
            raise HTTPException(409, f"Asset {name!r} already exists")
        cat["assets"].append({"name": name, "short_name": short,
                              "texts": {}, "generated": {}})
        save_catalog(catalog)
        return catalog_view(catalog)


@app.put("/api/systems/{system}/categories/{category}/assets/{asset}")
def api_update_asset(system: str, category: str, asset: str, body: dict = Body(...)):
    with _catalog_lock:
        catalog = load_catalog()
        a = find_asset(find_category(find_system(catalog, system), category), asset)
        if "short_name" in body:
            a["short_name"] = clean_short(body["short_name"], "short asset name")
        if "texts" in body:
            texts = dict(body["texts"])
            a.setdefault("texts", {}).update(
                {k: str(v) for k, v in texts.items()})
        save_catalog(catalog)
        return catalog_view(catalog)


@app.post("/api/systems/{system}/categories/{category}/assets/{asset}/move")
def api_move_asset(system: str, category: str, asset: str, body: dict = Body(...)):
    """Move an asset (and its generated MP3s) to another category."""
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
        source = find_category(sys_, category)
        target = find_category(sys_, body.get("to_category"))
        a = find_asset(source, asset)
        if target is source:
            return catalog_view(catalog)
        if any(x["name"] == a["name"] for x in target["assets"]):
            raise HTTPException(409, f"Asset {a['name']!r} already exists in "
                                     f"{target['name']!r}")
        old_dir = MP3_ROOT / sys_["name"] / source["name"] / a["name"]
        new_dir = MP3_ROOT / sys_["name"] / target["name"] / a["name"]
        if new_dir.exists():
            raise HTTPException(409, f"Folder for {a['name']!r} already exists in "
                                     f"{target['name']!r} on disk")
        source["assets"].remove(a)
        target["assets"].append(a)
        if old_dir.is_dir():
            new_dir.parent.mkdir(parents=True, exist_ok=True)
            old_dir.rename(new_dir)      # keeps all generated MP3s
        save_catalog(catalog)
        return catalog_view(catalog)


@app.delete("/api/systems/{system}/categories/{category}/assets/{asset}")
def api_delete_asset(system: str, category: str, asset: str):
    with _catalog_lock:
        catalog = load_catalog()
        cat = find_category(find_system(catalog, system), category)
        cat["assets"].remove(find_asset(cat, asset))
        save_catalog(catalog)
        return catalog_view(catalog)


# ── API: generation ───────────────────────────────────────────────────────────
@app.post("/api/generate")
def api_generate(body: dict = Body(...)):
    """Generate one asset in one language, synchronously."""
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, body.get("system"))
        cat = find_category(sys_, body.get("category"))
        a = find_asset(cat, body.get("asset"))
        lang = body.get("language")
        if lang not in catalog["languages"]:
            raise HTTPException(422, f"Unknown language {lang!r}")
    generate_one(sys_, cat, a, lang)
    with _catalog_lock:
        # Re-read so concurrent edits elsewhere in the catalog are kept.
        fresh = load_catalog()
        fa = find_asset(find_category(find_system(fresh, sys_["name"]),
                                      cat["name"]), a["name"])
        fa.setdefault("generated", {})[lang] = a["generated"][lang]
        save_catalog(fresh)
        return catalog_view(fresh)


def _batch_targets(catalog, system=None, category=None, only_pending=True):
    for sys_ in catalog["systems"]:
        if system and sys_["name"] != system:
            continue
        for cat in sys_["categories"]:
            if category and cat["name"] != category:
                continue
            for a in cat["assets"]:
                status = asset_status(catalog, sys_, cat, a)
                for lang in catalog["languages"]:
                    if not (a.get("texts") or {}).get(lang, "").strip():
                        continue
                    if only_pending and status[lang]["state"] == "ok":
                        continue
                    yield sys_, cat, a, lang


def _run_batch(targets):
    for sys_, cat, a, lang in targets:
        if _job["cancel"]:
            break
        _job["current"] = f"{sys_['name']} / {cat['name']} / {a['name']} [{lang}]"
        try:
            generate_one(sys_, cat, a, lang)
            with _catalog_lock:
                catalog = load_catalog()
                fa = find_asset(find_category(find_system(catalog, sys_["name"]),
                                              cat["name"]), a["name"])
                fa.setdefault("generated", {})[lang] = a["generated"][lang]
                save_catalog(catalog)
        except Exception as e:  # keep going; report at the end
            _job["errors"].append(f"{_job['current']}: {e}")
        _job["done"] += 1
    _job.update(running=False, current="")


@app.post("/api/batch")
def api_batch(body: dict = Body(default={})):
    """Generate many assets in a background thread; poll /api/batch for progress."""
    if _job["running"]:
        raise HTTPException(409, "A batch is already running")
    with _catalog_lock:
        catalog = load_catalog()
        targets = list(_batch_targets(
            catalog, body.get("system"), body.get("category"),
            only_pending=body.get("only_pending", True)))
    if not targets:
        return {"started": False, "total": 0, **_job}
    _job.update(running=True, total=len(targets), done=0, current="",
                errors=[], cancel=False)
    threading.Thread(target=_run_batch, args=(targets,), daemon=True).start()
    return {"started": True, **_job}


@app.get("/api/batch")
def api_batch_status():
    return _job


@app.delete("/api/batch")
def api_batch_cancel():
    _job["cancel"] = True
    return _job


# ── API: custom voices ────────────────────────────────────────────────────────
VOICE_AUDIO_EXTS = {".wav", ".mp3", ".flac", ".ogg"}
VOICE_MAX_BYTES = 10 * 1024 * 1024


@app.post("/api/custom-voices")
async def api_add_custom_voice(name: str = Form(...), language: str = Form(...),
                               reference_text: str = Form(""),
                               audio: UploadFile = File(...)):
    """Register a custom voice: reference audio (WAV/MP3/FLAC/OGG, 2-30 s of a
    single speaker) plus its transcript."""
    name = clean_name(name, "voice name")
    ext = Path(audio.filename or "").suffix.lower()
    if ext not in VOICE_AUDIO_EXTS:
        raise HTTPException(422, "Reference audio must be WAV, MP3, FLAC or OGG")
    data = await audio.read()
    if len(data) > VOICE_MAX_BYTES:
        raise HTTPException(413, "Reference audio is larger than 10 MB")
    with _catalog_lock:
        catalog = load_catalog()
        if language not in catalog["languages"]:
            raise HTTPException(422, f"Unknown language {language!r}")
        voices = catalog.setdefault("custom_voices", [])
        if any(v["name"] == name for v in voices):
            raise HTTPException(409, f"Custom voice {name!r} already exists")
        folder = VOICES_DIR / name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"reference{ext}"
        path.write_bytes(data)
        try:
            import librosa
            seconds = librosa.get_duration(path=str(path))
        except Exception as e:
            path.unlink(missing_ok=True)
            raise HTTPException(422, f"Could not read the audio file: {e}")
        if not 2.0 <= seconds <= 30.0:
            path.unlink(missing_ok=True)
            raise HTTPException(422, f"Reference audio is {seconds:.1f}s long; "
                                     "it must be 2 to 30 seconds (5-30 s is ideal)")
        voices.append({"name": name, "language": language,
                       "reference_text": reference_text.strip(),
                       "file": str(path.relative_to(DATA_ROOT)),
                       "seconds": round(seconds, 1), "created_at": time.time()})
        save_catalog(catalog)
        return catalog_view(catalog)


@app.put("/api/custom-voices/{name}")
def api_update_custom_voice(name: str, body: dict = Body(...)):
    """Update a custom voice's generation settings and/or reference text."""
    with _catalog_lock:
        catalog = load_catalog()
        voice = next((v for v in catalog.setdefault("custom_voices", [])
                      if v["name"] == name), None)
        if voice is None:
            raise HTTPException(404, f"Unknown custom voice {name!r}")
        if "settings" in body:
            voice["settings"] = clean_voice_settings(body["settings"])
        if "reference_text" in body:
            voice["reference_text"] = str(body["reference_text"]).strip()
        save_catalog(catalog)
        return catalog_view(catalog)


@app.delete("/api/custom-voices/{name}")
def api_delete_custom_voice(name: str):
    with _catalog_lock:
        catalog = load_catalog()
        voices = catalog.setdefault("custom_voices", [])
        voice = next((v for v in voices if v["name"] == name), None)
        if voice is None:
            raise HTTPException(404, f"Unknown custom voice {name!r}")
        used_by = [s["name"] for s in catalog["systems"]
                   if f"{CUSTOM_PREFIX}{name}" in (s.get("voices") or {}).values()]
        if used_by:
            raise HTTPException(409, f"Custom voice {name!r} is the configured "
                                     f"voice of: {', '.join(used_by)}. Change "
                                     "those systems first.")
        voices.remove(voice)
        save_catalog(catalog)
        folder = VOICES_DIR / name
        if folder.is_dir():
            import shutil
            shutil.rmtree(folder)
        return catalog_view(catalog)


# ── API: export & bulk download ──────────────────────────────────────────────
STATE_LABELS = {"ok": "up to date", "stale": "outdated",
                "missing": "not generated", "empty": "no text"}
STATE_COLORS = {"ok": "C6EFCE", "stale": "FFEB9C",
                "missing": "FFC7CE", "empty": "E7E6E6"}


def _sheet_title(name, taken):
    """A legal, unique Excel sheet title (max 31 chars, no []:*?/\\)."""
    title = re.sub(r"[\[\]:*?/\\]", " ", name).strip()[:31] or "Sheet"
    base, n = title, 2
    while title.lower() in taken:
        suffix = f" ({n})"
        title, n = base[:31 - len(suffix)] + suffix, n + 1
    taken.add(title.lower())
    return title


@app.get("/api/systems/{system}/export.xlsx")
def api_export_excel(system: str):
    """The system as a workbook: a cover page plus one tab per category,
    assets listed with their languages side by side like the web UI."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
    langs = catalog["languages"]

    wb = Workbook()
    bold = Font(bold=True)
    wrap = Alignment(wrap_text=True, vertical="top")

    # ── cover page ──
    cover = wb.active
    cover.title = "Cover"
    cover["B2"] = "Voice Asset Export"
    cover["B2"].font = Font(bold=True, size=16)
    rows = [("System name", sys_["name"]),
            ("Short name", sys_["short_name"]),
            ("Date of export", datetime.now().strftime("%Y-%m-%d %H:%M")),
            ("Languages supported", ", ".join(langs))]
    rows += [(f"Voice ({lang})", (sys_.get("voices") or {}).get(lang, "— not set —"))
             for lang in langs]
    rows += [("Categories", len(sys_["categories"])),
             ("Assets", sum(len(c["assets"]) for c in sys_["categories"]))]
    for i, (label, value) in enumerate(rows, start=4):
        cover[f"B{i}"], cover[f"C{i}"] = label, value
        cover[f"B{i}"].font = bold
    cover.column_dimensions["B"].width = 24
    cover.column_dimensions["C"].width = 50

    # ── one tab per category ──
    taken = {"cover"}
    for category in sys_["categories"]:
        ws = wb.create_sheet(_sheet_title(category["name"], taken))
        headers = ["Asset", "Short name"]
        for lang in langs:
            headers += [f"Text ({lang.upper()})", f"Status ({lang.upper()})",
                        f"File name ({lang.upper()})"]
        ws.append(headers)
        for cell in ws[1]:
            cell.font = bold
        for asset in category["assets"]:
            status = asset_status(catalog, sys_, category, asset)
            row = [asset["name"], asset["short_name"]]
            for lang in langs:
                # The filename is fixed by the naming scheme, so it is always
                # listed — the status column says whether it exists yet.
                row += [(asset.get("texts") or {}).get(lang, ""),
                        STATE_LABELS[status[lang]["state"]],
                        f"{sys_['short_name']}_{asset['short_name']}_{lang}.mp3"]
            ws.append(row)
            r = ws.max_row
            for i, lang in enumerate(langs):
                text_col = 3 + i * 3
                ws.cell(row=r, column=text_col).alignment = wrap
                status_cell = ws.cell(row=r, column=text_col + 1)
                state = status[lang]["state"]
                status_cell.fill = PatternFill("solid", fgColor=STATE_COLORS[state])
        widths = [24, 16] + [60, 14, 30] * len(langs)
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    filename = f"{sys_['short_name']}_voice_assets.xlsx"
    return Response(
        buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument"
                   ".spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/systems/{system}/download.zip")
def api_download_zip(system: str, layout: str = "flat"):
    """All generated MP3s of the system in one zip.

    layout="flat": one folder per language code holding every file (asset
    short names make the filenames unique; a category prefix is added on the
    rare collision). layout="deep": the full on-disk folder structure.
    """
    if layout not in ("flat", "deep"):
        raise HTTPException(422, "layout must be 'flat' or 'deep'")
    with _catalog_lock:
        catalog = load_catalog()
        sys_ = find_system(catalog, system)
    sys_dir = MP3_ROOT / sys_["name"]
    files = sorted(sys_dir.rglob("*.mp3")) if sys_dir.is_dir() else []
    if not files:
        raise HTTPException(404, f"No generated MP3s for {sys_['name']!r} yet")
    buf = io.BytesIO()
    taken = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            if layout == "deep":
                arcname = str(path.relative_to(MP3_ROOT))
            else:
                lang = path.parent.name
                arcname = f"{lang}/{path.name}"
                if arcname in taken:   # same short name in another category
                    category = path.relative_to(sys_dir).parts[0]
                    safe_cat = re.sub(r"\W+", "_", category).strip("_").lower()
                    arcname = f"{lang}/{safe_cat}_{path.name}"
                n = 2
                while arcname in taken:
                    arcname = f"{lang}/{n}_{path.name}"
                    n += 1
                taken.add(arcname)
            zf.write(path, arcname=arcname)
    filename = f"{sys_['short_name']}_assets_{layout}.zip"
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})


# ── static files ──────────────────────────────────────────────────────────────
MP3_ROOT.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(MP3_ROOT)), name="media")
VOICES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/voice-media", StaticFiles(directory=str(VOICES_DIR)), name="voice-media")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
