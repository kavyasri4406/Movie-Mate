"""MovieMate on Vercel: every /api/... request comes here (see vercel.json) and is answered by the same
code as server.py. Vercel serves index.html, sw.js and the icons itself.

Accounts need DATABASE_URL (a Neon connection string) in the Vercel project's settings: Vercel keeps
no files between requests, so without it accounts last only until the function restarts.
"""
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

_ready = False


class handler(server.Handler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=server.ROOT, **kwargs)

    def parse_request(self):
        ok = super().parse_request()
        # vercel.json rewrites /api/<name> to /api/index?__p=<name>; put the original path back
        if ok and self.path.startswith('/api/index'):
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
            name = next((v for k, v in q if k == '__p'), '')
            rest = urllib.parse.urlencode([(k, v) for k, v in q if k != '__p'])
            self.path = '/api/' + name + ('?' + rest if rest else '')
        return ok

    def api(self, method, name):
        global _ready
        if not _ready and name not in ('cine', 'yt', 'img'):   # those three need no database
            server.init()
            _ready = True
        return super().api(method, name)
