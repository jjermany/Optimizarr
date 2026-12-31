"""Read the application log file so the UI can show what the console shows."""
from __future__ import annotations

import os
import re
from pathlib import Path

from app.core.logging_config import DEFAULT_LOG_DIR

LOG_FILE_NAME = 'optimizarr.log'
MAX_LINES = 5000
# Never read more than this from the end of a file, whatever its size.
_MAX_TAIL_BYTES = 4 * 1024 * 1024
_LINE_RE = re.compile(
    r'^(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (?P<level>[A-Z]+) \[(?P<logger>[^\]]*)\] (?P<message>.*)$'
)
_LEVEL_RANK = {'DEBUG': 10, 'INFO': 20, 'WARNING': 30, 'ERROR': 40, 'CRITICAL': 50}


def log_file_path() -> Path:
    return Path(os.getenv('OPTIMIZARR_LOG_DIR', DEFAULT_LOG_DIR)) / LOG_FILE_NAME


def _tail_text(path: Path, max_bytes: int) -> str:
    try:
        with path.open('rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            handle.seek(start)
            data = handle.read()
    except OSError:
        return ''
    text = data.decode('utf-8', errors='replace')
    if start > 0:
        # The first line is probably cut in half.
        text = text.split('\n', 1)[1] if '\n' in text else ''
    return text


def _parse(text: str) -> list[dict]:
    entries: list[dict] = []
    for raw in text.splitlines():
        line = raw.rstrip('\r')
        match = _LINE_RE.match(line)
        if match:
            entries.append({
                'time': match.group('time'),
                'level': match.group('level'),
                'logger': match.group('logger'),
                'message': match.group('message'),
            })
        elif entries and line:
            # A traceback or another continuation of the entry before it.
            entries[-1]['message'] += '\n' + line
    return entries


def read_entries(limit: int = 1000, min_level: str = '') -> list[dict]:
    """Return the newest log entries, oldest first.

    Reads the current file and, when that holds too few entries, the most
    recent rotated file before it.
    """
    limit = max(1, min(int(limit), MAX_LINES))
    threshold = _LEVEL_RANK.get(str(min_level or '').upper(), 0)
    current = log_file_path()
    entries = _parse(_tail_text(current, _MAX_TAIL_BYTES))
    if len(entries) < limit:
        rotated = current.with_name(current.name + '.1')
        if rotated.is_file():
            entries = _parse(_tail_text(rotated, _MAX_TAIL_BYTES)) + entries
    if threshold:
        entries = [entry for entry in entries if _LEVEL_RANK.get(entry['level'], 0) >= threshold]
    entries = entries[-limit:]
    for index, entry in enumerate(entries):
        entry['id'] = index
    return entries
