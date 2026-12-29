from __future__ import annotations

import urllib.request
from urllib.parse import urlsplit


def should_strip_redirect_auth(*, old_url: str, new_url: str) -> bool:
    """True when a redirect leaves the origin the credential was minted for.

    A different port is a different origin: ``api.example:443`` forwarding to
    ``api.example:8443`` must not carry the bearer token along.
    """
    old = urlsplit(old_url)
    new = urlsplit(new_url)
    if (old.hostname or "").casefold() != (new.hostname or "").casefold():
        return True
    if _effective_port(old) != _effective_port(new):
        return True
    return old.scheme.casefold() == "https" and new.scheme.casefold() == "http"


def _effective_port(parts) -> int | None:
    if parts.port is not None:
        return parts.port
    scheme = parts.scheme.casefold()
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def safe_opener() -> urllib.request.OpenerDirector:
    """Build the shared opener that strips credentials on cross-origin redirects."""
    return urllib.request.build_opener(StripAuthRedirectHandler())


class StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and should_strip_redirect_auth(
            old_url=req.full_url,
            new_url=new_req.full_url,
        ):
            for key in list(new_req.headers.keys()):
                if key.lower() in (
                    "authorization",
                    "proxy-authorization",
                    "api-key",
                    "x-api-key",
                    "x-auth-token",
                    "cookie",
                ):
                    del new_req.headers[key]
        return new_req
