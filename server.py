#!/usr/bin/env python3
"""MovieMate server: serves the app and stores each account's movies.

Run:  python3 server.py [port]      (default: $PORT, else 8766)
Accounts live in movieshelf.db (SQLite) inside $DATA_DIR (default: ./data),
or, when DATABASE_URL is set to a Neon Postgres connection string, in that database instead.
On a host, use DATABASE_URL or point DATA_DIR at a persistent disk, or every restart loses all accounts.
Set TRUST_PROXY=1 when running behind the host's HTTPS proxy, so login limits see real visitor addresses.
Movie data comes from Cinemeta (free, no key). The browser calls it directly; /api/cine relays it
for browsers or networks that cannot reach it.
Needs only the Python standard library.
"""
import functools, hashlib, hmac, http.client, json, os, re, secrets, socket, sqlite3, ssl, sys, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

ROOT = os.path.dirname(os.path.abspath(__file__))
# On Vercel only /tmp is writable (and it is wiped often), so set DATABASE_URL there.
DB = os.path.join(os.environ.get('DATA_DIR') or ('/tmp' if os.environ.get('VERCEL') else os.path.join(ROOT, 'data')), 'movieshelf.db')
TRUST_PROXY = os.environ.get('TRUST_PROXY') == '1'
MAX_BODY = 8 * 1024 * 1024
SESSION_DAYS = 30
PBKDF2_ROUNDS = 200_000
USERNAME = re.compile(r'^[a-z0-9_.+@-]{3,80}$')   # a plain name or an email address
IMG_URL = re.compile(r'^https://images\.metahub\.space/(poster|background|logo)/(small|medium|large)/tt\d{5,10}/img$')
CINE_PATH = re.compile(r'^(catalog|meta)/(movie|series)/(?!.*\.\.)[A-Za-z0-9_=%.:+/\-]{1,200}\.json$')
CINE_CACHE = {}                      # path -> (time, body)
IMG_CACHE = {}
YT_CACHE = {}
FAILS = {}                           # (ip, username) -> recent failed login times


def load_env_file(path=os.path.join(ROOT, '.env')):
    """Read KEY=value lines from a .env file without overriding real environment variables."""
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    os.environ.setdefault(k.strip().removeprefix('export ').strip(), v.strip().strip('"').strip("'"))
    except OSError:
        pass


load_env_file(os.path.join(ROOT, '.env.local'))
load_env_file()
DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()


class Duplicate(Exception):
    """A row with that unique value already exists."""


class NeonResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class NeonConn:
    """Neon Postgres over its HTTPS SQL endpoint, so the server still needs no database driver.
    Mirrors the few sqlite3 calls the handler makes: execute(...).fetchone(), `with con:` and close()."""
    endpoint = None

    def __init__(self, url):
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    # one kept-open HTTPS connection per thread: a new TLS handshake for every query made logins slow
    _local = threading.local()
    _ctx = ssl.create_default_context()

    def _post(self, endpoint, body):
        u = urllib.parse.urlsplit(endpoint)
        headers = {'Content-Type': 'application/json', 'Neon-Connection-String': self.url,
                   'Neon-Raw-Text-Output': 'true', 'Neon-Array-Mode': 'true'}
        conns = NeonConn._local.__dict__.setdefault('conns', {})
        for attempt in (0, 1):
            conn = conns.get(u.netloc)
            if conn is None:
                conn = conns[u.netloc] = http.client.HTTPSConnection(u.netloc, timeout=25, context=NeonConn._ctx)
            try:
                conn.request('POST', u.path or '/sql', body, headers)
                r = conn.getresponse()
                data = r.read()
            except (http.client.HTTPException, OSError) as e:
                conn.close()
                conns.pop(u.netloc, None)
                if attempt:                      # a kept-open connection can go stale; retry once on a fresh one
                    raise OSError(str(e))
                continue
            if r.status >= 400:
                try:
                    err = json.loads(data or b'{}')
                except ValueError:
                    err = {}
                if err.get('code') == '23505':
                    raise Duplicate(err.get('message', 'duplicate'))
                raise RuntimeError(f"database error {r.status}: {err.get('message', r.reason)}")
            return json.loads(data)

    def batch(self, statements):
        body = json.dumps({'queries': [{'query': q, 'params': []} for q in statements]}).encode()
        host = urllib.parse.urlparse(self.url).hostname or ''
        ep = NeonConn.endpoint or os.environ.get('NEON_HTTP_ENDPOINT') or 'https://' + re.sub(r'^[^.]+\.', 'api.', host) + '/sql'
        try:
            self._post(ep, body)
            NeonConn.endpoint = ep
        except OSError:
            for q in statements:                 # fall back to one at a time (this also finds the right endpoint)
                self.execute(q)

    def execute(self, sql, params=()):
        n = iter(range(1, 1000))
        query = re.sub(r'\?', lambda m: f'${next(n)}', sql)
        enc = lambda v: None if v is None else ('\\x' + bytes(v).hex()) if isinstance(v, (bytes, bytearray, memoryview)) else str(v)
        body = json.dumps({'query': query, 'params': [enc(v) for v in params]}).encode()
        host = urllib.parse.urlparse(self.url).hostname or ''
        tries = [NeonConn.endpoint] if NeonConn.endpoint else [
            os.environ.get('NEON_HTTP_ENDPOINT') or 'https://' + re.sub(r'^[^.]+\.', 'api.', host) + '/sql',
            'https://' + host + '/sql']
        last = None
        for ep in tries:
            try:
                res = self._post(ep, body)
                NeonConn.endpoint = ep
                return NeonResult(res.get('rows') or [])
            except (Duplicate, RuntimeError):
                raise
            except OSError as e:
                last = e
        raise RuntimeError(f'could not reach the database: {last}')


def blob(v):
    """Bytes from either backend (Neon sends bytea as \\x-prefixed hex text)."""
    if isinstance(v, str):
        return bytes.fromhex(v[2:]) if v.startswith('\\x') else v.encode()
    return bytes(v)


def db():
    if DATABASE_URL:
        return NeonConn(DATABASE_URL)
    con = sqlite3.connect(DB, timeout=10)
    con.execute('PRAGMA foreign_keys=ON')
    return con


# Table names start with "m_" so the app can share a Neon database with Book Shelf without touching its tables.
def init():
    if DATABASE_URL:
        NeonConn(DATABASE_URL).batch([
                     'CREATE TABLE IF NOT EXISTS m_users(id BIGSERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL, '
                     'salt BYTEA NOT NULL, hash BYTEA NOT NULL, created DOUBLE PRECISION NOT NULL)',
                     'CREATE TABLE IF NOT EXISTS m_sessions(token_hash TEXT PRIMARY KEY, '
                     'user_id BIGINT NOT NULL REFERENCES m_users(id) ON DELETE CASCADE, expires DOUBLE PRECISION NOT NULL)',
                     'CREATE TABLE IF NOT EXISTS m_libraries(user_id BIGINT PRIMARY KEY REFERENCES m_users(id) ON DELETE CASCADE, '
                     'data TEXT NOT NULL, updated DOUBLE PRECISION NOT NULL)',
                     'CREATE TABLE IF NOT EXISTS m_shares(id TEXT PRIMARY KEY, '
                     'user_id BIGINT UNIQUE NOT NULL REFERENCES m_users(id) ON DELETE CASCADE, created DOUBLE PRECISION NOT NULL)'])
        return
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    with db() as con:
        con.executescript('''
            CREATE TABLE IF NOT EXISTS m_users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
                salt BLOB NOT NULL, hash BLOB NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS m_sessions(token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES m_users(id) ON DELETE CASCADE, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS m_libraries(user_id INTEGER PRIMARY KEY REFERENCES m_users(id) ON DELETE CASCADE,
                data TEXT NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS m_shares(id TEXT PRIMARY KEY,
                user_id INTEGER UNIQUE NOT NULL REFERENCES m_users(id) ON DELETE CASCADE, created REAL NOT NULL);
        ''')


def pw_hash(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt, PBKDF2_ROUNDS)


def lan_ip():
    """This computer's address on the local network, for share links (a UDP connect sends nothing)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('10.255.255.255', 1))
            return s.getsockname()[0]
    except OSError:
        return None


MOVIE_FIELDS = ('id', 'imdb', 'trailer', 'trailers', 'type', 'title', 'year', 'poster', 'director', 'cast', 'runtime', 'genres',
                'status', 'liked', 'rating', 'review', 'watched', 'watches', 'lang', 'feels')


def public_view(data):
    """What a shared page shows: movies, ratings, likes and reviews. Never notes or the watch log."""
    movies = [{k: m[k] for k in MOVIE_FIELDS if k in m} for m in data.get('movies', []) if isinstance(m, dict)]
    lists = [{'id': l.get('id'), 'name': l.get('name'), 'movies': l.get('movies')} for l in data.get('lists') or []
             if isinstance(l, dict)]
    return {'movies': movies, 'lists': lists}


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def cinemeta(path):
    """Fetch one Cinemeta file (cached for an hour). Returns (status, bytes)."""
    hit = CINE_CACHE.get(path)
    if hit and hit[0] > time.time() - 3600:
        return 200, hit[1]
    req = urllib.request.Request('https://v3-cinemeta.strem.io/' + path, headers={'User-Agent': 'MovieMate/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        return e.code, b'{}'
    except Exception:
        return 502, json.dumps({'error': 'The movie database did not answer'}).encode()
    if len(CINE_CACHE) > 2000:
        CINE_CACHE.clear()
    CINE_CACHE[path] = (time.time(), body)
    return 200, body


def poster(url):
    """Fetch one poster image for the share card (cached). Returns (status, bytes, content type)."""
    hit = IMG_CACHE.get(url)
    if hit and hit[0] > time.time() - 86400:
        return 200, hit[1], hit[2]
    req = urllib.request.Request(url, headers={'User-Agent': 'MovieMate/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            ctype = r.headers.get('Content-Type', '')
            body = r.read(5_000_001)
    except urllib.error.HTTPError as e:
        return e.code, b'', 'text/plain'
    except Exception:
        return 502, b'', 'text/plain'
    if not ctype.startswith('image/') or len(body) > 5_000_000:
        return 502, b'', 'text/plain'
    if len(IMG_CACHE) > 300:
        IMG_CACHE.clear()
    IMG_CACHE[url] = (time.time(), body, ctype)
    return 200, body, ctype


def yt_trailers(q):
    """Search YouTube for a trailer when Cinemeta's trailer links don't play.
    Returns short videos (10 minutes or less), trailers and teasers first, as JSON bytes."""
    hit = YT_CACHE.get(q)
    if hit and hit[0] > time.time() - 86400:
        return 200, hit[1]
    req = urllib.request.Request('https://www.youtube.com/results?hl=en&search_query=' + urllib.parse.quote(q),
                                 headers={'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36',
                                          'Accept-Language': 'en'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            html = r.read(4_000_000).decode('utf-8', 'replace')
        m = re.search(r'var ytInitialData = (\{.*?\});</script>', html)
        data = json.loads(m.group(1)) if m else {}
    except Exception:
        return 502, b'[]'
    found = []

    def walk(o):
        if isinstance(o, dict):
            v = o.get('videoRenderer')
            if isinstance(v, dict) and v.get('videoId'):
                title = ''.join(x.get('text', '') for x in (v.get('title') or {}).get('runs', []))
                length = (v.get('lengthText') or {}).get('simpleText', '')
                parts = [int(x) for x in length.split(':') if x.isdigit()]
                secs = sum(n * 60 ** i for i, n in enumerate(reversed(parts))) if parts else 0
                if 0 < secs <= 600:
                    found.append({'id': v['videoId'], 'title': title[:150], 'secs': secs})
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    walk(data)
    found.sort(key=lambda v: 0 if re.search(r'trailer|teaser', v['title'], re.I) else 1)
    body = json.dumps(found[:6]).encode()
    if len(YT_CACHE) > 500:
        YT_CACHE.clear()
    YT_CACHE[q] = (time.time(), body)
    return 200, body


class Handler(SimpleHTTPRequestHandler):
    server_version = 'MovieMate/1.0'
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, '.webmanifest': 'application/manifest+json', '.js': 'text/javascript'}

    def end_headers(self):
        if self.path.split('?')[0].endswith(('.html', '.js', '.webmanifest', '/')):
            self.send_header('Cache-Control', 'no-cache')
        super().end_headers()

    def send_json(self, code, obj):
        self.send_bytes(code, json.dumps(obj).encode())

    def send_bytes(self, code, body, cache='no-store', ctype='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', cache)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get('Content-Length') or 0)
        if n > MAX_BODY:
            raise ValueError('too large')
        obj = json.loads(self.rfile.read(n) or b'{}')
        if not isinstance(obj, dict):
            raise ValueError('bad body')
        return obj

    def user_id(self, con):
        auth = self.headers.get('Authorization') or ''
        if not auth.startswith('Bearer '):
            return None
        row = con.execute('SELECT user_id FROM m_sessions WHERE token_hash=? AND expires>?',
                          (token_hash(auth[7:]), time.time())).fetchone()
        return int(row[0]) if row else None

    def new_session(self, con, uid):
        token = secrets.token_urlsafe(32)
        con.execute('DELETE FROM m_sessions WHERE expires<?', (time.time(),))
        con.execute('INSERT INTO m_sessions VALUES(?,?,?)', (token_hash(token), uid, time.time() + SESSION_DAYS * 86400))
        return token

    def do_GET(self):
        path = self.path.split('?')[0]
        if path.startswith('/api/'):
            return self.api('GET', path[5:])
        if path.startswith('/data') or path.endswith(('.py', '.yaml', '.md')) or '/.' in path or path.startswith(('/Dockerfile', '/__pycache__')):
            return self.send_error(404)
        super().do_GET()

    def do_POST(self):
        self.route_write('POST')

    def do_PUT(self):
        self.route_write('PUT')

    def route_write(self, method):
        path = self.path.split('?')[0]
        if not path.startswith('/api/'):
            return self.send_error(404)
        self.api(method, path[5:])

    def api(self, method, name):
        if (method, name) == ('GET', 'cine'):        # no database needed
            p = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get('p', [''])[0]
            if not CINE_PATH.match(p):
                return self.send_json(400, {'error': 'Bad movie request'})
            code, body = cinemeta(p)
            return self.send_bytes(code, body, 'public, max-age=3600' if code == 200 else 'no-store')
        if (method, name) == ('GET', 'yt'):          # trailer search when Cinemeta's links don't play
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get('q', [''])[0].strip()
            if not 2 <= len(q) <= 120:
                return self.send_json(400, {'error': 'Bad search'})
            code, body = yt_trailers(q)
            return self.send_bytes(code, body, 'public, max-age=86400' if code == 200 else 'no-store')
        if (method, name) == ('GET', 'img'):         # posters for the share card
            u = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get('u', [''])[0]
            if not IMG_URL.match(u):
                return self.send_json(400, {'error': 'Bad image request'})
            code, body, ctype = poster(u)
            return self.send_bytes(code, body, 'public, max-age=86400' if code == 200 else 'no-store', ctype)
        try:
            body = self.read_json() if method != 'GET' else {}
        except ValueError as e:
            return self.send_json(413 if str(e) == 'too large' else 400, {'error': 'That request could not be read'})
        con = db()
        try:
            with con:
                if (method, name) in (('POST', 'signup'), ('POST', 'login')):
                    return self.sign(con, name, body)
                if method == 'GET' and name.startswith('shared/'):
                    row = con.execute('SELECT u.username, l.data FROM m_shares s JOIN m_users u ON u.id=s.user_id '
                                      'LEFT JOIN m_libraries l ON l.user_id=s.user_id WHERE s.id=?', (name[7:],)).fetchone()
                    if not row:
                        return self.send_json(404, {'error': 'This page is not shared any more'})
                    data = json.loads(row[1]) if row[1] else {}
                    return self.send_json(200, {'name': (data.get('name') or row[0].split('@')[0])[:30],   # never show the email
                                                'data': public_view(data)})
                uid = self.user_id(con)
                if uid is None:
                    return self.send_json(401, {'error': 'Please log in again'})
                if (method, name) == ('GET', 'data'):
                    row = con.execute('SELECT data FROM m_libraries WHERE user_id=?', (uid,)).fetchone()
                    return self.send_json(200, {'data': json.loads(row[0]) if row else None})
                if (method, name) == ('PUT', 'data'):
                    if not isinstance(body.get('data'), dict):
                        return self.send_json(400, {'error': 'No movies in that request'})
                    con.execute('INSERT INTO m_libraries VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data, updated=excluded.updated',
                                (uid, json.dumps(body['data']), time.time()))
                    return self.send_json(200, {'ok': True})
                if (method, name) == ('POST', 'share'):
                    row = con.execute('SELECT id FROM m_shares WHERE user_id=?', (uid,)).fetchone()
                    sid = row[0] if row else secrets.token_urlsafe(9)
                    if not row:
                        con.execute('INSERT INTO m_shares VALUES(?,?,?)', (sid, uid, time.time()))
                    return self.send_json(200, {'id': sid, 'lan': lan_ip()})
                if (method, name) == ('POST', 'unshare'):
                    con.execute('DELETE FROM m_shares WHERE user_id=?', (uid,))
                    return self.send_json(200, {'ok': True})
                if (method, name) == ('POST', 'logout'):
                    con.execute('DELETE FROM m_sessions WHERE token_hash=?', (token_hash(self.headers['Authorization'][7:]),))
                    return self.send_json(200, {'ok': True})
                return self.send_json(404, {'error': 'Unknown request'})
        finally:
            con.close()

    def sign(self, con, mode, body):
        username = str(body.get('username') or '').strip().lower()
        password = str(body.get('password') or '')
        if not USERNAME.match(username):
            return self.send_json(400, {'error': 'Use an email address, or a username of 3 or more letters and digits (no spaces)'})
        if not 6 <= len(password) <= 200:
            return self.send_json(400, {'error': 'Password must be at least 6 characters'})
        if mode == 'signup':
            salt = secrets.token_bytes(16)
            try:
                uid = int(con.execute('INSERT INTO m_users(username,salt,hash,created) VALUES(?,?,?,?) RETURNING id',
                                      (username, salt, pw_hash(password, salt), time.time())).fetchone()[0])
            except (sqlite3.IntegrityError, Duplicate):
                return self.send_json(409, {'error': 'That username is taken'})
            return self.send_json(200, {'token': self.new_session(con, uid), 'username': username, 'data': None})
        ip = (self.headers.get('X-Forwarded-For') or '').split(',')[0].strip() if TRUST_PROXY else ''
        key = (ip or self.client_address[0], username)
        recent = [t for t in FAILS.get(key, []) if t > time.time() - 300]
        if len(recent) >= 8:
            return self.send_json(429, {'error': 'Too many attempts. Try again in a few minutes'})
        row = con.execute('SELECT id,salt,hash FROM m_users WHERE username=?', (username,)).fetchone()
        uid, salt, stored = (int(row[0]), blob(row[1]), blob(row[2])) if row else (None, b'\0' * 16, b'')
        if not hmac.compare_digest(pw_hash(password, salt), stored) or uid is None:
            FAILS[key] = recent + [time.time()]
            return self.send_json(401, {'error': 'Wrong username or password'})
        FAILS.pop(key, None)
        lib = con.execute('SELECT data FROM m_libraries WHERE user_id=?', (uid,)).fetchone()
        self.send_json(200, {'token': self.new_session(con, uid), 'username': username,
                             'data': json.loads(lib[0]) if lib else None})

    def log_message(self, fmt, *args):
        pass


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get('PORT') or 8766)
    try:
        init()
    except Exception as e:
        print(f'MovieMate could not open its database: {e}', file=sys.stderr, flush=True)
        sys.exit(1)
    where = 'Neon Postgres (DATABASE_URL)' if DATABASE_URL else os.path.dirname(DB)
    print(f'MovieMate running on port {port} (accounts in {where})', flush=True)
    ThreadingHTTPServer(('0.0.0.0', port), functools.partial(Handler, directory=ROOT)).serve_forever()
