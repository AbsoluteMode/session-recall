"""A hub on the tailnet is reached directly, whatever proxy the machine has.

The failure this pins (11.12.2026): a desktop VPN client exports
HTTP_PROXY=127.0.0.1:7897, the Claude desktop app launches the MCP server with
its own NO_PROXY that lacks `.ts.net`, and urllib sends every hub request to
the VPN proxy. The proxy cannot resolve the MagicDNS name and answers 502 with
an empty body — the agent sees "hub error 502" while the hub is healthy.
Setting NO_PROXY in Claude's settings did not stick: the app overrides it.

Asserted over real HTTP: a real hub, a real proxy that answers 502, and the
tailnet name resolved to loopback so no Tailscale is needed in CI.
"""

import socket
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from session_recall.hub import transport
from session_recall.hub.app import Hub, make_handler
from session_recall.hub.client import HubClient, HubConfig, HubError
from session_recall.hub.remote import RemoteRecall
from session_recall.models import Anchor

TAILNET_HOST = "hub-box.tail1234.ts.net"


class Recall:
    def recall_search(self, query, **kw):
        return [Anchor("s1", "u1", "assistant", "Canon EOS R50 V", 0.9, "proj",
                       1785000000, "claude")]


class DeadEndProxy(BaseHTTPRequestHandler):
    """What the VPN client does with a name it cannot resolve."""
    hits = 0

    def do_POST(self):
        DeadEndProxy.hits += 1
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST

    def log_message(self, *args):
        pass


def _serve(handler):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@pytest.fixture
def setup(tmp_path, monkeypatch):
    hub = Hub(tmp_path / "hub", recall_factory=Recall)
    hub_httpd = _serve(make_handler(hub))
    proxy_httpd = _serve(DeadEndProxy)
    DeadEndProxy.hits = 0

    real_getaddrinfo = socket.getaddrinfo

    def resolve(host, *args, **kw):
        if host == TAILNET_HOST:
            host = "127.0.0.1"
        return real_getaddrinfo(host, *args, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    proxy = f"http://127.0.0.1:{proxy_httpd.server_address[1]}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, proxy)
    # Exactly what the desktop app hands the MCP server: no `.ts.net`.
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "localhost,127.0.0.1,::1,.local")
    # urllib.request.urlopen caches its opener (and the proxies it read) on
    # first use; drop it so this test's proxy is the one in effect.
    monkeypatch.setattr(urllib.request, "_opener", None)

    yield hub, hub_httpd.server_address[1], proxy
    hub_httpd.shutdown()
    proxy_httpd.shutdown()
    hub_httpd.server_close()
    proxy_httpd.server_close()


def test_search_on_a_tailnet_hub_skips_the_proxy(setup):
    hub, port, _ = setup
    cfg = HubConfig(url=f"http://{TAILNET_HOST}:{port}", key=hub.keys.issue("maxim"))

    found = RemoteRecall(cfg).recall_search("какая у меня камера")

    assert [a.snippet for a in found] == ["Canon EOS R50 V"]
    assert DeadEndProxy.hits == 0


def test_upload_manifest_on_a_tailnet_hub_skips_the_proxy(setup):
    hub, port, _ = setup
    cfg = HubConfig(url=f"http://{TAILNET_HOST}:{port}", key=hub.keys.issue("maxim"))

    assert HubClient(cfg).manifest() == {}
    assert DeadEndProxy.hits == 0


def test_a_public_hub_still_goes_through_the_proxy(setup):
    """Only the tailnet is special: a hub on a public name may need the proxy
    to be reachable at all, so the environment keeps deciding for it."""
    hub, _, _ = setup
    cfg = HubConfig(url="http://recall.example.org", key=hub.keys.issue("maxim"))

    with pytest.raises(HubError, match="502"):
        RemoteRecall(cfg).recall_search("anything")
    assert DeadEndProxy.hits == 1


@pytest.mark.parametrize("url, direct", [
    ("http://win-box.taila13e5a.ts.net:8788", True),
    ("https://WIN-BOX.TAILA13E5A.TS.NET", True),
    ("http://100.71.182.122:8788", True),       # Tailscale CGNAT range
    ("http://100.64.0.1", True),
    ("http://100.127.255.254", True),
    ("http://100.128.0.1", False),               # just past 100.64.0.0/10
    ("http://100.63.255.255", False),
    ("https://recall.terra-sandbox.ru", False),
    ("http://evil-ts.net", False),               # suffix, not a label
    ("http://", False),
])
def test_which_hosts_count_as_tailnet(url, direct):
    assert transport.is_tailnet(url) is direct
