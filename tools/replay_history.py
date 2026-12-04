"""V27: compact slot/horse history, not a public replay or Firebase scan."""
import json

HISTORY_FILE = 'race_playlist.json'
HISTORY_MS = 86_400_000
REPLAY_MS = 7_200_000

def load_history(root, now_ms):
    path = root / HISTORY_FILE
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding='utf-8'))
    if raw.get('version') != 2 or not isinstance(raw.get('selectionHistory', []), list):
        raise ValueError('Invalid selection history')
    return [r for r in raw.get('selectionHistory', []) if r['slot'] * r['intervalMinutes'] * 60000 + HISTORY_MS > now_ms]

def merge_history(root, rows, now_ms):
    history = {(r['intervalMinutes'], r['slot']): r for r in load_history(root, now_ms)}
    for row in rows:
        interval = int(row.get('intervalMinutes', 10))
        if row['slot'] * interval * 60000 + HISTORY_MS <= now_ms:
            continue
        history[(interval, row['slot'])] = {'slot': row['slot'], 'intervalMinutes': interval,
            'name': row['name'], 'horseKeys': row.get('horseKeys', [])}
    return sorted(history.values(), key=lambda r: (r['slot'],r['intervalMinutes']))
