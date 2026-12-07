#!/usr/bin/env python3
"""Loopback-only application containing synthetic browser acceptance flows."""
import argparse
import http.cookies
import http.server
import secrets
from urllib.parse import parse_qs, urlsplit


STYLE = """
:root { color-scheme: light; font: 16px/1.5 system-ui, sans-serif; color: #1c2840; background: #f0f4fa }
main { max-width: 55rem; margin: 3rem auto; padding: 0 1rem }
.content { display: grid; grid-template-columns: 2fr 1fr; gap: 1rem }
form, aside, article { padding: 1rem; background: white; border: 1px solid #c3cddc; border-radius: .5rem }
label, input, button, output, a { display: block; margin: .5rem 0 }
input { width: 100%; box-sizing: border-box; padding: .5rem }
button { cursor: pointer; padding: .4rem .7rem; color: white; background: #254575; border-radius: .3rem }
.mobile { display: none }
@media (max-width: 600px) { main { margin: 1rem auto } .content { grid-template-columns: 1fr } .desktop { display: none } .mobile { display: inline } }
"""

CHECKOUT = """
<h1>Fixture checkout</h1>
<div class="content"><form id="checkout"><label for="name">Order name</label>
<input id="name" name="name" required><button>Place order</button>
<output id="order-status">Ready to order</output></form>
<aside><h2>Delivery estimate</h2><output id="delivery-status">Loading delivery estimate</output>
<p class="desktop">Desktop layout</p><p class="mobile">Mobile layout</p>
<a href="/login">Synthetic sign-in</a></aside></div>
<script>
const output = document.querySelector('#order-status');
document.querySelector('#checkout').addEventListener('submit', (event) => {
  event.preventDefault();
  output.textContent = 'Order confirmed for ' + document.querySelector('#name').value;
});
fetch('/api/delivery-estimate').then((response) => {
  if (!response.ok) {
    document.querySelector('#delivery-status').textContent = 'Delivery estimate unavailable';
    console.error('Fixture delivery estimate failed');
  }
});
</script>
"""

STORAGE = """
function markerDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open('pandora-fixture', 1);
    request.onupgradeneeded = () => request.result.createObjectStore('markers');
    request.onerror = () => reject(request.error);
    request.onsuccess = () => resolve(request.result);
  });
}
async function marker(write) {
  const database = await markerDatabase();
  try {
    return await new Promise((resolve, reject) => {
      const transaction = database.transaction('markers', write ? 'readwrite' : 'readonly');
      const store = transaction.objectStore('markers');
      const request = write ? store.put('durable', 'login') : store.get('login');
      transaction.oncomplete = () => resolve(request.result);
      transaction.onerror = () => reject(transaction.error);
      transaction.onabort = () => reject(transaction.error);
    });
  } finally {
    database.close();
  }
}
"""

LOGIN = """
<h1>Synthetic sign-in</h1>
<form id="login" autocomplete="off"><label for="account">Account</label>
<input id="account" name="account" required><label for="passphrase">Passphrase</label>
<input id="passphrase" name="passphrase" type="password" required><button>Sign in</button>
<output id="login-status">Use the synthetic fixture inputs</output></form>
<script>
""" + STORAGE + """
const login = document.querySelector('#login');
login.addEventListener('submit', async (event) => {
  event.preventDefault();
  const status = document.querySelector('#login-status');
  try {
    const response = await fetch('/login', { method: 'POST', body: new URLSearchParams(new FormData(login)) });
    if (!response.ok) { status.textContent = 'Fixture inputs rejected'; return; }
    localStorage.setItem('pandora-fixture-login', 'durable');
    await marker(true);
    window.location.assign('/account');
  } catch (error) {
    status.textContent = 'Fixture storage failed';
    console.error(error);
  }
});
</script>
"""

ACCOUNT = """
<h1>Fixture account signed in</h1>
<article><p>Cookie authentication confirmed</p>
<p id="local-status">Local storage pending</p><p id="database-status">IndexedDB pending</p></article>
<script>
""" + STORAGE + """
const local = localStorage.getItem('pandora-fixture-login') === 'durable';
document.querySelector('#local-status').textContent = local ? 'Local storage confirmed' : 'Local storage missing';
marker(false).then((value) => {
  document.querySelector('#database-status').textContent = value === 'durable' ? 'IndexedDB confirmed' : 'IndexedDB missing';
}).catch(() => { document.querySelector('#database-status').textContent = 'IndexedDB failed'; });
</script>
"""


def page(title, body):
    return (f'<!doctype html><html lang="en"><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{title}</title><style>{STYLE}</style><main>{body}</main></html>')


class Fixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, body, mime='text/html; charset=utf-8', cookie=None):
        payload = body.encode()
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ('/', '/checkout'):
            self.reply(200, page('Fixture checkout', CHECKOUT))
        elif path == '/login':
            self.reply(200, page('Synthetic sign-in', LOGIN))
        elif path == '/account':
            cookies = http.cookies.SimpleCookie(self.headers.get('Cookie', ''))
            session = cookies.get('fixture_session')
            if session and secrets.compare_digest(session.value, self.server.fixture_session):
                self.reply(200, page('Fixture account', ACCOUNT))
            else:
                self.reply(200, page('Fixture sign-in required', '<h1>Sign in required</h1><a href="/login">Synthetic sign-in</a>'))
        elif path == '/api/delivery-estimate':
            self.reply(503, '{"error":"fixture_delivery_unavailable"}', 'application/json')
        else:
            self.reply(404, 'Fixture path not found', 'text/plain')

    def do_POST(self):
        if urlsplit(self.path).path != '/login':
            self.reply(404, 'Fixture path not found', 'text/plain')
            return
        length = self.headers.get('Content-Length', '')
        if not length.isdecimal() or not 0 < int(length) <= 1024:
            self.reply(400, 'Invalid fixture form', 'text/plain')
            return
        data = parse_qs(self.rfile.read(int(length)).decode(errors='replace'))
        if data != {'account': ['fixture'], 'passphrase': ['test-only']}:
            self.reply(401, 'Fixture inputs rejected', 'text/plain')
            return
        cookie = f'fixture_session={self.server.fixture_session}; Max-Age=86400; HttpOnly; SameSite=Strict; Path=/'
        self.reply(200, 'Fixture inputs accepted', 'text/plain', cookie)


def create_server(port=0):
    server = http.server.ThreadingHTTPServer(('127.0.0.1', port), Fixture)
    server.fixture_session = secrets.token_urlsafe(24)
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=0)
    args = parser.parse_args()
    with create_server(args.port) as server:
        print(f'http://127.0.0.1:{server.server_port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
