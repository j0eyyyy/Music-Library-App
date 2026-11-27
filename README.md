# Library App: a DJ library prep tool

A local browser app for Mac that scans your music folders and tells you what's ready to play out.

- **Club-ready check:** format, sample rate and bit depth, decode errors, fake-lossless detection, and whether each track plays on your CDJ (pick your player model in the app)
- **Tempo drift:** spots tracks that wander off a fixed grid, such as old rips and live drums, with a graph showing where
- **Key (Camelot), BPM, energy, vocals, intro/outro length**, plus a waveform and player
- **Discogs:** matches releases, pulls styles, label, catalog number and year, and lets you verify matches before any renaming
- **Playlists:** filter by style, key, BPM or energy, then export to rekordbox XML
- **Read-only:** it never changes your music. Everything runs on your own computer; only Discogs lookups go online.

Any genre and any common audio format (MP3, AAC, WAV, AIFF, FLAC, ALAC).

## Requirements

- macOS (the launcher and folder picker are Mac-only; the scripts themselves are plain Python)
- Python 3.10 or newer
- [ffmpeg](https://ffmpeg.org/) (includes ffprobe)
- Optional: [Chromaprint](https://acoustid.org/chromaprint) (`fpcalc`) for audio fingerprints, used for duplicate detection
- A free Discogs API key and secret, from [discogs.com/settings/developers](https://www.discogs.com/settings/developers) (create an app to get a consumer key and secret)

With [Homebrew](https://brew.sh):

```bash
brew install python ffmpeg chromaprint
```

## Install

```bash
git clone https://github.com/j0eyyyy/Music-Library-App.git
cd Music-Library-App
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp config.example.json config.json
```

Then open `config.json` and paste in your Discogs `consumer_key` and `consumer_secret`. `config.json` is in `.gitignore`, so your keys never get committed.

## Run

Double-click **Library App** in the project folder. Your browser opens on the app at `http://127.0.0.1:8765`. Stop it with **Quit app** at the top right.

- The first time, macOS may say it can't check the app. Right-click **Library App**, choose **Open**, then **Open** again. You only have to do this once.
- **Library App.command** does the same in a Terminal window, so you can see what it's doing.
- Or from Terminal:

```bash
source venv/bin/activate
python scripts/app.py
```

## Workflow

1. **Scan tab:** choose a folder of release folders (a USB stick, your downloads folder) and press *Scan folder*. Every track gets a club-ready verdict and a tempo-drift score.
2. **Run Discogs pass:** searches Discogs for each release and stores the ID, styles, label and year. Nothing is renamed.
3. **Discogs review tab:** verify, pick between candidates, or type a release ID.
4. **Tracks tab:** filter, tick tracks and make a playlist. Export it to rekordbox XML from the **Playlists** tab.

See [APP_GUIDE.md](APP_GUIDE.md) for what each verdict means, the command-line scripts, and how to import the XML into rekordbox.

## Settings

Everything lives in `config.json` (start from `config.example.json`):

| Section | What it sets |
|---|---|
| `discogs` | API key and secret, user agent, how long lookups are cached |
| `target_cdj` | Default player (the app's player picker overrides it). `cdj_profiles` can add your own |
| `check` | Lossy bitrate warning, silence, DC offset and phase thresholds, number of workers |
| `drift` | What counts as steady, slight drift and drifting, in milliseconds |
| `naming` | Folder and track name templates for the rename step |
| `matching` | Discogs match confidence thresholds |

Your data (`library.db`, `reports/`, `player.json`) stays in the project folder and is ignored by git.

## Status

Working: scan, club-ready check, drift, key/BPM/energy, Discogs ID and review, playlists, rekordbox XML export.

Not built yet: renaming from verified Discogs IDs, AIFF conversion for files your player can't read, and dynamic beatgrids in the XML.

## Licence

MIT, see [LICENSE](LICENSE).
