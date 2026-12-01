"""Shared outbound HTTP session for feed and article fetching.

Two things decide whether publishers' CDNs let a datacenter-hosted bot through:

* **Identity.** A spoofed browser User-Agent backfires: CDN bot protection sees a "Chrome" whose TLS/HTTP
  fingerprint is Python's and whose IP belongs to a cloud host, and blocks it (The Guardian's Fastly does
  so on every request). aiohttp's default ``Python/3.x aiohttp/3.x`` is no better, Cloudflare blocks it as
  a generic scripting client. An honest, named bot User-Agent is accepted by every configured source.
* **Source address.** On Fly.io the machine's IPv4 egress is a NAT address shared with many other tenants,
  and Cloudflare's WAF intermittently blocks it on reputation (Suspilne: ~1 in 3 requests). The machine's
  IPv6 egress is not affected, but glibc prefers IPv4 because the machine's own IPv6 address is a ULA. So
  IPv6 addresses are tried first, with happy-eyeballs falling back to IPv4 when IPv6 does not connect.
"""

import socket

import aiohttp
from aiohttp.abc import ResolveResult
from aiohttp.resolver import ThreadedResolver

USER_AGENT = "NewsDigestBot/1.0 (news digest; RSS reader)"
FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"


class PreferIPv6Resolver(ThreadedResolver):
    """System resolver that lists IPv6 addresses before IPv4 ones (order within a family is kept)."""

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        results = await super().resolve(host, port, family)
        return sorted(results, key=lambda r: r["family"] != socket.AF_INET6)


def create_http_session() -> aiohttp.ClientSession:
    connector = aiohttp.TCPConnector(
        resolver=PreferIPv6Resolver(),
        # aiohttp's DNS cache hands out cached addresses round-robin, which would rotate IPv4 back to the
        # front; keep-alive connections are reused anyway, so lookups only happen for new connections.
        use_dns_cache=False,
    )
    return aiohttp.ClientSession(connector=connector, headers={"User-Agent": USER_AGENT})
