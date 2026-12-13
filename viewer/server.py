"""Small web server of the run viewer. Start it with start.sh (see README.md).

Lists the solved runs on disk. A run is read the first time it is opened (extract.py, in a
separate process, one run at a time) and kept in cache/<run>/; after that it opens at once.
"""
import argparse
import gzip
import json
import os
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

import common as C

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = None                       # set when the server is reachable from other machines
JOBS = {}                          # run -> {'state': 'queued'|'running'|'error', 'since': t, 'log': text}
QUEUE = queue.Queue()
LOCK = threading.Lock()
RUNS = {'time': 0.0, 'data': None}


def worker():
    while True:
        run = QUEUE.get()
        with LOCK:
            JOBS[run] = {'state': 'running', 'since': time.time()}
        os.makedirs(C.cache_dir(run), exist_ok=True)
        log = os.path.join(C.cache_dir(run), 'extract.log')
        with open(log, 'w') as f:
            code = subprocess.run(['nice', '-n', '10', sys.executable, os.path.join(HERE, 'extract.py'), run],
                                  stdout=f, stderr=subprocess.STDOUT, cwd=HERE).returncode
        with LOCK:
            if code == 0 and C.cached_summary(run) is not None:
                JOBS.pop(run, None)
            else:
                tail = ''.join(open(log, errors='replace').readlines()[-15:])
                JOBS[run] = {'state': 'error', 'since': time.time(), 'log': tail}
        RUNS['time'] = 0.0


def run_list():
    if RUNS['data'] is None or time.time() - RUNS['time'] > 30:
        RUNS['data'], RUNS['time'] = C.run_list(), time.time()
    return RUNS['data']


def summary(run, retry):
    s = C.cached_summary(run)
    if s is not None:
        return s
    with LOCK:
        job = JOBS.get(run)
        if job is None or (job['state'] == 'error' and retry):
            JOBS[run] = job = {'state': 'queued', 'since': time.time()}
            QUEUE.put(run)
        waiting = [r for r, j in JOBS.items() if j['state'] in ('queued', 'running')]
    out = {'status': job['state'], 'seconds': int(time.time() - job['since']), 'waiting': waiting}
    if job['state'] == 'error':
        out['log'] = job.get('log', '')
    return out


def hourly(run, year, bus):
    s = C.cached_summary(run)
    if s is None:
        return {'status': 'not read'}
    z = np.load(os.path.join(C.cache_dir(run), f'hourly_{int(year)}.npz'))
    data, names = z['data'], [b['name'] for b in s['buses']]
    block = data.sum(axis=0) if bus == '' else data[names.index(bus)]
    series = {}
    for i, name in enumerate(s['series']):
        v = block[i]
        if name == 'net_import' and bus == '':           # national: imports and exports cancel, losses remain
            name, v = 'grid_losses', -v
        if np.abs(v).max() >= 0.5:                       # series that are zero all year are left out
            series[name] = np.round(v.astype(float), 1).tolist()
    return {'time': z['time'].tolist(), 'series': series}


def flow(run, year, a, b):
    """Hourly flow of one corridor per direction and the limit of each direction [MW]."""
    s = C.cached_summary(run)
    if s is None:
        return {'status': 'not read'}
    pairs = [(c['a'], c['b']) for c in s['year'][str(int(year))]['grid_use']]
    z = np.load(os.path.join(C.cache_dir(run), f'flows_{int(year)}.npz'))
    block = z['data'][pairs.index((a, b))]
    names = ['ab', 'ba', 'cap_ab', 'cap_ba']
    return {'time': z['time'].tolist(),
            'series': {k: np.round(block[i].astype(float), 1).tolist() for i, k in enumerate(names)}}


def regions():
    path = os.path.join(C.CACHE, 'regions.json')
    if not os.path.exists(path):
        subprocess.run([sys.executable, os.path.join(HERE, 'extract.py'), '--regions'], cwd=HERE,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with open(path) as f:
        return json.load(f)


def plotly_js():
    import plotly
    return os.path.join(os.path.dirname(plotly.__file__), 'package_data', 'plotly.min.js')


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def send(self, body, ctype, status=200, cache=False, cookie=None):
        if isinstance(body, str):
            body = body.encode()
        if 'gzip' in self.headers.get('Accept-Encoding', '') and len(body) > 2000:
            body = gzip.compress(body, compresslevel=5)
            encoded = True
        else:
            encoded = False
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'max-age=86400' if cache else 'no-store')
        if encoded:
            self.send_header('Content-Encoding', 'gzip')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, q):
        if TOKEN is None:
            return True
        return q.get('t', [''])[0] == TOKEN or f'viewer_token={TOKEN}' in self.headers.get('Cookie', '')

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        arg = lambda k: q.get(k, [''])[0]
        try:
            if not self.allowed(q):
                return self.send('Open the address printed by start.sh (it carries the access key).', 'text/plain', 403)
            cookie = f'viewer_token={TOKEN}; Path=/; SameSite=Strict' if TOKEN else None
            if url.path in ('/', '/index.html'):
                with open(os.path.join(HERE, 'index.html'), 'rb') as f:
                    return self.send(f.read(), 'text/html; charset=utf-8', cookie=cookie)
            if url.path == '/plotly.min.js':
                with open(plotly_js(), 'rb') as f:
                    return self.send(f.read(), 'application/javascript', cache=True)
            if url.path == '/api/runs':
                return self.json({'runs': run_list(), 'colours': C.colours(), 'other_colour': C.OTHER_COLOUR,
                                  'results': C.RESULTS})
            if url.path == '/api/regions':
                return self.json(regions())
            run = arg('run')
            if run not in C.runs_on_disk():
                return self.json({'status': 'error', 'log': f'run {run!r} is not on disk'}, 404)
            if url.path == '/api/summary':
                return self.json(summary(run, arg('retry') == '1'))
            if url.path == '/api/hourly':
                return self.json(hourly(run, arg('year'), arg('bus')))
            if url.path == '/api/flow':
                return self.json(flow(run, arg('year'), arg('a'), arg('b')))
            self.send('not found', 'text/plain', 404)
        except BrokenPipeError:
            pass
        except Exception as e:                                # shown in the page instead of a silent failure
            self.json({'status': 'error', 'log': f'{type(e).__name__}: {e}'}, 500)

    def json(self, obj, status=200):
        self.send(json.dumps(obj, allow_nan=False, default=str), 'application/json', status)


def free_port(host, first):
    for port in range(first, first + 50):
        with socket.socket() as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    sys.exit('no free port found')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--port', type=int, default=8050)
    ap.add_argument('--public', action='store_true',
                    help='reachable from other machines of the cluster (needed on a compute node); protected by a key')
    a = ap.parse_args()
    host = '0.0.0.0' if a.public else '127.0.0.1'
    port = free_port(host, a.port)
    threading.Thread(target=worker, daemon=True).start()
    name = socket.gethostname()
    if a.public:
        TOKEN = secrets.token_urlsafe(12)
        print(f'\nRun viewer on {name}, port {port}.\n'
              f'1. VS Code panel "Ports" -> "Forward a Port" -> enter  {name}:{port}\n'
              f'2. Ctrl+Shift+P -> "Simple Browser: Show" -> enter  http://localhost:{port}/?t={TOKEN}\n', flush=True)
    else:
        print(f'\nRun viewer: http://localhost:{port}/\n'
              f'Open inside VS Code: Ctrl+Shift+P -> "Simple Browser: Show" -> enter the address.\n'
              f'(If the page stays empty: panel "Ports" -> "Forward a Port" -> {port}.)\n', flush=True)
    print('Stop with Ctrl+C.', flush=True)
    try:
        ThreadingHTTPServer((host, port), Handler).serve_forever()
    except KeyboardInterrupt:
        print('\nstopped')
