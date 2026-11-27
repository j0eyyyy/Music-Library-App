"""
tools.py -- is ffmpeg actually working on this Mac?

Homebrew sometimes updates a library ffmpeg depends on (x265, libvpx...) without
rebuilding ffmpeg. ffmpeg then can't start at all ("dyld: Library not loaded"), and every
track would look unreadable. This checks for that up front, so we can say how to fix it
instead of filling the library with wrong results.
"""
import shutil
import subprocess

FIX = "brew update && brew upgrade ffmpeg   (or: brew reinstall ffmpeg)"


def ffmpeg_problem():
    """None if ffmpeg + ffprobe work, otherwise a plain-English explanation."""
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            return f"{tool} isn't installed. Install it with:  brew install ffmpeg"
    try:
        r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-f", "lavfi",
                            "-i", "sine=frequency=440:duration=1", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=30)
        p = subprocess.run(["ffprobe", "-version"], capture_output=True, text=True, timeout=30)
    except Exception as e:  # noqa: BLE001
        return f"ffmpeg wouldn't run ({e}). Fix it with:  {FIX}"
    for res in (r, p):
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip().splitlines()
            first = next((l for l in err if "Library not loaded" in l), err[0] if err else "unknown error")
            return (f"ffmpeg is installed but broken on this Mac: {first.strip()}. "
                    f"This usually happens after a Homebrew update. Fix it with:  {FIX}")
    return None
