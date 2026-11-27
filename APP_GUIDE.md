# Library app: club-ready check, tempo drift, playlists

Everything runs locally on your Mac. Your music is only **read**: nothing in these
steps moves, renames, re-tags or re-encodes a file.

## Opening the app (no Terminal needed)

Double-click **Library App** in the project folder. Your browser opens on the app. To keep it handy, drag **Library App** into the Dock.
Stop it with **Quit app** at the top right of the page. Your library and playlists are saved.

- The first time, macOS may say it can't check the app. If so, right-click **Library App**, choose **Open**, then **Open** again. You only have to do this once.
- The first launch installs numpy in the venv, which takes about a minute. If it doesn't open, look in `reports/app.log`.
- **Library App.command** does the same thing in a Terminal window, so you can watch what it's doing.

## The workflow (all in the app)

1. **Scan tab, step 1:** choose a folder and press *Scan folder*. Every track gets a club-ready verdict and a tempo-drift score. A progress bar shows how far it's got. This only reads your files.
2. **Scan tab, step 2:** press *Run Discogs pass*. It searches Discogs for each release (and can import IDs you already reviewed in a dry-run CSV, which is only read). It saves the ID, styles, label and year, and renames nothing.
3. **Discogs review tab:** verify, pick between candidates, or type an ID.
4. **Rename** comes later, from verified IDs only. That's a separate step that hasn't been built yet.
5. **Tracks tab:** filter, tick tracks, and make a playlist. Export it to rekordbox XML from the **Playlists** tab, or use *Export shown by style*.

You can cancel a scan at any time. Running it again carries on where it stopped.

## Terminal commands (optional, these do the same as the buttons)

```bash
cd /path/to/this/folder
source venv/bin/activate
python scripts/scan.py "/Volumes/MyUSB"                     # add --no-drift for a quicker pass
python scripts/discogs_pass.py "/Volumes/MyUSB" --search
python scripts/app.py
python scripts/drift.py "path/to/track.flac"                # drift for one file
```

## What the verdicts mean

| Club | Meaning |
|---|---|
| Club-ready | Check PASS, and it plays on the target CDJ (pick your player in the app, or set `target_cdj` in config.json) |
| Ready, warnings | Plays, but has a warning: bitrate under 320, possible fake lossless, long silence, mono... |
| Convert first | The audio is fine but the CDJ can't play it (FLAC, ALAC, over 48 kHz). AIFF conversion is phase 3 |
| Not ready | Check FAIL: decode errors, cut short, or unreadable |

| Tempo | Meaning |
|---|---|
| Steady | The beat stays within 10 ms of one fixed grid the whole way (DAW-made) |
| Slight drift | Off a fixed grid by 10-25 ms somewhere |
| Drifting | Off by more than 25 ms (live drums, tape edits, wobbly rips). The app shows where. |
| No clear beat | Beatless or very broken, so there's nothing to measure |

These thresholds go in `config.json` under `"drift"`: `steady_ms`, `drifting_ms`, `loose_jitter_ms`.
"Beat jumps" means the beat suddenly shifts (a tape edit, or a skip in a rip), so check it by ear.
For drifting tracks, rekordbox's **dynamic** beatgrid usually copes without touching the audio.

## rekordbox import

Exports go to `reports/rekordbox/` and each one is logged in `reports/change_log.csv`.
In rekordbox: **Preferences > View > Layout**, tick *rekordbox xml*. Then go to
**Preferences > Advanced > Database > rekordbox xml** and choose the exported file. The playlists
appear under *rekordbox xml* in the sidebar. Right-click a playlist and choose *Import Playlist*.

## Files

- `Library App` / `Library App.command`: the launchers.
- `library.db`: the database (tracks, check results, drift, Discogs IDs, playlists). It's safe to delete, but your playlists and verify ticks would go with it.
- `scripts/scan.py`, `drift.py`, `discogs_pass.py`, `app.py`, `library_db.py`, `rekordbox_xml.py`, `web/index.html`
- `scripts/check.py` also stores a hash of the decoded audio, so a renamed or re-tagged file keeps its results and playlist places.
- `reports/`: logs, caches and exports. Created on first run.
