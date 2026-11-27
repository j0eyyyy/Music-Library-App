#!/bin/bash
# Same as "Library App", but runs in a Terminal window so you can see what it's doing.
# Closing the window (or Ctrl+C) stops the app.
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
source venv/bin/activate
python -c "import numpy" 2>/dev/null || pip install numpy
python scripts/app.py
