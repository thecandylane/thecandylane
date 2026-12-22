"""Offline fixtures for server counting, OpenRouter history and the token display."""
import contextlib, datetime as dt, io, json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

import card
import server_tokens


def write_log(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(row) for row in rows) + '\n')


def claude(rid, mid, tokens, day='2026-11-01'):
    return {'requestId': rid, 'timestamp': day + 'T12:00:00Z', 'message': {'id': mid, 'model': 'claude-model', 'usage': {'input_tokens': tokens,
             'output_tokens': 2, 'cache_read_input_tokens': 5, 'cache_creation_input_tokens': 3}}}


def codex(ts, inp, out):
    return {'type': 'event_msg', 'timestamp': ts, 'payload': {'type': 'token_count', 'info': {'total_token_usage':
            {'input_tokens': inp, 'output_tokens': out, 'cached_input_tokens': inp // 2, 'reasoning_output_tokens': out // 2}}}}


class CardTests(unittest.TestCase):
    def setUp(self):  # retries never wait here
        sleep = patch('card.time.sleep')
        sleep.start()
        self.addCleanup(sleep.stop)

    def test_server_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            projects = home / '.claude/projects'
            write_log(projects / 'a.jsonl', [claude('r1', 'm1', 5), claude('r1', 'm1', 10), claude('r2', 'm2', 20)])
            write_log(projects / 'b.jsonl', [claude(None, 'm1', 10), claude('r3', 'm3', 40, '2026-11-02')])
            sessions = home / '.codex/sessions'
            a, b, c = codex('2026-11-01T12:00:00Z', 100, 20), codex('2026-11-01T12:01:00Z', 150, 40), codex('2026-11-01T12:02:00Z', 180, 50)
            write_log(sessions / 'rollout-a.jsonl', [a, b])
            write_log(sessions / 'rollout-b.jsonl', [a, b, c, codex('2026-11-02T12:03:00Z', 10, 2)])
            expected = {'claude': {'2026-11-01': 50, '2026-11-02': 50}, 'codex': {'2026-11-01': 230, '2026-11-02': 12}}
            self.assertEqual(server_tokens.collect(home), expected)
            self.assertEqual(server_tokens.collect(home / 'absent'), {'claude': None, 'codex': None})
        with patch('card.SERVER', 'fixture-server'), patch('card.subprocess.run') as run:
            run.return_value.stdout = json.dumps(expected)
            self.assertEqual(card.server_tokens(), expected)
            self.assertEqual(run.call_args.args[0][-2:], ['fixture-server', 'python3 -'])
            self.assertIn('def codex_tokens', run.call_args.kwargs['input'])

    def test_activity_response(self):
        today = dt.date(2026, 12, 22)
        response = {'data': [{'date': '2026-12-21', 'prompt_tokens': 100, 'completion_tokens': 20, 'cached_tokens': 50, 'reasoning_tokens': 9},
                             {'date': '2026-12-21', 'prompt_tokens': 12, 'completion_tokens': 3},
                             {'date': '2026-11-22', 'prompt_tokens': 7, 'completion_tokens': 1},
                             {'date': '2026-11-21', 'prompt_tokens': 999, 'completion_tokens': 999},
                             {'date': '2026-12-22', 'prompt_tokens': 999, 'completion_tokens': 999}]}
        self.assertEqual(card.activity_days(response, today), {'2026-12-21': 135, '2026-11-22': 8})
        with patch.dict('os.environ', {'OPENROUTER_MANAGEMENT_KEY': 'fixture-only'}), patch('card.http.client.HTTPSConnection') as https:
            fake = https.return_value.getresponse.return_value
            fake.status = 200
            fake.read.return_value = json.dumps(response).encode()
            with patch('card.activity_days', return_value={'2026-12-21': 135}):
                self.assertEqual(card.openrouter_tokens(), {'2026-12-21': 135})
            https.assert_called_once_with('openrouter.ai', timeout=30)
            method, url = https.return_value.request.call_args.args
            self.assertEqual((method, url), ('GET', '/api/v1/activity'))
            self.assertEqual(https.return_value.request.call_args.kwargs['headers']['Authorization'], 'Bearer fixture-only')

    def test_activity_forms_retry_and_no_key_in_errors(self):
        # 2026-12-22: the first real run failed with ValueError, and one in three connections dropped
        today = dt.date(2026, 12, 22)
        rows = [{'date': '2026-12-21 00:00:00', 'prompt_tokens': 5.0, 'completion_tokens': None}, {'date': '2026-12-21', 'prompt_tokens': 2, 'completion_tokens': 1}]
        self.assertEqual(card.activity_days({'data': rows}, today), {'2026-12-21': 8})
        drops = [OSError(), OSError(), {'2026-12-21': 8}]
        def read():
            step = drops.pop(0)
            if isinstance(step, Exception):
                raise step
            return step
        self.assertEqual(card.retry(read, wait=0), {'2026-12-21': 8})
        err = io.StringIO()
        with patch('card.macbook_tokens', side_effect=RuntimeError), patch('card.mini_tokens', side_effect=RuntimeError), \
             patch('card.server_tokens', side_effect=RuntimeError), contextlib.redirect_stderr(err), \
             patch.dict(os.environ, {'OPENROUTER_MANAGEMENT_KEY': 'secret-key\nx'}):
            card._update_tokens({}, {})
        self.assertIn('OpenRouter not read: ValueError', err.getvalue())
        self.assertNotIn('secret-key', err.getvalue())

    def test_cached_sources_and_overlap(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(io.StringIO()) as err:
            path = Path(tmp) / 'tokens.json'
            path.write_text('{"macbook": 100, "mini": 20}')
            with patch('card.macbook_tokens', return_value=(500, {'2026-10-01': 30, '2026-11-01': 40})), \
                 patch('card.mini_tokens', return_value=60), patch('card.server_tokens', return_value={'claude': {'2026-10-01': 10}, 'codex': {'2026-10-01': 20}}), \
                 patch('card.openrouter_tokens', return_value={'2026-10-01': 100, '2026-11-01': 200}):
                self.assertEqual(card.tokens(path), {'macbook': 500, 'mini': 60, 'server': 30, 'openrouter': 230})
            # The first day rolled out of the response; its gross history stays. The server's Codex read failed.
            with patch('card.macbook_tokens', return_value=(520, {'2026-10-01': 30, '2026-11-01': 50})), \
                 patch('card.mini_tokens', side_effect=OSError('fixture error')), patch('card.server_tokens', return_value={'claude': {'2026-10-01': 7, '2026-11-01': 5}, 'codex': None}), \
                 patch('card.openrouter_tokens', return_value={'2026-11-01': 210, '2026-12-01': 20}):
                expected = {'macbook': 520, 'mini': 60, 'server': 35, 'openrouter': 250}
                self.assertEqual(card.tokens(path), expected)
            with patch('card.macbook_tokens', side_effect=OSError('fixture error')), patch('card.mini_tokens', side_effect=OSError('fixture error')), \
                 patch('card.server_tokens', side_effect=OSError('fixture error')), patch('card.openrouter_tokens', side_effect=OSError('fixture-only')):
                self.assertEqual(card.tokens(path), expected)
            self.assertEqual(json.loads(path.read_text()), expected)
            saved = json.loads(path.with_name('tokens-private.json').read_text())
            self.assertEqual(saved['openrouter_days']['2026-10-01'], 100)
            self.assertEqual(saved['server_days'], {'claude': {'2026-10-01': 10, '2026-11-01': 5}, 'codex': {'2026-10-01': 20}})
            self.assertNotIn('fixture-only', path.read_text() + err.getvalue())
            # Expired logs and smaller partial day counts must neither shrink the old days nor block new ones.
            with patch('card.macbook_tokens', side_effect=OSError), patch('card.mini_tokens', side_effect=OSError), \
                 patch('card.server_tokens', return_value={'claude': {'2026-11-01': 3, '2026-12-01': 12}, 'codex': {}}), \
                 patch('card.openrouter_tokens', side_effect=OSError):
                self.assertEqual(card.tokens(path)['server'], 47)

    def test_public_cache_migration(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(io.StringIO()):
            path = Path(tmp) / 'tokens.json'
            path.write_text(json.dumps({'macbook': 100, 'mini': 20, 'server': 50, 'openrouter': 60,
                                        'server_components': {'claude': 40, 'codex': 10},
                                        'openrouter_days': {'2026-10-01': 80}, 'openrouter_hub_days': {'2026-10-01': 20}}))
            with patch('card.macbook_tokens', side_effect=OSError), patch('card.mini_tokens', side_effect=OSError), \
                 patch('card.server_tokens', return_value={'claude': {'2026-11-01': 30}, 'codex': None}), \
                 patch('card.openrouter_tokens', side_effect=OSError):
                expected = {'macbook': 100, 'mini': 20, 'server': 50, 'openrouter': 60}
                self.assertEqual(card.tokens(path), expected)
                self.assertEqual(json.loads(path.read_text()), expected)
            state = json.loads(path.with_name('tokens-private.json').read_text())
            self.assertEqual(state['openrouter_days'], {'2026-10-01': 80})
            self.assertEqual(state['openrouter_hub_days'], {'2026-10-01': 20})
            self.assertEqual(state['server_unallocated']['claude'], 10)
            # Migration is one-time, and a newly observed day increases the previous aggregate.
            with patch('card.macbook_tokens', side_effect=OSError), patch('card.mini_tokens', side_effect=OSError), \
                 patch('card.server_tokens', return_value={'claude': {'2026-12-01': 5}, 'codex': {'2026-12-01': 10}}), \
                 patch('card.openrouter_tokens', side_effect=OSError):
                self.assertEqual(card.tokens(path)['server'], 55)
            self.assertEqual(set(json.loads(path.read_text())), {'macbook', 'mini', 'server', 'openrouter'})

    def test_token_text_fits_through_999b(self):
        ns = {'s': 'http://www.w3.org/2000/svg'}
        now = dt.datetime(2026, 12, 22, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            font = Path(tmp) / 'fixture.woff'
            font.write_bytes(b'fixture font')
            with patch('card.FONT', str(font)):
                for total in (99_000_000_000, 100_000_000_000, 999_999_999_999):
                    tok = {'macbook': total - 30, 'mini': 10, 'server': 10, 'openrouter': 10}
                    svg = card.render({now.date(): 1}, {}, 0, 0, [], tok, now)
                    root = ET.fromstring(svg)
                    elements = root.findall('s:text', ns)
                    number = next(e for e in elements if e.text == f'{total:,}')
                    approx = next(e for e in elements if (e.text or '').startswith('≈ '))
                    self.assertEqual(approx.get('text-anchor'), 'end')
                    x = float(number.get('x')) + len(number.text) * float(number.get('font-size'))
                    left = float(approx.get('x')) - len(approx.text) * float(approx.get('font-size')) * .65
                    self.assertLessEqual(x + 16, left)
                    self.assertIn('/250B', svg)


if __name__ == '__main__':
    unittest.main()
