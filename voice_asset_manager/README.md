# Voice Asset Manager

A small web interface for maintaining TTS voice assets with KittenTTS 2.

- Assets are organized by **system → category → asset**, each in multiple
  languages (default: `nl`, `en`) edited side by side in auto-expanding text
  boxes.
- Each system configures **one voice per language**; every asset of that system
  is generated with those voices.
- MP3s are written to
  `data/MP3/<system name>/<category>/<asset>/<language code>/` and named
  `<short system name>_<short asset name>_<language>.mp3`.
- Generate assets one by one, or as a **batch** per system (optionally only the
  missing/outdated ones). Regenerating after a text change is flagged as
  "outdated" in the UI.
- **Export Excel**: per system, a workbook with a cover page (name, short
  name, export date, voices, languages) and one tab per category with the
  languages side by side.
- **Download ZIP**: all generated MP3s of a system in one zip — *flat*
  (just one folder per language code, easiest to work with) or *deep*
  (full `category/asset/language` folder structure).
- **Custom voices**: clone a voice from a reference recording (WAV, MP3, FLAC
  or OGG; 5–30 seconds of a single speaker; max 10 MB) plus its transcript,
  via the "★ Custom voices" page. A custom voice can then be selected as a
  system voice for its language.
- All texts and settings live in `data/catalog.json`, next to the MP3 folders.
- There is no login — don't expose this beyond your own machine/network as is.

## Run

```bash
# from the repository root, with the project venv installed
.venv/bin/pip install -r voice_asset_manager/requirements.txt
.venv/bin/python -m uvicorn app:app --app-dir voice_asset_manager --port 8300
```

Then open <http://localhost:8300>.

The first generation (and the voice dropdowns) load the KittenTTS 2 model,
which takes a little while; after that, generation is quick.

## Generation settings

For a built-in voice, open its language's **Generation settings** under the
system's voice selectors. Speed, preset, temperature, top-p, top-k, min-p and
seed are independent per system and language, and apply to whichever built-in
voice is selected there. Cloned voices continue to use their own settings on
the **Custom voices** page.

Settings affect newly generated audio. Regenerate existing assets to hear
changes; settings changes alone do not mark assets as outdated, so uncheck
**only missing / outdated** when regenerating a batch.

## GPU acceleration

At model load the app checks what is available, in order:

1. **MLX** — Apple-silicon Mac with the `mlx` package installed
   (`pip install -e ".[mlx]"` from the repo root): the language model runs on
   the Mac's GPU, audio decoding on MPS. Roughly 8× faster than CPU here.
2. **CUDA** — if PyTorch reports a CUDA GPU, the default torch backend uses it.
3. **CPU** — the PyTorch fallback.

The engine in use is shown next to the "Voices" heading and in the server log.

## Languages

The language list lives in `data/catalog.json` under `"languages"`. Add a code
there (e.g. `"de"`) and restart; a new column appears and each system gets a
voice selector for it. Non-English text is generated with the model's text
normalizer disabled, as the KittenTTS docs recommend.

## Mixed-language texts

The model has no native language markup — the voice carries the language. For
texts that switch language mid-way (e.g. a Dutch voicemail with an English
menu option), use an inline directive:

```
Welkom bij de praktijk. [[en]] For English, please press nine.
[[nl]] De praktijk is gesloten tot maandag.
```

Each `[[xx]]` switches the rest of the text to that language's configured
system voice; the segments are synthesized separately and joined (with a short
pause) into the one MP3. The code must be a language the system has a voice
for.

Tip: with normalization off, spell out numbers in the target language
(`nul één nul …` rather than `010…`) for reliable pronunciation.
