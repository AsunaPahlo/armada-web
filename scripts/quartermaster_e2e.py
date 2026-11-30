"""
Quartermaster end-to-end test: Armada's /restock relay and runner with simulated game clients that use the real
network code of every component.

    .venv/Scripts/python.exe scripts/quartermaster_e2e.py [--scratch DIR] [--quartermaster DIR] [--harbormaster DIR]

Processes (each logs to its own file in a fresh run folder under --scratch):
- Armada: run.py with ARMADA_RESTOCK_ENABLED=true on a free local port and a temporary SQLite database
  (data/armada.db is never opened; the keys and the admin user are made by scripts/quartermaster_e2e_helper.py).
- the launcher: Harbormaster's tools/e2e_launcher.py (the real ArmadaLink with a fake main loop).
- workers Main, Alt and the external Friend, and the distributor Dist: the Quartermaster plugin's tools/E2E harness
  (Quartermaster.Core's connection, sessions and RunOrchestrator over the plugin's Socket.IO transport, with simulated
  game actions).

Scenarios:
  A  the distributor requests a run; it ends with a run report that Armada stores.
  C  Armada is killed mid-run and restarted: the distributor and workers reconnect, the run ends (aborted)
     without a stale report, and the next run completes.
  B  with the distributor stopped, POST /restock/api/run starts an unattended run: the launcher launches the
     distributor client, the run completes and the client is closed again.
  D  the external worker Friend never receives an order (its character is included, and posted by B, but its
     account is never ticked).
  E  two regions: an EU distributor (Dist, launched by Armada for its section) and an NA one (DistNA) serve one
     run in two sections; the NA distributor meets the EU supplier on the OCE meeting world (Ravana). One combined
     report; the client Armada launched is closed and restock mode ends once.
Prints PASS/FAIL per scenario with evidence lines; every child process is killed at the end.
"""
import argparse
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime

import requests

ARMADA_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable

TARGET_TANKS, TARGET_KITS = 1000, 500
CHARACTERS = {
    'Main': [
        {'cid': 1001, 'name': 'Main One', 'homeWorld': 'Moogle', 'ceruleum': 200, 'repairKits': 100,
         'hasSubmarines': True},
        {'cid': 1002, 'name': 'Main Two', 'homeWorld': 'Cerberus', 'ceruleum': 900, 'repairKits': 500,
         'hasSubmarines': True},
        {'cid': 1003, 'name': 'Main Three', 'homeWorld': 'Moogle', 'ceruleum': 0, 'repairKits': 0,
         'hasSubmarines': False},
    ],
    'Alt': [
        {'cid': 2001, 'name': 'Alt One', 'homeWorld': 'Moogle', 'ceruleum': 0, 'repairKits': 0,
         'hasSubmarines': True},
        {'cid': 2002, 'name': 'Alt Supplier', 'homeWorld': 'Moogle', 'ceruleum': 0, 'repairKits': 0,
         'hasSubmarines': True, 'storageTanks': 100000, 'storageKits': 50000},
    ],
    'NaAlt': [
        {'cid': 4001, 'name': 'Na One', 'homeWorld': 'Gilgamesh', 'ceruleum': 0, 'repairKits': 0,
         'hasSubmarines': True},
    ],
    'Friend': [
        {'cid': 3001, 'name': 'Friend One', 'homeWorld': 'Moogle', 'ceruleum': 0, 'repairKits': 0,
         'hasSubmarines': True},
    ],
}
DISTRIBUTOR = {'cid': 9001, 'name': 'Dist Self', 'world': 'Moogle', 'tanks': 100, 'kits': 50}
DISTRIBUTOR_NA = {'cid': 9002, 'name': 'Dist Na', 'world': 'Gilgamesh', 'tanks': 100, 'kits': 50}
NA_CID = 4001
SUPPLIER_CID = 2002
FRIEND_CID = 3001
SERVED_CIDS = (1001, 1002, 2001)  # included, with submarines, below target, on the owner's accounts

SETTINGS = {
    'targetTanks': TARGET_TANKS, 'targetKits': TARGET_KITS, 'overrides': {},
    'included': [1001, 1002, 1003, 2001, FRIEND_CID], 'suppliers': [SUPPLIER_CID],
    'meetingAetheryteId': 8, 'stepTimeoutMinutes': 2, 'gatherTimeoutMinutes': 3,
}

ACTION_DELAY_MS = 300
RUN_TIMEOUT = 300


def now():
    return datetime.now().strftime('%H:%M:%S')


def say(message):
    print(f'{now()} [driver] {message}', flush=True)


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class LogFile:
    """A child's log file, read whole on every poll (they are small)."""

    def __init__(self, path):
        self.path = path

    def lines(self):
        try:
            with open(self.path, encoding='utf-8', errors='replace') as f:
                return f.read().splitlines()
        except OSError:
            return []

    def mark(self):
        return len(self.lines())

    def find(self, pattern, since=0):
        regex = re.compile(pattern)
        return [line for line in self.lines()[since:] if regex.search(line)]

    def wait(self, pattern, timeout, since=0):
        """The first line after `since` matching pattern; None after timeout."""
        deadline = time.time() + timeout
        while True:
            found = self.find(pattern, since)
            if found:
                return found[0]
            if time.time() >= deadline:
                return None
            time.sleep(0.25)


class Child:
    def __init__(self, name, args, log_path, env=None, cwd=None, stdin=False):
        self.name = name
        self.log = LogFile(log_path)
        out = open(log_path, 'ab')
        try:
            self.proc = subprocess.Popen(args, stdout=out, stderr=subprocess.STDOUT, cwd=cwd, env=env,
                                         stdin=subprocess.PIPE if stdin else subprocess.DEVNULL)
        finally:
            out.close()
        say(f'started {name} (pid {self.proc.pid}) -> {log_path}')

    @property
    def pid(self):
        return self.proc.pid

    def alive(self):
        return self.proc.poll() is None

    def send(self, command):
        say(f'{self.name} <- {command}')
        self.proc.stdin.write((command + '\n').encode())
        self.proc.stdin.flush()

    def kill(self):
        if self.alive():
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(self.proc.pid)], capture_output=True)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            say(f'killed {self.name} (pid {self.proc.pid})')

    def stop(self, timeout=30):
        """quit on stdin, then kill if it lingers."""
        try:
            self.send('quit')
            self.proc.wait(timeout=timeout)
            say(f'{self.name} exited ({self.proc.returncode})')
        except Exception:
            self.kill()


class Result:
    def __init__(self, name, title):
        self.name, self.title = name, title
        self.evidence, self.problems = [], []
        self.pending = None

    def check(self, ok, what, line=None):
        (self.evidence if ok else self.problems).append(f'{what}: {line}' if line else what)
        return ok

    def need(self, log, pattern, what, timeout, since=0):
        line = log.wait(pattern, timeout, since)
        self.check(line is not None, what if line else f'{what} (no line matching {pattern!r} in {log.path})',
                   line)
        return line

    @property
    def status(self):
        if self.pending:
            return 'PENDING'
        return 'PASS' if not self.problems and self.evidence else 'FAIL'


class Harness:
    def __init__(self, args):
        self.args = args
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        self.dir = os.path.join(args.scratch, f'e2e-{stamp}')
        self.logs = os.path.join(self.dir, 'logs')
        self.pids = os.path.join(self.dir, 'pids')
        for d in (self.logs, self.pids):
            os.makedirs(d, exist_ok=True)
        self.db_path = os.path.join(self.dir, 'armada-e2e.db')
        self.db_uri = 'sqlite:///' + self.db_path.replace('\\', '/')
        self.port = free_port()
        self.url = f'http://127.0.0.1:{self.port}'
        self.password = secrets.token_hex(12)
        self.children = []
        self.armada = None
        self.armada_starts = 0
        self.http = None
        self.csrf = None
        self.web_run_cids = None
        self.exe = os.path.join(args.quartermaster, 'tools', 'E2E', 'bin', 'Release', 'net10.0',
                                'QuartermasterE2E.exe')

    # --- processes ---

    def spawn(self, name, args, stdin=False, env=None, cwd=None, log_name=None):
        child = Child(name, args, os.path.join(self.logs, log_name or f'{name}.log'), env=env, cwd=cwd,
                      stdin=stdin)
        self.children.append(child)
        return child

    def write_pid(self, account, child):
        with open(os.path.join(self.pids, f'{account}.pid'), 'w', encoding='utf-8') as f:
            f.write(str(child.pid))

    def build(self):
        say('building the Quartermaster E2E harness')
        project = os.path.join(self.args.quartermaster, 'tools', 'E2E', 'QuartermasterE2E.csproj')
        result = subprocess.run(['dotnet', 'build', project, '-c', 'Release', '-nologo', '-v', 'q'],
                                capture_output=True, text=True)
        if result.returncode != 0 or not os.path.exists(self.exe):
            print(result.stdout[-4000:], result.stderr[-2000:])
            raise SystemExit('dotnet build of tools/E2E failed')

    def armada_env(self):
        env = dict(os.environ)
        env.update({'ARMADA_RESTOCK_ENABLED': 'true', 'ARMADA_HOST': '127.0.0.1', 'ARMADA_PORT': str(self.port),
                    'ARMADA_DEBUG': 'false', 'SQLALCHEMY_DATABASE_URI': self.db_uri,
                    'ARMADA_PASSWORD': self.password, 'PYTHONUNBUFFERED': '1', 'PYTHONIOENCODING': 'utf-8'})
        return env

    def setup_db(self):
        keys_path = os.path.join(self.dir, 'keys.json')
        result = subprocess.run([PYTHON, os.path.join(ARMADA_DIR, 'scripts', 'quartermaster_e2e_helper.py'), 'setup',
                                 keys_path, self.password], cwd=ARMADA_DIR, env=self.armada_env(),
                                capture_output=True, text=True, encoding='utf-8', errors='replace')
        with open(os.path.join(self.logs, 'helper.log'), 'w', encoding='utf-8') as f:
            f.write(result.stdout + result.stderr)
        if result.returncode != 0:
            raise SystemExit(f'key setup failed:\n{result.stdout[-3000:]}\n{result.stderr[-3000:]}')
        with open(keys_path, encoding='utf-8') as f:
            self.keys = json.load(f)
        with open(os.path.join(self.dir, 'launcher.key'), 'w', encoding='utf-8') as f:
            f.write(self.keys['launcher'])
        say(f'created keys {sorted(self.keys)} in {self.db_path}')

    def start_armada(self):
        self.armada_starts += 1
        self.armada = self.spawn(f'armada#{self.armada_starts}', [PYTHON, 'run.py'], env=self.armada_env(),
                                 cwd=ARMADA_DIR, log_name=f'armada-{self.armada_starts}.log')
        deadline = time.time() + 120
        while time.time() < deadline:
            if not self.armada.alive():
                raise SystemExit(f'Armada exited at start; see {self.armada.log.path}')
            try:
                if requests.get(f'{self.url}/auth/login', timeout=3).status_code == 200:
                    say(f'Armada is up at {self.url}')
                    return
            except requests.RequestException:
                pass
            time.sleep(0.5)
        raise SystemExit(f'Armada did not come up; see {self.armada.log.path}')

    def login(self):
        self.http = requests.Session()
        page = self.http.post(f'{self.url}/auth/login', data={'username': 'admin', 'password': self.password},
                              timeout=10)
        page = self.http.get(f'{self.url}/restock/keys', timeout=10)
        match = re.search(r'name="csrf-token" content="([0-9a-f]+)"', page.text)
        if page.status_code != 200 or not match:
            raise SystemExit(f'could not log in to Armada as admin (GET /restock/keys -> {page.status_code})')
        self.csrf = match.group(1)
        say('logged in to Armada as admin')

    def post(self, path, payload):
        response = self.http.post(f'{self.url}{path}', json=payload, headers={'X-CSRF-Token': self.csrf},
                                  timeout=15)
        try:
            body = response.json()
        except ValueError:
            body = {'raw': response.text[:300]}
        say(f'POST {path} -> {response.status_code} {body}')
        return response.status_code, body

    def get_state(self):
        try:
            response = self.http.get(f'{self.url}/restock/api/state', timeout=10)
            return response.json() if response.status_code == 200 else None
        except (requests.RequestException, ValueError):
            return None

    def runs(self):
        """Stored restock runs, newest first (read straight from the run's SQLite file)."""
        con = sqlite3.connect(self.db_path, timeout=10)
        try:
            rows = con.execute('SELECT id, kind, reason, stopped_reason, characters, tanks_given, kits_given, '
                               'report_json FROM restock_runs ORDER BY id DESC').fetchall()
        finally:
            con.close()
        return [{'id': r[0], 'kind': r[1], 'reason': r[2], 'stopped_reason': r[3], 'characters': r[4],
                 'tanks_given': r[5], 'kits_given': r[6], 'report': json.loads(r[7])} for r in rows]

    def e2e_args(self, mode, key, extra):
        return [self.exe, mode, '--url', self.url, '--key', key, '--delay-ms', str(ACTION_DELAY_MS),
                '--trace-transport'] + extra

    def distributor_args(self, tag='distributor', d=DISTRIBUTOR, key='distributor'):
        return self.e2e_args('distributor', self.keys[key],
                             ['--cid', str(d['cid']), '--name', d['name'], '--world', d['world'],
                              '--tanks', str(d['tanks']), '--kits', str(d['kits']), '--tag', tag])

    def start_clients(self):
        launcher_config = {
            'accounts': ['Dist', 'Main', 'Alt'],
            'pid_dir': self.pids,
            'commands': {'Dist': self.distributor_args('distributor(launched)')},
            'logs': {'Dist': os.path.join(self.logs, 'distributor-launched.log')},
        }
        config_path = os.path.join(self.dir, 'launcher.json')
        with open(config_path, 'w', encoding='utf-8') as f:
            json.dump(launcher_config, f, indent=2)
        hm_python = os.path.join(self.args.harbormaster, '.venv', 'Scripts', 'python.exe')
        if not os.path.exists(hm_python):
            hm_python = PYTHON
        self.launcher = self.spawn('launcher', [hm_python, '-u', os.path.join(self.args.harbormaster, 'tools',
                                                                               'e2e_launcher.py'),
                                                '--url', self.url, '--key-file',
                                                os.path.join(self.dir, 'launcher.key'), '--config', config_path])
        self.workers = {}
        for account in ('Main', 'Alt', 'Friend', 'NaAlt'):
            chars_path = os.path.join(self.dir, f'chars-{account}.json')
            with open(chars_path, 'w', encoding='utf-8') as f:
                json.dump(CHARACTERS[account], f)
            child = self.spawn(f'worker-{account}', self.e2e_args('worker', self.keys[account],
                                                                   ['--account', account, '--chars', '@' + chars_path]),
                               stdin=True)
            self.workers[account] = child
            if account in ('Main', 'Alt'):
                self.write_pid(account, child)
        self.distributor = self.spawn('distributor', self.distributor_args(), stdin=True)
        self.write_pid('Dist', self.distributor)

    def kill_all(self):
        for child in reversed(self.children):
            try:
                child.kill()
            except Exception as e:
                say(f'could not kill {child.name}: {e}')
        # A distributor the launcher started is not one of ours.
        for name in os.listdir(self.pids):
            if name.endswith('.pid'):
                try:
                    with open(os.path.join(self.pids, name), encoding='utf-8') as f:
                        pid = int(f.read().strip())
                    subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)], capture_output=True)
                except (OSError, ValueError):
                    pass

    # --- shared checks ---

    def wait_ready(self, result, since=None):
        since = since or {}
        for account, worker in self.workers.items():
            result.need(worker.log, r'AUTHENTICATED role=worker', f'{account} worker signed in', 60,
                        since.get(account, 0))
        result.need(self.launcher.log, r'LINK connected', 'launcher signed in', 60, since.get('launcher', 0))

    def wait_accounts_stored(self, expect):
        """Waits until Armada's state lists every character with the expected counts (when the page API exists)."""
        deadline = time.time() + 30
        state = None
        while time.time() < deadline:
            state = self.get_state()
            if state is None:
                time.sleep(2)  # no /restock/api/state on this branch: give the hellos a moment
                return True
            rows = {int(r['cid']): (r['ceruleum'], r['repairKits']) for r in state.get('rows', [])}
            if all(rows.get(cid) == counts for cid, counts in expect.items()):
                return True
            time.sleep(0.5)
        say(f'Armada did not show the expected counts; last state rows: {state and state.get("rows")}')
        return False

    def initial_counts(self):
        return {c['cid']: (c['ceruleum'], c['repairKits']) for chars in CHARACTERS.values() for c in chars}

    def reset_workers(self):
        for account in ('Main', 'Alt'):
            self.workers[account].send('reset')
        return self.wait_accounts_stored(self.initial_counts())

    @staticmethod
    def report_of(line):
        match = re.search(r'report=(\{.*\})\s*$', line or '')
        if not match:
            return None
        try:
            return json.loads(match.group(1))
        except ValueError:
            return None

    def check_report(self, result, report, label, selected_1003=True):
        if not result.check(report is not None, f'{label}: report decoded'):
            return
        outcomes = {o['cid']: o for o in report.get('outcomes', [])}
        result.check(report.get('stoppedReason') is None, f'{label}: not stopped',
                     f"stoppedReason={report.get('stoppedReason')}")
        for cid in SERVED_CIDS:
            o = outcomes.get(cid)
            ok = (o is not None and o.get('skipReason') is None and o['tanksAfter'] >= TARGET_TANKS
                  and o['kitsAfter'] >= TARGET_KITS)
            result.check(ok, f'{label}: {cid} restocked to target', json.dumps(o))
        o = outcomes.get(1003)
        if selected_1003:  # included without submarines: in the in-game selection, skipped by the plan
            result.check(o is not None and o.get('skipReason') == 'no submarines', f'{label}: 1003 skipped',
                         json.dumps(o))
        result.check(FRIEND_CID not in outcomes and SUPPLIER_CID not in outcomes,
                     f'{label}: no outcome for the external friend or the supplier', str(sorted(outcomes)))

    def check_stored_run(self, result, reason_prefix, label, after_id=0):
        deadline = time.time() + 15
        run = None
        while time.time() < deadline:
            runs = [r for r in self.runs() if r['id'] > after_id and r['kind'] == 'run'
                    and r['reason'].startswith(reason_prefix)]
            if runs:
                run = runs[0]
                break
            time.sleep(0.5)
        result.check(run is not None and run['stopped_reason'] is None,
                     f'{label}: Armada stored the run report',
                     run and json.dumps({k: run[k] for k in ('id', 'reason', 'stopped_reason', 'characters',
                                                             'tanks_given', 'kits_given')}))
        return run

    def last_run_id(self):
        runs = self.runs()
        return runs[0]['id'] if runs else 0

    # --- scenarios ---

    def setup_scenario(self):
        r = Result('setup', 'clients sign in, settings import, distributor character')
        self.wait_ready(r)
        r.need(self.distributor.log, r'AUTHENTICATED role=distributor account=Dist', 'distributor signed in', 60)
        status, body = self.post('/restock/settings/import', SETTINGS)
        r.check(status == 200 and body.get('success'), 'settings imported (8 keys)', f'{status} {body}')
        r.need(self.distributor.log, r'SETTINGS targets=1000/500', 'distributor received the settings', 30)
        mark = self.distributor.log.mark()
        self.distributor.send('use_as_distributor')
        r.need(self.distributor.log, r'SETTINGS .*distributor=Dist Self@Moogle\(9001\)',
               'Armada stored the distributor character and pushed the settings back', 30, mark)
        r.check(self.wait_accounts_stored(self.initial_counts()), 'Armada stored every worker\'s characters')
        return r

    def scenario_a(self):
        r = Result('A', 'request_run from the distributor ends with a run report')
        before = self.last_run_id()
        mark = self.distributor.log.mark()
        self.distributor.send('request_run')
        r.need(self.distributor.log, r'START_RUN reason=ingame', 'Armada started the run (start_run)', 30, mark)
        r.need(self.distributor.log, r'PLAN demand=1900/900', 'the plan covers the three served characters', 30, mark)
        line = r.need(self.distributor.log, r'RUN_ENDED', 'the run ended', RUN_TIMEOUT, mark)
        r.need(self.workers['Alt'].log, r'ORDER gather', 'the supplier gathered', 5)
        r.need(self.workers['Main'].log, r'ORDER_DONE receive', 'Main received a trade', 5)
        self.check_report(r, self.report_of(line), 'A')
        r.need(self.workers['Main'].log, r'RESUMED multi-mode', 'Main resumed multi-mode', 10)
        r.check(not self.distributor.log.find(r'Could not send the run report', mark),
                'the report was sent (no send failure logged)')
        self.check_stored_run(r, 'ingame', 'A', before)
        return r

    def scenario_c(self):
        r = Result('C', 'Armada restart mid-run: clients reconnect, the run ends cleanly')
        r.check(self.reset_workers(), 'workers reset to their initial counts')
        marks = {a: w.log.mark() for a, w in self.workers.items()}
        marks['launcher'] = self.launcher.log.mark()
        mark = self.distributor.log.mark()
        self.distributor.send('request_run')
        r.need(self.distributor.log, r'START_RUN reason=ingame', 'run started', 30, mark)
        trading = r.need(self.distributor.log, r'STATUS .*(receiving|trading)|RUN_ENDED', 'run is trading',
                         RUN_TIMEOUT, mark)
        if trading is None or 'RUN_ENDED' in trading:
            r.check(False, 'the run ended before it traded: Armada was not restarted mid-run', trading)
            return r
        old = self.armada
        old.kill()
        r.check(True, 'killed Armada mid-run', f'pid {old.pid} at {now()}')
        r.need(self.distributor.log, r'CONNECTION_LOST', 'distributor saw the connection drop', 30, mark)
        ended = r.need(self.distributor.log, r'RUN_ENDED', 'the run ended on the distributor', 60, mark)
        report = self.report_of(ended)
        r.check(report is not None and report.get('stoppedReason') == 'aborted', 'run stopped as aborted',
                report and f"stoppedReason={report.get('stoppedReason')}")
        r.need(self.distributor.log, r'(Could not send the run report|Not sending the run report)',
               'the stale report was not sent', 30, mark)
        for account in ('Main', 'Alt'):
            r.need(self.workers[account].log, r'CONNECTION_LOST', f'{account} saw the connection drop', 30,
                   marks[account])
        paused = [a for a in ('Main', 'Alt') if self.workers[a].log.find(r'ORDER_DONE pause', marks[a])
                  and not self.workers[a].log.find(r'RESUMED multi-mode', marks[a])]
        for account in paused:  # paused by the aborted run: the worker restores multi-mode on its own
            r.need(self.workers[account].log, r'PAUSE_GIVEN_UP', f'{account} restored multi-mode itself', 30,
                   marks[account])
        time.sleep(2)
        self.start_armada()
        self.login()
        r.need(self.distributor.log, r'AUTHENTICATED role=distributor account=Dist .*epoch=2',
               'distributor signed in again', 60, mark)
        self.wait_ready(r, marks)
        r.need(self.distributor.log, r'SETTINGS targets', 'distributor got the settings again', 30, mark)
        r.check(not self.distributor.log.find(r'FATAL|Unhandled exception', 0), 'distributor did not crash')
        state = self.get_state()
        if state is not None:
            r.check(state.get('job') is None and not state['status']['busy'], 'Armada has no job after restart',
                    json.dumps({'job': state.get('job'), 'status': state.get('status')}))
        busy = [a for a in ('Main', 'Alt') if self.workers[a].log.find(r'ORDER_REFUSED busy', marks[a])]
        r.check(not busy, 'no worker was left busy', ','.join(busy) or None)
        # The next run must complete normally.
        before = self.last_run_id()
        mark2 = self.distributor.log.mark()
        self.distributor.send('request_run')
        r.need(self.distributor.log, r'START_RUN reason=ingame', 'a run after the restart started', 30, mark2)
        line = r.need(self.distributor.log, r'RUN_ENDED', 'the run after the restart ended', RUN_TIMEOUT, mark2)
        report = self.report_of(line)
        r.check(report is not None and report.get('stoppedReason') is None, 'the run after the restart finished',
                report and f"stoppedReason={report.get('stoppedReason')}")
        if report is not None:
            outcomes = {o['cid']: o for o in report.get('outcomes', [])}
            for cid in SERVED_CIDS:
                o = outcomes.get(cid)
                r.check(o is not None and o['tanksAfter'] >= TARGET_TANKS and o['kitsAfter'] >= TARGET_KITS,
                        f'C: {cid} at target after the follow-up run', json.dumps(o))
        self.check_stored_run(r, 'ingame', 'C (follow-up run)', before)
        return r

    def scenario_d(self):
        r = Result('D', 'the external friend\'s worker never receives orders')
        friend = self.workers['Friend']
        r.check(bool(friend.log.find(r'AUTHENTICATED role=worker account=Friend external=True')),
                'Friend signed in as an external worker',
                (friend.log.find(r'AUTHENTICATED role=worker account=Friend') or [None])[0])
        orders = friend.log.find(r'ORDER')
        r.check(not orders, 'Friend received no orders during any run', orders[0] if orders else
                f'0 ORDER lines in {friend.log.path}')
        stored = self.runs()
        in_reports = [run['id'] for run in stored
                      if any(o.get('cid') == FRIEND_CID for o in run['report'].get('outcomes', []))]
        r.check(bool(stored) and not in_reports, 'no stored run report mentions the friend\'s character',
                f'{len(stored)} runs checked' if not in_reports else f'runs {in_reports}')
        starts = self.distributor.log.find(r'START_RUN') + LogFile(
            os.path.join(self.logs, 'distributor-launched.log')).find(r'START_RUN')
        leaked = [s for s in starts if re.search(rf'\b{FRIEND_CID}\b', s)]
        r.check(bool(starts) and not leaked, 'no start_run selection contained the friend\'s cid',
                leaked[0] if leaked else f'{len(starts)} start_run lines checked')
        if self.web_run_cids is not None:  # B posted the friend's cid without ticking the account
            web = [s for s in starts if 'reason=manual:' in s]
            r.check(str(FRIEND_CID) in self.web_run_cids and bool(web)
                    and not any(str(FRIEND_CID) in s for s in web),
                    'the web run posted the friend\'s cid (account not ticked) and Armada dropped it',
                    f'posted {self.web_run_cids}; {web[0] if web else "no web start_run"}')
        return r

    def health(self):
        r = Result('logs', 'no tracebacks or crashes in any process log')
        patterns = {'armada-': r'Traceback|Restock tick failed|Restock hook failed',
                    'launcher': r'ERROR|Traceback', 'worker-': r'FATAL|Unhandled exception',
                    'distributor': r'FATAL|Unhandled exception|failed unexpectedly'}
        for name in sorted(os.listdir(self.logs)):
            pattern = next((p for prefix, p in patterns.items() if name.startswith(prefix)), None)
            if pattern is None:
                continue
            found = LogFile(os.path.join(self.logs, name)).find(pattern)
            r.check(not found, f'{name} clean', found[0] if found else None)
        # A pause refused as "distributor offline" while the distributor was signed in means the worker saw the
        # distributor_presence messages out of order (see the transport order probe in the report).
        for account, worker in self.workers.items():
            refused = worker.log.find(r'ORDER_FAILED pause: The distributor is offline')
            r.check(not refused, f'{account} never refused a pause as "distributor offline"',
                    refused[0] if refused else None)
            if refused:
                presence = worker.log.find(r'DISTRIBUTOR_PRESENCE')
                r.problems.append(f'{account} presence sequence: ' + ' | '.join(presence[-4:]))
        return r

    def scenario_b(self):
        r = Result('B', 'unattended run via POST /restock/api/run with the distributor stopped')
        r.check(self.reset_workers(), 'workers reset to their initial counts')
        self.distributor.stop()
        r.check(not self.distributor.alive(), 'distributor stopped')
        r.need(self.launcher.log, r"RUNNING \['Alt', 'Main'\]", 'launcher sees Dist not running', 30)
        time.sleep(2)
        launched = LogFile(os.path.join(self.logs, 'distributor-launched.log'))
        before = self.last_run_id()
        lmark = self.launcher.log.mark()
        cids = [str(c) for c in SERVED_CIDS + (FRIEND_CID,)]
        self.web_run_cids = cids
        status, body = self.post('/restock/api/run', {'cids': cids})
        if status == 404:
            r.pending = 'POST /restock/api/run is not present on this branch'
            r.check(False, r.pending)
            return r
        r.check(status == 200 and body.get('success'), 'Armada accepted the unattended start', f'{status} {body}')
        r.need(self.launcher.log, r'LAUNCH Dist: started pid', 'the launcher launched the distributor client', 60,
               lmark)
        r.need(launched, r'AUTHENTICATED role=distributor account=Dist', 'the launched distributor signed in', 60)
        r.need(launched, r'START_RUN reason=manual:admin', 'Armada started the run on it', 60)
        line = r.need(launched, r'RUN_ENDED', 'the unattended run ended', RUN_TIMEOUT)
        self.check_report(r, self.report_of(line), 'B', selected_1003=False)
        # Armada closes the client only when the launcher's status said it was not running (so it launched it).
        r.need(self.armada.log, r'Closing the distributor client \(Dist\) launched for run',
               'Armada closes the client it launched (its status check said not running)', 60)
        r.need(self.launcher.log, r'REQUEST close Dist from armada', 'Armada asked the launcher to close Dist', 90,
               lmark)
        r.need(self.launcher.log, r'CLOSE Dist: killed pid', 'the launcher closed the distributor client', 30, lmark)
        refused = self.launcher.log.find(r'REFUSED', lmark)
        r.check(not refused, 'the launcher refused nothing', refused[0] if refused else None)
        r.need(self.launcher.log, r'RESTOCK_MODE off', 'restock mode ended', 60, lmark)
        self.check_stored_run(r, 'manual:', 'B', before)
        return r

    def scenario_e(self):
        r = Result('E', 'two regions: an EU and an NA distributor serve one run in two sections')
        r.check(self.reset_workers(), 'workers reset to their initial counts')
        settings = {**SETTINGS, 'included': SETTINGS['included'] + [NA_CID],
                    'distributors': [
                        {'cid': DISTRIBUTOR['cid'], 'name': f"{DISTRIBUTOR['name']}@{DISTRIBUTOR['world']}",
                         'account': 'Dist'},
                        {'cid': DISTRIBUTOR_NA['cid'], 'name': f"{DISTRIBUTOR_NA['name']}@{DISTRIBUTOR_NA['world']}",
                         'account': 'DistNA'}],
                    'travel': {'NA': ['OCE'], 'EU': ['OCE'], 'JP': ['OCE'], 'OCE': []},
                    'meetingWorlds': {'NA': None, 'EU': None, 'OCE': 'Ravana', 'JP': None}}
        status, body = self.post('/restock/settings/import', settings)
        r.check(status == 200 and body.get('success'), 'settings with two distributors imported', f'{status} {body}')
        na = self.spawn('distributor-na', self.distributor_args('distributor-na', DISTRIBUTOR_NA, 'distributorNA'),
                        stdin=True)
        r.need(na.log, r'AUTHENTICATED role=distributor account=DistNA', 'the NA distributor signed in', 60)
        launched = LogFile(os.path.join(self.logs, 'distributor-launched.log'))
        lmark, dmark = self.launcher.log.mark(), launched.mark()
        alt_mark = self.workers['Alt'].log.mark()
        before = self.last_run_id()
        status, body = self.post('/restock/api/run', {'cids': [str(c) for c in SERVED_CIDS + (NA_CID,)]})
        r.check(status == 200 and body.get('success'), 'Armada started the run', f'{status} {body}')
        r.need(self.launcher.log, r'LAUNCH Dist: started pid', 'Armada launched the EU distributor for section 1',
               60, lmark)
        first = r.need(launched, r'START_RUN .*section=1/2 .*distributor=Dist Self@Moogle',
                       'section 1 ran on the EU distributor', 90, dmark)
        r.check(first is not None and str(NA_CID) not in first, 'section 1 did not include the NA alt', first)
        r.need(launched, r'RUN_ENDED', 'section 1 ended', RUN_TIMEOUT, dmark)
        second = r.need(na.log, r'START_RUN .*section=2/2 last=True .*distributor=Dist Na@Gilgamesh',
                        'section 2 ran on the NA distributor', 60)
        r.check(second is not None and re.search(rf'cids=\[{NA_CID}\]', second) is not None,
                'section 2 served only the NA alt', second)
        r.need(na.log, r'ACTION travel Ravana', 'the NA distributor went to the OCE meeting world for the supplier',
               RUN_TIMEOUT)
        r.need(self.workers['Alt'].log, r'ORDER meet .* world Ravana', 'the EU supplier met it on Ravana',
               RUN_TIMEOUT, alt_mark)
        r.need(na.log, r'ACTION travel Gilgamesh', 'the NA distributor served the NA alt on its home world',
               RUN_TIMEOUT)
        r.need(na.log, r'RUN_ENDED', 'section 2 ended', RUN_TIMEOUT)
        run = self.check_stored_run(r, 'manual:', 'E', before)
        if run is not None:
            report = run['report']
            outcomes = {o['cid']: o for o in report.get('outcomes', [])}
            for cid in SERVED_CIDS + (NA_CID,):
                o = outcomes.get(cid)
                r.check(o is not None and o.get('skipReason') is None and o['tanksAfter'] >= TARGET_TANKS
                        and o['kitsAfter'] >= TARGET_KITS, f'E: {cid} restocked to target', json.dumps(o))
            sections = report.get('sections') or []
            r.check([s.get('account') for s in sections] == ['Dist', 'DistNA'],
                    'E: one combined report with both sections', json.dumps(sections))
        r.need(self.launcher.log, r'CLOSE Dist: killed pid', 'Armada closed the EU distributor it launched', 90,
               lmark)
        r.need(self.launcher.log, r'RESTOCK_MODE off', 'restock mode ended', 60, lmark)
        offs = self.launcher.log.find(r'RESTOCK_MODE off', lmark)
        r.check(len(offs) == 1, 'restock mode ended once', f'{len(offs)} RESTOCK_MODE off lines')
        return r


def main():
    parser = argparse.ArgumentParser(description='Quartermaster end-to-end test')
    parser.add_argument('--scratch', default=os.path.join(tempfile.gettempdir(), 'quartermaster-e2e'))
    # The Quartermaster plugin repo (its folder keeps the plugin's old name, AutoRestock); --autorestock is the old
    # spelling of this option.
    parser.add_argument('--quartermaster', '--autorestock', dest='quartermaster',
                        default=r'C:\Users\Asuna\RiderProjects\AutoRestock')
    parser.add_argument('--harbormaster', default=r'C:\Users\Asuna\PycharmProjects\Harbormaster')
    parser.add_argument('--no-build', action='store_true')
    args = parser.parse_args()

    h = Harness(args)
    say(f'run folder {h.dir}')
    results = []
    try:
        if not args.no_build:
            h.build()
        h.setup_db()
        h.start_armada()
        h.login()
        h.start_clients()
        setup = h.setup_scenario()
        results.append(setup)
        if setup.status == 'PASS':
            for scenario in (h.scenario_a, h.scenario_c, h.scenario_b, h.scenario_d, h.scenario_e):
                say(f'--- {scenario.__name__} ---')
                try:
                    results.append(scenario())
                except Exception as e:
                    failed = Result(scenario.__name__[-1].upper(), scenario.__name__)
                    failed.check(False, f'harness error: {type(e).__name__}: {e}')
                    results.append(failed)
            results.append(h.health())
    finally:
        h.kill_all()

    print()
    print('=' * 78)
    summary = []
    for r in results:
        print(f'{r.status:7} {r.name}: {r.title}')
        for line in r.evidence:
            print(f'    + {line}')
        for line in r.problems:
            print(f'    - {line}')
        summary.append({'scenario': r.name, 'title': r.title, 'status': r.status, 'evidence': r.evidence,
                        'problems': r.problems})
    print('=' * 78)
    print(f'logs: {h.logs}')
    with open(os.path.join(h.dir, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=2)
    return 0 if all(r.status == 'PASS' for r in results) else 1


if __name__ == '__main__':
    sys.exit(main())
