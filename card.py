#!/usr/bin/env python3
# Builds card.svg: stack, contributions, languages, merged pull requests and tokens, in schliewesystems.com's phosphor style.
# Data: GitHub's GraphQL API through the gh CLI, tokenhub on this Mac, the mini and server over ssh, and OpenRouter activity.
# Usage: python3 card.py   (update.sh loads local.env, runs it every 6 hours and pushes the result)
import base64, datetime as dt, fcntl, html, http.client, json, os, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
LOGIN = 'thecandylane'
FONT = os.environ.get('TEMPLE8', os.path.expanduser('~/Dev/code/jack-site/public/fonts/temple8.woff'))
TOKENHUB = os.environ.get('TOKENHUB_DIR', os.path.expanduser('~/Dev/tokenhub'))
MINI = os.environ.get('MINI_SSH')  # user@host for the Mac mini; set in local.env, which stays off GitHub
SERVER = os.environ.get('SERVER_SSH')
TOKEN_GOAL = 250e9
BG, FG, MUTED, ACCENT, FRAME = '#030d07', '#c8f5d3', '#5d8f6a', '#5dff8a', '#174224'


def gql(query, **v):
    args = ['gh', 'api', 'graphql', '-f', f'query={query}']
    for k, x in v.items():
        args += ['-F', f'{k}={x}']
    return json.loads(subprocess.run(args, check=True, capture_output=True, text=True).stdout)['data']


# --- data -------------------------------------------------------------------------------------------------------

def github():
    years = gql('query($l:String!){user(login:$l){contributionsCollection{contributionYears}}}', l=LOGIN)['user']['contributionsCollection']['contributionYears']
    days, langs = {}, {}
    for y in years:
        c = gql('''query($l:String!,$f:DateTime!,$t:DateTime!){user(login:$l){contributionsCollection(from:$f,to:$t){
              contributionCalendar{weeks{contributionDays{date contributionCount}}}
              commitContributionsByRepository(maxRepositories:100){contributions{totalCount}
                repository{languages(first:10,orderBy:{field:SIZE,direction:DESC}){totalSize edges{size node{name}}}}}}}}''',
                l=LOGIN, f=f'{y}-01-01T00:00:00Z', t=f'{y}-12-31T23:59:59Z')['user']['contributionsCollection']
        for w in c['contributionCalendar']['weeks']:
            for d in w['contributionDays']:
                days[dt.date.fromisoformat(d['date'])] = d['contributionCount']
        for r in c['commitContributionsByRepository']:  # a repo's commits split across its languages by bytes
            n, l = r['contributions']['totalCount'], r['repository']['languages']
            for e in l['edges'] if l['totalSize'] else []:
                langs[e['node']['name']] = langs.get(e['node']['name'], 0) + n * e['size'] / l['totalSize']
    count = lambda q: gql('query($q:String!){search(query:$q,type:ISSUE,first:0){issueCount}}', q=q)['search']['issueCount']
    merged, public = count(f'is:pr is:merged author:{LOGIN}'), count(f'is:pr is:merged author:{LOGIN} is:public')
    nodes = gql('query($q:String!){search(query:$q,type:ISSUE,first:100){nodes{...on PullRequest{repository{nameWithOwner stargazerCount}}}}}',
                q=f'is:pr is:merged author:{LOGIN} is:public')['search']['nodes']
    repos = {}
    for n in nodes:
        r = n['repository']; repos.setdefault(r['nameWithOwner'], [r['stargazerCount'], 0])[1] += 1
    return days, langs, merged, public, sorted(repos.items(), key=lambda kv: -kv[1][1])


def streaks(days, today):
    best = run = 0
    for d in sorted(days):
        run = run + 1 if days[d] else 0
        best = max(best, run)
    cur, d = 0, today if days.get(today) else today - dt.timedelta(days=1)  # today still counts until it ends
    while days.get(d):
        cur, d = cur + 1, d - dt.timedelta(days=1)
    return cur, best


def macbook_tokens():
    """Use tokenhub's latest daily observations and preserve its OpenRouter breakdown in UTC."""
    sys.path.insert(0, TOKENHUB)
    try:
        import daily
        rows = daily.refresh(machine='macbook')
    finally:
        sys.path.pop(0)
    by_day = {}
    for (day, source, model), count in rows.items():
        if source == 'openrouter':
            by_day[day] = by_day.get(day, 0) + count
    return sum(rows.values()), by_day


def mini_tokens():
    read = ('import json,os;d=json.load(open(os.path.expanduser("~/.claude/stats-cache.json")));'
            'print(sum(u.get(k,0) for u in d["modelUsage"].values() for k in ("inputTokens","outputTokens","cacheReadInputTokens","cacheCreationInputTokens")))')
    if not MINI:
        raise RuntimeError('MINI_SSH not set')
    p = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', MINI, f"python3 -c '{read}'"],
                       capture_output=True, text=True, timeout=30, check=True)
    return int(p.stdout.strip())


def server_tokens():
    if not SERVER:
        raise RuntimeError('SERVER_SSH not set')
    with open(os.path.join(HERE, 'server_tokens.py')) as f:
        script = f.read()
    p = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', SERVER, 'python3 -'],
                       input=script, capture_output=True, text=True, timeout=120, check=True)
    data = json.loads(p.stdout)
    if not isinstance(data, dict):
        raise ValueError('invalid server counts')
    return {name: data.get(name) for name in ('claude', 'codex')}


class BadReply(Exception):
    """OpenRouter answered, but a date or a count is not in a form we know. Its text comes from the reply only."""


def activity_days(data, today):
    """OpenRouter aggregates by endpoint. Sum prompt+completion once per completed UTC day."""
    rows = data['data']
    if not isinstance(rows, list):
        raise ValueError('invalid activity data')
    out = {}
    for row in rows:
        day = dt.date.fromisoformat(row['date'][:10])  # the docs show a plain date; a time may follow it
        if not today - dt.timedelta(days=30) <= day < today:
            continue
        prompt, completion = row['prompt_tokens'] or 0, row['completion_tokens'] or 0
        if not all(isinstance(n, (int, float)) and not isinstance(n, bool) and n >= 0 for n in (prompt, completion)):
            raise ValueError('invalid activity counts')
        # Cached tokens and reasoning tokens are already components of prompt/completion.
        out[day.isoformat()] = out.get(day.isoformat(), 0) + int(prompt + completion)
    return out


def openrouter_tokens():
    key = os.environ.get('OPENROUTER_MANAGEMENT_KEY')
    if not key:
        raise RuntimeError('OpenRouter management key unavailable')
    # HTTPS directly to the documented host. No redirect can forward the management key.
    connection = http.client.HTTPSConnection('openrouter.ai', timeout=30)
    try:
        connection.request('GET', '/api/v1/activity', headers={'Authorization': f'Bearer {key}', 'Accept': 'application/json'})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f'OpenRouter HTTP {response.status}')
        reply = json.load(response)
        try:
            return activity_days(reply, dt.datetime.now(dt.timezone.utc).date())
        except (ValueError, KeyError, TypeError) as e:
            raise BadReply(f'{type(e).__name__}: {e}') from None
    finally:
        connection.close()


def retry(read, tries=3, wait=2):
    """Run a read again when the connection drops."""
    for left in range(tries - 1, -1, -1):
        try:
            return read()
        except (OSError, http.client.HTTPException):
            if not left:
                raise
            time.sleep(wait)


def tokens(path=None):
    """Read the four sources, keeping detailed history in an ignored local file."""
    path = os.fspath(path or os.path.join(HERE, 'tokens.json'))
    private_path = os.path.join(os.path.dirname(os.path.abspath(path)), os.path.splitext(os.path.basename(path))[0] + '-private.json')
    with open(path + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = read_cache(path)
        state = read_cache(private_path)
        # Migrate the old public cache once. Prefer private observations if a previous write was interrupted.
        if not state:
            for key in ('openrouter_days', 'openrouter_hub_days', 'server_components'):
                if key in old:
                    state[key] = old[key]
            if 'server' in old and old['server'] > sum(state.get('server_components', {}).values()):
                state['server_legacy_total'] = old['server']
        known = state.get('totals', old)
        out = {key: known[key] for key in ('macbook', 'mini', 'server', 'openrouter')
               if isinstance(known.get(key), int) and not isinstance(known[key], bool) and known[key] >= 0}
        _update_tokens(out, state)
        # Save history first. If the process stops between the two writes, the next run can recover the totals.
        state['totals'] = dict(out)
        write_cache(private_path, state)
        write_cache(path, out)
        return out


def read_cache(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def write_cache(path, value):
    name = None
    try:
        with tempfile.NamedTemporaryFile('w', dir=os.path.dirname(os.path.abspath(path)), delete=False) as f:
            name = f.name
            json.dump(value, f, indent=1)
            f.write('\n')
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def update_server(out, state, observed):
    """Retain the highest observation of each server component/day, including expired logs."""
    kept = state.setdefault('server_days', {})
    legacy = state.setdefault('server_components', {})  # aggregate observations from the old format, awaiting migration
    remainder = state.setdefault('server_unallocated', {})
    for component in ('claude', 'codex'):
        dates = observed.get(component)
        if not isinstance(dates, dict):
            continue
        day_totals = kept.setdefault(component, {})
        for day, count in dates.items():
            try:
                date = dt.date.fromisoformat(day).isoformat()
            except (TypeError, ValueError):
                continue
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                day_totals[date] = max(count, day_totals.get(date, 0))
        if component in legacy:
            # The old aggregate has no dates. Retain only the part not accounted for by the first dated observation.
            remainder[component] = max(0, legacy.pop(component) - sum(day_totals.values()))
    total = sum(sum(days.values()) for days in kept.values()) + sum(legacy.values()) + sum(remainder.values())
    if 'server_legacy_total' in state and len(kept) == 2:
        remainder['unknown'] = max(0, state.pop('server_legacy_total') - total)
        total += remainder['unknown']
    if kept or legacy or remainder:
        out['server'] = max(total, state.get('server_legacy_total', 0))


def _update_tokens(out, state):
    hub_days = state.get('openrouter_hub_days')
    try:
        out['macbook'], hub_days = macbook_tokens()
        state['openrouter_hub_days'] = hub_days
    except Exception as e:
        print('tokenhub not read:', type(e).__name__, file=sys.stderr)
    try:
        count = mini_tokens()
        if count < 0:
            raise ValueError('negative mini count')
        out['mini'] = count
    except Exception as e:
        print('mini not read:', type(e).__name__, file=sys.stderr)
    try:
        observed = server_tokens()
    except Exception as e:
        print('server not read:', type(e).__name__, file=sys.stderr)
        observed = {}
    update_server(out, state, observed)
    gross = dict(state.get('openrouter_days', {}))
    try:
        gross.update(retry(openrouter_tokens))  # days outside the rolling 30-day window retain their saved observations
        state['openrouter_days'] = gross
    except Exception as e:
        # Only BadReply shows its text: http.client's ValueError for a bad header quotes the header, key included.
        print('OpenRouter not read:', e if isinstance(e, BadReply) else type(e).__name__, file=sys.stderr)
    if 'openrouter_days' in state and hub_days is not None:
        out['openrouter'] = sum(max(0, count - hub_days.get(day, 0)) for day, count in gross.items())


# --- drawing ----------------------------------------------------------------------------------------------------

W = 850
esc = html.escape


def text(x, y, s, size=12, fill=MUTED, anchor='start', t8=False, glow=False):
    cls = ' class="t8"' if t8 else ''
    f = ' filter="url(#glow)"' if glow else ''
    return f'<text x="{x}" y="{y}" font-size="{size}" fill="{fill}" text-anchor="{anchor}"{cls}{f}>{esc(str(s))}</text>'


def label(x, y, head, tail=''):
    return f'<text x="{x}" y="{y}" font-size="12" fill="{MUTED}"><tspan fill="{FG}">{esc(head)}</tspan>{" · " + esc(tail) if tail else ""}</text>'


def meter(x, y, w, frac, h=10):
    fill = max(0.0, min(1.0, frac)) * w
    return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="2" fill="{FRAME}"/>'
            f'<rect x="{x}" y="{y}" width="{fill:.1f}" height="{h}" rx="2" fill="{ACCENT}" filter="url(#glow)"/>')


def bar(x, base, w, h):
    """A bar anchored to the baseline with only its top corners rounded."""
    if h <= 0:
        return f'<rect x="{x:.1f}" y="{base - 1}" width="{w:.1f}" height="1" fill="{FRAME}"/>'
    r = min(2, h, w / 2)
    return (f'<path d="M{x:.1f},{base} V{base - h + r:.1f} Q{x:.1f},{base - h:.1f} {x + r:.1f},{base - h:.1f} '
            f'H{x + w - r:.1f} Q{x + w:.1f},{base - h:.1f} {x + w:.1f},{base - h + r:.1f} V{base} Z" fill="{ACCENT}"/>')


def icons(y, size=26, gap=12):
    with open(os.path.join(HERE, 'icons.json')) as f:
        data = json.load(f)
    out, n = [], 0
    for i, row in enumerate(data['rows']):
        widths = [len(g) * (size + gap) - gap for g in row]
        total = sum(widths) + (len(row) - 1) * 28
        x, yy = (W - total) / 2, y + i * (size + 16)
        for gi, g in enumerate(row):
            for s in g:
                ic = data['icons'][s]
                out.append(f'<g transform="translate({x:.1f},{yy}) scale({size / 24})" fill="{ACCENT}" filter="url(#glow)">'
                           f'<title>{esc(ic["title"])}</title><path d="{ic["d"]}"/></g>')
                x += size + gap; n += 1
            if gi < len(row) - 1:
                out.append(f'<circle cx="{x - gap + 14:.1f}" cy="{yy + size / 2}" r="2" fill="{MUTED}"/>')
                x += 28 - gap
    return ''.join(out), n


def render(days, langs, merged, public, repos, tok, now):
    today = now.date()
    with open(FONT, 'rb') as f:
        font = base64.b64encode(f.read()).decode()
    last31 = [today - dt.timedelta(days=30 - i) for i in range(31)]
    counts = [days.get(d, 0) for d in last31]
    cur, best = streaks(days, today)
    total = sum(days.values())
    icon_svg, n_icons = icons(196)
    p = []
    hr = lambda y: p.append(f'<line x1="0" y1="{y}" x2="{W}" y2="{y}" stroke="{FRAME}" stroke-dasharray="3 3"/>')

    # title bar and name
    p.append(text(24, 26, LOGIN, 13, FG, t8=True))
    p.append(text(W - 24, 26, '~/readme', 13, MUTED, 'end', t8=True))
    hr(42)
    p.append(text(24, 104, 'JACK SCHLIEWE', 52, FG, t8=True, glow=True))
    p.append(f'<rect x="{24 + 13 * 52 + 6}" y="62" width="30" height="46" fill="{ACCENT}" filter="url(#glow)">'
             '<animate attributeName="opacity" values="1;0" calcMode="discrete" dur="1.06s" repeatCount="indefinite"/></rect>')
    p.append(text(24, 134, 'I build custom, secure hardware and software.', 13, MUTED))
    hr(152)

    # stack
    p.append(label(24, 178, 'STACK', f'{n_icons} tools'))
    p.append(icon_svg)
    hr(282)

    # contributions, last 31 days
    p.append(label(24, 308, 'CONTRIBUTIONS', f'{sum(counts):,} in the last 31 days'))
    cx, cw, base, ch = 24, 470, 440, 100
    bw = (cw - 30 * 3) / 31
    peak = max(counts) or 1
    for i, c in enumerate(counts):
        p.append(bar(cx + i * (bw + 3), base, bw, c / peak * ch))
    pi = counts.index(peak)
    p.append(text(cx + pi * (bw + 3) + bw / 2, base - ch - 8, f'{peak:,}', 11, FG, 'middle'))
    p.append(text(cx, base + 20, last31[0].strftime('%b %-d').lower(), 11))
    p.append(text(cx + cw, base + 20, 'today', 11, MUTED, 'end'))

    # totals
    tx = 540
    p.append(label(tx, 308, 'TOTALS', f'since {min(days):%Y}'))
    for i, (num, what) in enumerate([(f'{total:,}', 'contributions'), (str(cur), 'day streak, current'), (str(best), 'day streak, best')]):
        y = 350 + i * 36
        p.append(text(tx, y, num, 26, FG, t8=True, glow=True))
        p.append(text(tx + 150, y - 4, what, 12))
    p.append(meter(tx, 448, 220, cur / best if best else 0))
    p.append(text(W - 24, 457, f'{cur}/{best}', 13, FG, 'end', t8=True))
    hr(478)

    # languages, weighted by commits
    p.append(label(24, 504, 'LANGUAGES', 'by commits'))
    tot = sum(langs.values()) or 1
    for i, (name, v) in enumerate(sorted(langs.items(), key=lambda kv: -kv[1])[:6]):
        y = 532 + i * 24
        p.append(text(24, y, name.lower(), 12, FG))
        p.append(meter(130, y - 9, 200, v / tot))
        p.append(text(400, y, f'{v / tot:.1%}', 12, FG, 'end'))
    p.append(f'<line x1="425" y1="478" x2="425" y2="680" stroke="{FRAME}" stroke-dasharray="3 3"/>')

    # merged pull requests
    px = 448
    p.append(label(px, 504, 'PULL REQUESTS', 'merged'))
    p.append(text(px, 548, f'{merged:,}', 36, FG, t8=True, glow=True))
    p.append(text(px + 130, 530, 'merged pull requests', 12, FG))
    p.append(text(px + 130, 546, f'{merged - public:,} in private work repos, {public} public', 11))
    for i, (name, (stars, n)) in enumerate(repos[:5]):
        y = 578 + i * 19
        owner, _, rn = name.partition('/')
        p.append(f'<text x="{px}" y="{y}" font-size="11" fill="{MUTED}">{esc(owner)}/<tspan fill="{FG}">{esc(rn)}</tspan></text>')
        p.append(text(W - 64, y, f'{stars:,}★' if stars < 1000 else f'{stars / 1000:.1f}k★', 11, MUTED, 'end'))
        p.append(text(W - 24, y, n, 11, FG, 'end'))
    hr(680)

    # tokens
    mb, mini = tok.get('macbook', 0), tok.get('mini', 0)
    server, openrouter = tok.get('server', 0), tok.get('openrouter', 0)
    allt = mb + mini + server + openrouter
    p.append(label(24, 706, 'TOKENS', f'measured by tokenhub · synced {now:%b %-d}'.lower()))
    number, approx = f'{allt:,}', f'≈ {allt / 1e9:.1f} billion tokens'
    # Temple8 can use a full em per glyph; reserve the complete approximate label plus a gutter.
    size = min(44, int((W - 48 - 16 - len(approx) * 13 * .65) / len(number)))
    p.append(text(24, 760, number, size, FG, t8=True, glow=True))
    p.append(text(W - 24, 752, approx, 13, FG, 'end'))
    p.append(meter(24, 778, 640, allt / TOKEN_GOAL, 12))
    p.append(text(W - 24, 789, f'{allt / 1e9:.1f}B/{TOKEN_GOAL / 1e9:.0f}B', 13, FG, 'end', t8=True))
    p.append(text(24, 812, f'macbook since aug 2026 {mb / 1e9:.1f}B · mac mini since may 2026 {mini / 1e9:.1f}B · '
                           f'server {server / 1e9:.1f}B · openrouter {openrouter / 1e9:.1f}B', 11))
    p.append(text(24, 830, 'an older laptop, used since oct 2025, isn\'t metered', 11))
    hr(850)

    # footer
    p.append(f'<rect x="24" y="869" width="6" height="6" fill="{ACCENT}"/>')
    p.append(text(38, 876, 'regenerated every 6h on my mac', 11))
    p.append(text(W - 24, 876, f'last sync {now:%Y-%m-%d %H:%M} utc', 11, MUTED, 'end'))

    H = 896
    summary = (f'Jack Schliewe (thecandylane). {n_icons} tools. {sum(counts):,} contributions in the last 31 days, {total:,} in all; '
               f'streak {cur} days, best {best}. {merged:,} merged pull requests. {allt / 1e9:.1f} billion tokens measured by tokenhub.')
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="{esc(summary)}">
<title>{esc(summary)}</title>
<style>
@font-face {{ font-family: T8; src: url(data:font/woff;base64,{font}) format('woff'); }}
text {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
.t8 {{ font-family: T8, ui-monospace, monospace; }}
</style>
<defs>
<filter id="glow" x="-20%" y="-50%" width="140%" height="200%"><feGaussianBlur stdDeviation="1.4" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
<pattern id="scan" width="4" height="4" patternUnits="userSpaceOnUse"><rect width="4" height="2" fill="#000" opacity=".2"/></pattern>
</defs>
<rect width="{W}" height="{H}" rx="10" fill="{BG}"/>
<rect x=".5" y=".5" width="{W - 1}" height="{H - 1}" rx="10" fill="none" stroke="{FRAME}"/>
{"".join(p)}
<rect width="{W}" height="{H}" rx="10" fill="url(#scan)" pointer-events="none"/>
</svg>'''


if __name__ == '__main__':
    now = dt.datetime.now(dt.timezone.utc)
    svg = render(*github(), tokens(), now)
    open(os.path.join(HERE, 'card.svg'), 'w').write(svg)
    print(f'card.svg written, {len(svg):,} bytes')
