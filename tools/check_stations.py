#!/usr/bin/env python3
"""Daily health check for stations.json. Standard library only.

    python3 tools/check_stations.py --dry-run                 # report only
    python3 tools/check_stations.py --dry-run --file copy.json
    python3 tools/check_stations.py                           # in GitHub Actions

Probes every stream. For a broken main stream it looks for a working
replacement and opens a pull request for the owner to listen to and merge.
What it can't fix goes into one "Broken stations" issue. It never merges.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = 'Mozilla/5.0 (compatible; StreamCheck/1.0)'
RADIO_BROWSER = ('https://de1.api.radio-browser.info',
                 'https://all.api.radio-browser.info')
BRANCH = 'auto/station-fixes'
TEST_BRANCH = 'auto/station-fixes-test'
ISSUE_TITLE = 'Broken stations'
REQUIRED = ('id', 'nameEn', 'nameHe', 'genreEn', 'genreHe', 'streamUrl')
MIN_STATIONS = 10


# --- The list ---------------------------------------------------------------

def is_http(url):
    try:
        parts = urllib.parse.urlsplit(url)
        return parts.scheme in ('http', 'https') and bool(parts.hostname)
    except ValueError:
        return False


def is_safe_url(url):
    """http(s), and safe to put in Markdown and in a Dart string."""
    return (isinstance(url, str) and is_http(url)
            and re.fullmatch(r"[A-Za-z0-9\-._~:/?#\[\]@!&*+,;=%]+", url)
            is not None)


def validate(data):
    """The app's own rules (StationList.parse). Returns a list of problems."""
    if not isinstance(data, dict):
        return ['not a JSON object']
    problems = []
    if type(data.get('format')) is not int or data['format'] != 1:
        problems.append('format must be 1')
    if type(data.get('version')) is not int:
        problems.append('version must be a whole number')
    stations = data.get('stations')
    if (not isinstance(stations, list)
            or not all(isinstance(s, dict) for s in stations)):
        return problems + ['stations must be a list of objects']
    if len(stations) < MIN_STATIONS:
        problems.append(f'fewer than {MIN_STATIONS} stations')
    seen = set()
    for s in stations:
        for key in REQUIRED:
            if not isinstance(s.get(key), str) or not s[key].strip():
                problems.append(f'{s.get("id")}: "{key}" is missing')
        if s.get('id') in seen:
            problems.append(f'{s["id"]}: duplicate id')
        if isinstance(s.get('id'), str):
            seen.add(s['id'])
        freq = s.get('frequency')
        if freq is not None and type(freq) not in (int, float):
            problems.append(f'{s.get("id")}: frequency is not a number')
        for key in ('streamUrl', 'fallbackStreamUrl'):
            url = s.get(key)
            if isinstance(url, str) and url.strip() and not is_http(url.strip()):
                problems.append(f'{s.get("id")}: bad {key}')
    return problems


def encode(data):
    """Same formatting as the app repo's export tool."""
    return json.dumps(data, ensure_ascii=False, indent=2) + '\n'


def next_version(current, today):
    return max(int(today.strftime('%Y%m%d')) * 100 + 1, current + 1)


def apply_fixes(data, fixes, today):
    """A copy of [data] with {station id: new main URL} applied."""
    out = json.loads(json.dumps(data))
    for s in out['stations']:
        new = fixes.get(s['id'])
        if new is None:
            continue
        if new == s.get('fallbackStreamUrl'):
            s['fallbackStreamUrl'] = s['streamUrl']
        s['streamUrl'] = new
    out['version'] = next_version(data['version'], today)
    return out


# --- Probing ----------------------------------------------------------------

def probe(url, depth=0):
    """(works, short description)."""
    try:
        request = urllib.request.Request(url, headers={'User-Agent': UA})
        with urllib.request.urlopen(request, timeout=15) as r:
            kind = r.headers.get_content_type().lower()
            if r.status not in (200, 206):
                return False, f'HTTP {r.status}'
            if 'mpegurl' in kind:
                text = r.read(65536).decode('utf-8', 'replace')
                if '#EXT-X-' not in text or depth > 2:
                    return False, 'not a live playlist'
                parts = [x.strip() for x in text.splitlines()
                         if x.strip() and not x.startswith('#')]
                if not parts:
                    return False, 'empty playlist'
                # The newest entry: the oldest may expire while we ask.
                part = urllib.parse.urljoin(r.geturl(), parts[-1])
                if not is_http(part):
                    return False, 'bad playlist entry'
                return probe(part, depth + 1)
            media = (kind.startswith('audio/') and 'scpls' not in kind
                     or kind in ('application/ogg', 'application/octet-stream')
                     or depth > 0 and kind.startswith('video/'))
            if not media:
                return False, f'{kind}, not audio'
            return (True, kind) if r.read(1024) else (False, 'no data')
    except Exception as e:  # any network or protocol error means "not working"
        code = getattr(e, 'code', None)
        return False, f'HTTP {code}' if code else type(e).__name__


def probe_all(urls, attempts, wait):
    """{url: description} of the URLs that fail every attempt."""
    failed = {url: '' for url in urls}
    for attempt in range(attempts):
        if attempt:
            print(f'{len(failed)} failed, trying again in {wait} s')
            time.sleep(wait)
        with ThreadPoolExecutor(8) as pool:
            results = dict(zip(failed, pool.map(probe, failed)))
        failed = {u: why for u, (ok, why) in results.items() if not ok}
        if not failed:
            break
    return failed


# --- Radio Browser ----------------------------------------------------------

def radio_browser(path, form=None):
    """Raises when no server answers: without it we can't tell a dead stream
    from one that only blocks GitHub."""
    error = None
    for base in RADIO_BROWSER:
        try:
            request = urllib.request.Request(
                base + path, headers={'User-Agent': UA},
                data=urllib.parse.urlencode(form).encode() if form else None)
            with urllib.request.urlopen(request, timeout=30) as r:
                return json.load(r)
        except Exception as e:
            error = e
    raise RuntimeError(f'Radio Browser is not answering: {error}')


def works_elsewhere(url, entries, now):
    """Whether Radio Browser reached this same URL in the last two days."""
    for e in entries:
        if (e.get('lastcheckok') != 1
                or url not in (e.get('url'), e.get('url_resolved'))):
            continue
        try:
            checked = datetime.datetime.fromisoformat(
                e['lastcheckoktime_iso8601'].replace('Z', '+00:00'))
        except (KeyError, ValueError, AttributeError):
            continue
        if now - checked < datetime.timedelta(days=2):
            return True
    return False


NOISE = {'radio', 'fm', 'live', 'israel', 'רדיו', 'ישראל', 'שידור', 'חי'}


def name_tokens(name):
    text = unicodedata.normalize('NFKC', name).lower()
    return set(re.findall(r'\d+(?:\.\d+)?|[^\W\d_]+', text)) - NOISE


def name_matches(station, name):
    """Same words, at least one of them not a number: stations share
    frequencies, so a number alone proves nothing."""
    other = name_tokens(name)
    if all(t[0].isdigit() for t in other):
        return False
    return other in (name_tokens(station['nameEn']),
                     name_tokens(station['nameHe']))


def frequency_matches(station, name):
    freq = station.get('frequency')
    return freq is not None and any(
        t[0].isdigit() and float(t) == freq for t in name_tokens(name))


def entry_urls(entry):
    """The listed address first: the resolved one can be a temporary server."""
    return [entry.get('url'), entry.get('url_resolved')]


def candidates(station, entries):
    """Replacement URLs for the main stream, most trustworthy first."""
    urls = [station.get('fallbackStreamUrl')]
    uuid = station['id'].removeprefix('rb_')
    for e in entries:
        if e.get('stationuuid') == uuid:
            urls += entry_urls(e)
    for e in entries:
        if name_matches(station, e.get('name') or ''):
            urls += entry_urls(e)
    return urls


def usable(urls, station, data, rejected):
    """Drops unsafe, repeated, already used and rejected URLs."""
    used = {s[k] for s in data['stations'] if s['id'] != station['id']
            for k in ('streamUrl', 'fallbackStreamUrl') if k in s}
    return [u for u in dict.fromkeys(urls)
            if is_safe_url(u) and u != station['streamUrl'] and u not in used
            and (station['id'], u) not in rejected]


# --- The check --------------------------------------------------------------

def check(data, args, preferred, rejected):
    """Returns (fixes, broken, unreachable).

    fixes: {id: new url}; broken: [(station, field, why, suggestions)];
    unreachable: [(station, field, why)] - only blocked from here.
    """
    if args.simulate:
        station = next((s for s in data['stations']
                        if s['id'] == args.simulate), None)
        if station is None:
            sys.exit(f'No station has the id {args.simulate!r}')
        failed = {station['streamUrl']: 'simulated failure'}
    else:
        failed = probe_all(
            list(dict.fromkeys(s[k] for s in data['stations']
                               for k in ('streamUrl', 'fallbackStreamUrl')
                               if k in s)),
            args.attempts, args.wait)
    fixes, broken, unreachable = {}, [], []
    if not failed:
        return fixes, broken, unreachable

    entries = radio_browser('/json/stations/bycountrycodeexact/IL')
    now = datetime.datetime.now(datetime.timezone.utc)
    for s in data['stations']:
        for field in ('streamUrl', 'fallbackStreamUrl'):
            url = s.get(field)
            if url not in failed:
                continue
            why = failed[url]
            known = entries + radio_browser('/json/stations/byurl',
                                            {'url': url})
            if s['id'].startswith('rb_'):
                known += radio_browser('/json/stations/byuuid',
                                       {'uuids': s['id'][3:]})
            if not args.simulate and works_elsewhere(url, known, now):
                unreachable.append((s, field, why))
                continue
            if field == 'fallbackStreamUrl':
                broken.append((s, field, why, []))
                continue
            options = usable([preferred.get(s['id'])] + candidates(s, known),
                             s, data, rejected)
            fix = next((u for u in options if u not in failed and probe(u)[0]),
                       None)
            if fix:
                fixes[s['id']] = fix
                continue
            near = usable([u for e in entries
                           if frequency_matches(s, e.get('name') or '')
                           for u in entry_urls(e)], s, data, set())
            broken.append((s, field, why, [u for u in near[:6] if probe(u)[0]]))
    # Two stations must not end up on the same stream.
    taken = set()
    for sid, url in list(fixes.items()):
        if url in taken:
            del fixes[sid]
            s = next(s for s in data['stations'] if s['id'] == sid)
            broken.append((s, 'streamUrl', failed[s['streamUrl']], [url]))
        taken.add(url)
    return fixes, broken, unreachable


# --- Reports ----------------------------------------------------------------

def label(station):
    freq = station.get('frequency')
    return (f"{station['nameEn']} / {station['nameHe']}"
            + (f' ({freq} FM)' if freq else ''))


def link(text, url):
    return f'[{text}](<{url}>)'


def marker(value):
    return f'<!-- station-check {json.dumps(value, sort_keys=True)} -->'


def read_marker(body):
    m = re.search(r'<!-- station-check (.*?) -->', body or '')
    try:
        return json.loads(m.group(1)) if m else {}
    except ValueError:
        return {}


def pr_body(data, fixes, test):
    lines = []
    if test:
        lines += ['**This is a test with a simulated failure. '
                  'Close it, do not merge.**', '']
    lines += ['These stations stopped working and a working replacement was '
              'found. Listen to each **new** link: is it the right station?', '',
              '- **Merge** to publish. Apps get it the next time they start.',
              '- **Close** to reject. The same link is not proposed again.', '',
              "If a link doesn't play in the browser, open it in VLC.", '']
    for s in data['stations']:
        if s['id'] in fixes:
            new = fixes[s['id']]
            source = ("the station's own backup stream"
                      if new == s.get('fallbackStreamUrl')
                      else 'Radio Browser, a directory anyone can edit')
            lines += [f'### {label(s)}', '',
                      f"- {link('New stream', new)}: `{new}`",
                      f"- {link('Old stream', s['streamUrl'])}: "
                      f"`{s['streamUrl']}`",
                      f'- Source: {source}', '']
    return '\n'.join(lines)


def report(fixes, broken, unreachable, data):
    lines = []
    if fixes:
        lines += ['### Fix proposed', '']
        lines += [f"- {label(s)}: `{fixes[s['id']]}`"
                  for s in data['stations'] if s['id'] in fixes]
        lines.append('')
    if broken:
        lines += ['### Broken, no safe replacement found', '']
        for s, field, why, near in broken:
            what = ('main stream' if field == 'streamUrl' else
                    'backup stream')
            lines.append(f'- **{label(s)}**, {what}: {why}. '
                         + link('Try it', s[field]))
            lines += [f"  - Same frequency, may be another station: "
                      f"{link(u, u)}" for u in near]
        lines.append('')
    if unreachable:
        lines += ['### Unreachable from GitHub, but Radio Browser can play it',
                  '']
        lines += [f"- {label(s)}: {why} (`{s[field]}`)"
                  for s, field, why in unreachable]
        lines.append('')
    return '\n'.join(lines) or 'All streams are working.\n'


# --- GitHub -----------------------------------------------------------------

def run(*cmd, stdin=None):
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"{' '.join(cmd[:4])} failed: {r.stderr.strip()}")
    return r.stdout


class GitHub:
    def __init__(self):
        self.repo = os.environ['GITHUB_REPOSITORY']
        self.owner = os.environ['GITHUB_REPOSITORY_OWNER']

    def api(self, method, path, **fields):
        out = run('gh', 'api', '-X', method, f'repos/{self.repo}/{path}',
                  '--input', '-', stdin=json.dumps(fields))
        return json.loads(out) if out.strip() else None

    def get(self, path):
        return json.loads(run('gh', 'api', f'repos/{self.repo}/{path}'))

    def pulls(self, branch, state):
        # "owner:branch" leaves out forks.
        return self.get(f'pulls?state={state}&per_page=100'
                        f'&head={self.owner}:{branch}')

    def comment(self, number, text):
        self.api('POST', f'issues/{number}/comments', body=text)

    def rejected(self):
        """(id, url) of every fix the owner closed without merging."""
        return {(sid, url) for p in self.pulls(BRANCH, 'closed')
                if not p['merged_at']
                for sid, url in read_marker(p['body']).get('fixes', {}).items()}

    def publish_fixes(self, args, data, raw, fixes, test):
        branch = TEST_BRANCH if test else BRANCH
        pulls = self.pulls(branch, 'open')
        pull = pulls[0] if pulls else None
        if not fixes:
            if pull:
                # No marker any more: closing it here is not a rejection.
                self.api('PATCH', f"pulls/{pull['number']}", state='closed',
                         body=re.sub(r'<!-- station-check .*? -->', '',
                                     pull['body'] or ''))
                self.comment(pull['number'],
                             'Closed: these fixes are no longer needed.')
            return
        state = {'fixes': fixes,
                 'base': hashlib.sha256(raw.encode()).hexdigest()[:16]}
        if pull and read_marker(pull['body']) == state:
            print(f"Pull request {pull['html_url']} is up to date.")
            return

        fixed = apply_fixes(data, fixes, datetime.date.today())
        problems = validate(fixed)
        if problems:
            sys.exit(f'The fixed list is not valid: {problems}')
        with open(args.file, 'w', encoding='utf-8') as f:
            f.write(encode(fixed))
        names = [s['nameEn'] for s in data['stations'] if s['id'] in fixes]
        title = ('[TEST] do not merge: ' if test else '') + 'Fix ' + (
            ', '.join(names) if len(names) <= 3 else f'{len(names)} stations')
        base = run('git', 'rev-parse', '--abbrev-ref', 'HEAD').strip()
        run('git', 'config', 'user.name', 'github-actions[bot]')
        run('git', 'config', 'user.email',
            '41898282+github-actions[bot]@users.noreply.github.com')
        run('git', 'checkout', '-B', branch)
        run('git', 'commit', '-m', title, '--', args.file)
        run('git', 'push', '--force', 'origin', branch)

        body = pr_body(data, fixes, test) + '\n' + marker(state)
        if pull:
            self.api('PATCH', f"pulls/{pull['number']}", title=title, body=body)
            self.comment(pull['number'], 'The proposed fixes changed. '
                                         'Please check the links again.')
        else:
            pull = self.api('POST', 'pulls', title=title, body=body,
                            head=branch, base=base)
            number = pull['number']
            self.api('POST', f'issues/{number}/assignees',
                     assignees=[self.owner])
            self.api('POST', f'pulls/{number}/requested_reviewers',
                     reviewers=[self.owner])
        print(f"Pull request: {pull['html_url']}")

    def publish_issue(self, broken, text):
        issue = next((i for i in self.get('issues?state=open&per_page=100'
                                          '&creator=github-actions[bot]')
                      if i['title'] == ISSUE_TITLE
                      and 'pull_request' not in i), None)
        if not broken:
            if issue:
                self.comment(issue['number'], 'Nothing is left to fix here.')
                self.api('PATCH', f"issues/{issue['number']}", state='closed')
            return
        state = {'broken': sorted(f"{s['id']} {s[field]}"
                                  for s, field, _, _ in broken)}
        body = text + '\n' + marker(state)
        if not issue:
            self.api('POST', 'issues', title=ISSUE_TITLE, body=body,
                     assignees=[self.owner])
        elif read_marker(issue['body']) != state:
            self.api('PATCH', f"issues/{issue['number']}", body=body)
            self.comment(issue['number'], 'The list of broken stations '
                                          'changed.\n\n' + text)


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--file', default='stations.json')
    p.add_argument('--dry-run', action='store_true',
                   help='only print the report, change nothing')
    p.add_argument('--simulate', metavar='ID', default='',
                   help='pretend the main stream of this station is broken')
    p.add_argument('--attempts', type=int, default=3)
    p.add_argument('--wait', type=int, default=600,
                   help='seconds between attempts')
    args = p.parse_args()

    with open(args.file, encoding='utf-8') as f:
        raw = f.read()
    data = json.loads(raw)
    problems = validate(data)
    if problems:
        sys.exit('Phones would reject this list:\n' + '\n'.join(problems))

    github = None if args.dry_run else GitHub()
    preferred, rejected = {}, set()
    if github and not args.simulate:
        # Stay with a fix that is already waiting for review.
        for pull in github.pulls(BRANCH, 'open'):
            preferred = read_marker(pull['body']).get('fixes', {})
        rejected = github.rejected()

    fixes, broken, unreachable = check(data, args, preferred, rejected)
    text = report(fixes, broken, unreachable, data)
    print(text)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a',
                  encoding='utf-8') as f:
            f.write(text)
    if github:
        if not args.simulate:
            github.publish_issue(broken, text)
        github.publish_fixes(args, data, raw, fixes, bool(args.simulate))


if __name__ == '__main__':
    main()
