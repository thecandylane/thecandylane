"""Self-contained server counter, also sent to SERVER_SSH as `python3 -` over stdin."""
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path


def records(path):
    with path.open(errors='replace') as f:
        for line in f:
            try:
                row = json.loads(line)
                if isinstance(row, dict):
                    yield row
            except ValueError:  # a live log can end with an incomplete line
                continue


def day_of(timestamp):
    stamp = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).date().isoformat()


def claude_tokens(root):
    """Unique requests across Claude logs, using both IDs to join streaming and replayed copies."""
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError('Claude logs missing')
    aliases, totals = {}, {}
    for path in sorted(root.rglob('*.jsonl')):
        for row in records(path):
            msg = row.get('message')
            if not isinstance(msg, dict) or msg.get('model') == '<synthetic>' or not isinstance(msg.get('usage'), dict):
                continue
            ids = [(kind, value) for kind, value in (('request', row.get('requestId')), ('message', msg.get('id'))) if value]
            if not ids or not isinstance(row.get('timestamp'), str):
                continue
            day = day_of(row['timestamp'])
            u = msg['usage']
            tokens = sum(u.get(k) or 0 for k in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
            matches = {aliases[key] for key in ids if key in aliases}
            ident = min(matches) if matches else len(aliases) + 1
            prior = [totals[m] for m in matches]
            totals[ident] = (min([day, *(d for d, _ in prior)]), max([tokens, *(n for _, n in prior)]))
            for duplicate in matches - {ident}:
                del totals[duplicate]
                for key, value in aliases.items():
                    if value == duplicate:
                        aliases[key] = ident
            for key in ids:
                aliases[key] = ident
    days = defaultdict(int)
    for day, count in totals.values():
        days[day] += count
    return dict(days)


def codex_tokens(root):
    """Sum cumulative token-count deltas, skipping replayed fork history and counter resets."""
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError('Codex sessions missing')
    seen, days = set(), defaultdict(int)
    for path in sorted(root.rglob('rollout-*.jsonl')):
        previous = (0, 0)
        for row in records(path):
            event = row.get('payload')
            if row.get('type') != 'event_msg' or not isinstance(event, dict) or event.get('type') != 'token_count':
                continue
            usage = (event.get('info') or {}).get('total_token_usage')
            if not isinstance(usage, dict) or not row.get('timestamp'):
                continue
            current = (usage.get('input_tokens') or 0, usage.get('output_tokens') or 0)
            if not any(current) and usage.get('total_tokens'):
                current = (usage['total_tokens'], 0)
            delta = tuple(a - b for a, b in zip(current, previous))
            if any(n < 0 for n in delta):
                delta = current  # cumulative counter reset after compaction
            previous = current
            ident = (row['timestamp'], current)
            if ident not in seen:
                seen.add(ident)
                days[day_of(row['timestamp'])] += sum(delta)  # cached input and reasoning output are already included
    return dict(days)


def collect(home):
    home = Path(home)
    out = {}
    for name, counter, root in [('claude', claude_tokens, home / '.claude/projects'),
                                ('codex', codex_tokens, home / '.codex/sessions')]:
        try:
            out[name] = counter(root)
        except (OSError, ValueError, TypeError):
            out[name] = None
    return out


if __name__ == '__main__':
    print(json.dumps(collect(Path.home())))
