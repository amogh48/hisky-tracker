"""Keeps every test away from the real history folder."""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

from tracker import csv_history

csv_history.FOLDER = Path(tempfile.gettempdir()) / f"hisky-tests-{os.getpid()}"
atexit.register(shutil.rmtree, csv_history.FOLDER, ignore_errors=True)
