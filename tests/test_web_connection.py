"""How the browser client holds its relay connection: the token it takes from a link, and
the socket it keeps open.

A `?token=` link sets the relay token. The address bar is browser history, a shared screenshot
or link, and a referrer, so the token must leave it once stored, and nothing else in it may go
with it: the push link's `?pane=` is read from the same address later (test_web_push_link.py).

A dropped socket is retried soon at first, so a phone waking from sleep is back at once, and
less often while the relay stays away, up to a cap. One socket and one pending retry at most.

The page's code runs under node with the page globals it touches stubbed out. Skipped, not
failed, when node is missing; `nix develop` provides it.
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PAGE = (REPO / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _function(name):
    return re.search(rf"^function {name}\(\) \{{.*?^\}}", PAGE, re.S | re.M).group(0)


def _between(start, end):
    begin = PAGE.index(start)
    return PAGE[begin:PAGE.index(end, begin)]


STUBS = """
// node has its own read-only `navigator`, so the stubs replace the globals outright.
const stub = (name, value) => Object.defineProperty(globalThis, name, {value, writable: true, configurable: true});
stub('location', {href: %(start)s});
stub('history', {
  state: {kept: true}, replaced: [], states: [], fail: false,
  replaceState(state, title, url) {
    if (this.fail) throw new Error('SecurityError');
    this.states.push(state); this.replaced.push(url);
    location.href = new URL(url, location.href).href;
  },
});
const store = %(store)s;
stub('localStorage', {
  getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
  setItem(k, v) { store[k] = String(v); },
  removeItem(k) { delete store[k]; },
});
"""

TOKEN_HARNESS = STUBS + """
%(prelude)s
%(take_token)s
takeTokenFromAddress();
const started = true;
console.log(JSON.stringify({store, href: location.href, replaced: history.replaced, states: history.states, started}));
"""


@unittest.skipIf(NODE is None, "node is not installed")
class TokenFromAddressTests(unittest.TestCase):
    def run_page(self, start, store=None, prelude=""):
        script = TOKEN_HARNESS % {
            "start": json.dumps(start), "store": json.dumps(store or {}),
            "prelude": prelude, "take_token": _function("takeTokenFromAddress"),
        }
        result = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_the_token_is_stored_and_leaves_the_address(self):
        page = self.run_page("https://relay.test/app/?token=s3cret")
        self.assertEqual(page["store"], {"herdr_relay_token": "s3cret"})
        self.assertEqual(page["href"], "https://relay.test/app/")

    def test_other_parameters_and_the_hash_stay(self):
        page = self.run_page("https://relay.test/app/?a=1&token=s3cret&b=2#frag")
        self.assertEqual(page["href"], "https://relay.test/app/?a=1&b=2#frag")
        self.assertEqual(page["replaced"], ["/app/?a=1&b=2#frag"])
        self.assertEqual(page["states"], [{"kept": True}])

    def test_an_address_without_a_token_is_left_alone(self):
        page = self.run_page("https://relay.test/?pane=w1-p2#top", store={"herdr_relay_token": "old"})
        self.assertEqual(page["replaced"], [])
        self.assertEqual(page["store"], {"herdr_relay_token": "old"})

    def test_an_empty_token_leaves_the_address_but_keeps_the_stored_one(self):
        page = self.run_page("https://relay.test/?token=&a=1", store={"herdr_relay_token": "old"})
        self.assertEqual(page["store"], {"herdr_relay_token": "old"})
        self.assertEqual(page["href"], "https://relay.test/?a=1")

    def test_a_refused_replace_state_does_not_stop_the_page(self):
        page = self.run_page("https://relay.test/?token=s3cret", prelude="history.fail = true;")
        self.assertTrue(page["started"])
        self.assertEqual(page["store"], {"herdr_relay_token": "s3cret"})

    def test_the_token_is_taken_before_the_page_reads_it_or_the_push_link(self):
        taken = PAGE.index("\ntakeTokenFromAddress();")
        self.assertLess(taken, PAGE.index("const savedToken = localStorage.getItem('herdr_relay_token')"))
        self.assertLess(taken, PAGE.index("let pendingPaneLink = paneLink(location.href);"))

    def test_only_that_function_reads_a_token_from_the_address(self):
        rest = PAGE.replace(_function("takeTokenFromAddress"), "")
        self.assertNotRegex(rest, r"""(get|has)\(['"]token['"]\)""")


PUSH_HARNESS = STUBS + """
const listeners = [];
stub('navigator', {serviceWorker: {addEventListener(type, fn) { if (type === 'message') listeners.push(fn); }}});
const views = {};
stub('document', {getElementById(id) { return views[id] || (views[id] = {style: {display: ''}}); }});
let agents = [], activePane = null, newSessionOpen = false;
const opened = [];
function openTerminal(paneId, hostId) { activePane = {pane_id: paneId, host_id: hostId}; opened.push([paneId, hostId]); }
function closeTerminal() { activePane = null; }
%(pane_key)s
%(take_token)s
takeTokenFromAddress();
%(section)s
agents = [{pane_id: 'w1-p2', host_id: 'box', host: 'box', status: 'blocked'}];
openPendingPane();
console.log(JSON.stringify({store, opened, href: location.href}));
"""


@unittest.skipIf(NODE is None, "node is not installed")
class TokenAndPushLinkTests(unittest.TestCase):
    def test_a_link_with_a_token_and_a_pane_stores_one_and_opens_the_other(self):
        script = PUSH_HARNESS % {
            "start": json.dumps("https://relay.test/?token=s3cret&pane=w1-p2&host_id=box#top"),
            "store": "{}",
            "pane_key": re.search(r"^function paneKey\(value\) \{.*?^\}", PAGE, re.S | re.M).group(0),
            "take_token": _function("takeTokenFromAddress"),
            "section": _between("// --- Push links ---", "// --- Web Push ---"),
        }
        result = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        page = json.loads(result.stdout)
        self.assertEqual(page["store"], {"herdr_relay_token": "s3cret"})
        self.assertEqual(page["opened"], [["w1-p2", "box"]])
        self.assertEqual(page["href"], "https://relay.test/#top")


CONNECTION_HARNESS = STUBS + """
// Timers run only when a step fires them; a socket closes asynchronously, as a browser's does.
const timers = [];
let nextTimer = 1;
stub('setTimeout', (fn, ms) => { const id = nextTimer++; timers.push({id, fn, ms}); return id; });
stub('clearTimeout', id => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); });
const sockets = [];
class FakeSocket {
  constructor(url) { this.url = url; this.readyState = 0; sockets.push(this); }
  close() {
    if (this.readyState >= 2) return;
    this.readyState = 2;
    queueMicrotask(() => { this.readyState = 3; if (this.onclose) this.onclose({}); });
  }
}
FakeSocket.CONNECTING = 0; FakeSocket.OPEN = 1; FakeSocket.CLOSING = 2; FakeSocket.CLOSED = 3;
stub('WebSocket', FakeSocket);
const pageListeners = {};
const listen = (type, fn) => (pageListeners[type] = pageListeners[type] || []).push(fn);
const views = {};
stub('document', {
  visibilityState: 'visible',
  addEventListener: listen,
  getElementById(id) { return views[id] || (views[id] = {style: {}, textContent: ''}); },
});
stub('window', {addEventListener: listen});
let random = 0.5;
Math.random = () => random;
let ws = null, newSessionOpen = false, createPending = false, createOutcomeUnknown = false, createError = '';
const isSelfRelay = false, isDemo = false, autoRelayUrl = '', DEMO_RELAY = '';
const shown = [];
function showSetup() { shown.push('setup'); }
function renderComposer() {}
function handleMessage() {}
const tick = () => new Promise(resolve => setImmediate(resolve));
const current = () => sockets[sockets.length - 1];
const live = () => sockets.filter(s => s.readyState < 2).length;
const open = s => { s.readyState = 1; s.onopen({}); };
// The relay or the network drops the socket.
const drop = async s => { s.readyState = 3; s.onclose({}); await tick(); };
// Fire the one pending retry and say how long it waited.
const retry = () => {
  if (timers.length !== 1) throw new Error(timers.length + ' timers pending');
  const t = timers.shift(); t.fn(); return t.ms;
};
const fireEvent = type => (pageListeners[type] || []).forEach(fn => fn({type}));
%(section)s
(async () => {
%(steps)s
console.log(JSON.stringify({out: typeof out === 'undefined' ? null : out, sockets: sockets.length, live: live(), timers: timers.length}));
})().catch(e => { console.error(e.stack); process.exit(1); });
"""


@unittest.skipIf(NODE is None, "node is not installed")
class ReconnectTests(unittest.TestCase):
    def run_page(self, steps):
        script = CONNECTION_HARNESS % {
            "start": json.dumps("https://app.test/"),
            "store": json.dumps({"herdr_relay_url": "wss://relay.test"}),
            "section": _between("// --- Connection ---", "function showSetup() {"),
            "steps": steps,
        }
        result = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    FAILURES = """
      var out = [];
      connect();
      for (let i = 0; i < %d; i++) { await drop(current()); out.push(retry()); }
    """

    def test_the_wait_doubles_from_one_second_up_to_thirty(self):
        page = self.run_page("random = 0.999999;" + self.FAILURES % 7)
        self.assertEqual(page["out"], [1000, 2000, 4000, 8000, 16000, 30000, 30000])

    def test_jitter_only_shortens_the_wait(self):
        page = self.run_page("random = 0;" + self.FAILURES % 7)
        self.assertEqual(page["out"], [750, 1500, 3000, 6000, 12000, 22500, 22500])

    def test_the_wait_stays_capped_after_many_failures(self):
        page = self.run_page("random = 0.999999;" + self.FAILURES % 1200 + "out = out.slice(-1);")
        self.assertEqual(page["out"], [30000])

    def test_an_open_socket_resets_the_wait(self):
        page = self.run_page("""
          random = 0.999999;
          var out = [];
          connect();
          await drop(current()); out.push(retry());
          await drop(current()); out.push(retry());
          open(current());
          await drop(current()); out.push(retry());
        """)
        self.assertEqual(page["out"], [1000, 2000, 1000])

    def test_a_new_connection_cancels_the_pending_retry(self):
        """Saving settings, a relay switch or a logout calls connect() while a retry waits."""
        page = self.run_page("connect(); await drop(current()); connect(); await tick();")
        self.assertEqual(page["timers"], 0)
        self.assertEqual(page["live"], 1)

    def test_a_replaced_socket_does_not_schedule_a_retry(self):
        page = self.run_page("connect(); open(current()); connect(); await tick(); await tick();")
        self.assertEqual(page["timers"], 0)
        self.assertEqual(page["live"], 1)
        self.assertEqual(page["sockets"], 2)

    def test_a_replaced_socket_abandons_a_pending_create(self):
        page = self.run_page("""
          connect(); open(current()); createPending = true;
          connect(); await tick();
          var out = [createPending, createOutcomeUnknown];
        """)
        self.assertEqual(page["out"], [False, True])

    def test_the_page_coming_back_reconnects_at_once(self):
        for event in ("visibilitychange", "online"):
            with self.subTest(event=event):
                page = self.run_page(f"""
                  connect();
                  for (let i = 0; i < 5; i++) {{ await drop(current()); retry(); }}
                  await drop(current());
                  fireEvent('{event}');
                """)
                self.assertEqual(page["sockets"], 7)
                self.assertEqual(page["live"], 1)
                self.assertEqual(page["timers"], 0)

    def test_the_page_coming_back_makes_the_next_retry_quick(self):
        page = self.run_page("""
          random = 0.999999;
          connect();
          for (let i = 0; i < 5; i++) { await drop(current()); retry(); }
          fireEvent('visibilitychange');
          await drop(current());
          var out = [retry()];
        """)
        self.assertEqual(page["out"], [1000])

    def test_a_hidden_page_waits_for_its_retry(self):
        page = self.run_page("""
          connect(); await drop(current());
          document.visibilityState = 'hidden';
          fireEvent('visibilitychange');
        """)
        self.assertEqual(page["sockets"], 1)
        self.assertEqual(page["timers"], 1)

    def test_a_connected_page_coming_back_keeps_its_socket(self):
        page = self.run_page("connect(); open(current()); fireEvent('visibilitychange'); fireEvent('online');")
        self.assertEqual(page["sockets"], 1)
        self.assertEqual(page["timers"], 0)

    def test_the_socket_carries_the_stored_token(self):
        """The page is cross-origin to the relay and sets no cookie: the token rides the URL."""
        page = self.run_page("""
          localStorage.setItem('herdr_relay_token', 'a b');
          connect();
          var out = current().url;
        """)
        self.assertEqual(page["out"], "wss://relay.test?token=a%20b")


if __name__ == "__main__":
    unittest.main()
