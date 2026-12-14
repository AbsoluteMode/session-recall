"""How a member machine opens a connection to the hub.

A hub on the tailnet (a MagicDNS name under `.ts.net`, or an address in
Tailscale's 100.64.0.0/10 range) is always dialled directly. Desktop VPN
clients export HTTP_PROXY/HTTPS_PROXY for the whole session; the proxy cannot
resolve a MagicDNS name and answers 502 with an empty body, so the agent saw
"hub error 502" while the hub was healthy. Fixing it with NO_PROXY did not
hold: the Claude desktop app launches MCP servers with its own NO_PROXY, which
overrides the user's. The tailnet is private by definition, so no proxy can
ever be the right route to it.

Any other hub keeps the environment's proxy settings: a hub on a public name
may be reachable only through that proxy.

WHY: docs/decisions/2026-12-11-hub-tailnet-bypasses-proxy.md
"""

import ipaddress
import urllib.parse
import urllib.request

_TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_tailnet(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").lower()
    if not host:
        return False
    if host.endswith(".ts.net"):
        return True
    try:
        return ipaddress.ip_address(host) in _TAILNET_NET
    except ValueError:
        return False


def urlopen(request: urllib.request.Request, timeout: float):
    if is_tailnet(request.full_url):
        return _DIRECT.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)
