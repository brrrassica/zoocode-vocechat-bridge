#!/usr/bin/env python3
# send_to_vocechat.py
# Zoo Code -> VoceChat notification bridge (Python version)
# Usage: python3 send_to_vocechat.py "<your message>"
#
# Reads configuration from environment variables:
#   VOCECHAT_URL      - full VoceChat bot message endpoint
#   VOCECHAT_API_KEY  - bot secret / API key
import base64
import os
import re
import socket
import sys
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

VOCECHAT_URL    = os.getenv("VOCECHAT_URL", "")
API_KEY         = os.getenv("VOCECHAT_API_KEY", "")
REQUEST_TIMEOUT = 10
MAX_REDIRECTS   = 5

# Absolute deadline for the whole send (shared across redirect hops). The
# per-operation timeout passed to opener.open() applies to each blocking
# socket call, so a server that emits 200 + a trickle byte every few seconds
# would otherwise hang the bridge forever; this fires no matter how slowly
# data arrives.
REQUEST_DEADLINE = time.monotonic() + REQUEST_TIMEOUT

# A daemon watchdog fires once the overall deadline passes. The main thread
# cannot interrupt a blocking resp.read() from outside (the per-operation
# timeout only fires when a single socket gap exceeds it, so a server that
# trickles one byte every few seconds would hang forever), so the watchdog
# force-exits the process — the bridge fails closed with a clear message
# rather than hanging its caller (e.g. a CI notify step) indefinitely.
def _deadline_watchdog():
    print("❌ VoceChat request exceeded 10s", file=sys.stderr)
    # Flush stdout too, so any already-printed (buffered) outcome survives
    # the forced exit instead of being dropped.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(1)

watchdog = threading.Timer(REQUEST_TIMEOUT, _deadline_watchdog)
watchdog.daemon = True
watchdog.start()
message = sys.argv[1] if len(sys.argv) > 1 else "Zoo Code requires your attention."

if not API_KEY:
    print("❌ VOCECHAT_API_KEY is not set.", file=sys.stderr)
    watchdog.cancel()
    sys.exit(1)

if not VOCECHAT_URL:
    print("❌ VOCECHAT_URL is not set.", file=sys.stderr)
    watchdog.cancel()
    sys.exit(1)

def normalize_host(host):
    # A trailing dot is the same absolute DNS name, so strip it before any
    # host comparison or request.
    return (host or "").lower().rstrip(".")


def normalize_url(parts):
    # Rebuild the URL with a normalized hostname so absolute FQDNs with a
    # trailing dot still pass TLS hostname verification.
    host = normalize_host(parts.hostname)
    if ":" in host:
        host = f"[{host}]"
    netloc = host
    port = parts.port
    if port is not None:
        netloc = f"{netloc}:{port}"
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo = f"{userinfo}:{parts.password}"
        netloc = f"{userinfo}@{netloc}"
    return urllib.parse.urlunsplit(
        (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
    )


def redact_url(url):
    # Strip userinfo so credentials embedded in a URL are not written to
    # stderr/logs. Only for display; requests still use the original URL.
    parts = urllib.parse.urlsplit(url)
    host = normalize_host(parts.hostname)
    if ":" in host:
        host = f"[{host}]"
    netloc = host
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    return urllib.parse.urlunsplit(
        (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
    )


try:
    parsed_url = urllib.parse.urlsplit(VOCECHAT_URL)
    url_host = normalize_host(parsed_url.hostname)
    target = normalize_url(parsed_url)
except ValueError as e:
    print(f"❌ Invalid VOCECHAT_URL: {e}", file=sys.stderr)
    sys.exit(1)

if parsed_url.scheme.lower() not in ("http", "https"):
    print("❌ VOCECHAT_URL must use http or https.", file=sys.stderr)
    sys.exit(1)

if not url_host:
    print("❌ VOCECHAT_URL must include a hostname.", file=sys.stderr)
    sys.exit(1)

if url_host == "example.com" or url_host.endswith(".example.com"):
    print("❌ VOCECHAT_URL still points at the example.com placeholder.", file=sys.stderr)
    sys.exit(1)

data = json.dumps({
    "content_type": "text/markdown",
    "content": message
}).encode('utf-8')

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def origin(url):
    parts = urllib.parse.urlsplit(url)
    port = parts.port or (443 if parts.scheme == 'https' else 80)
    return (parts.scheme.lower(), normalize_host(parts.hostname), port)


def decode_userinfo(parts):
    # Malformed percent-encoding in userinfo is accepted by urlsplit, but
    # unquote(errors="strict") only raises on invalid UTF-8 byte sequences
    # (e.g. "%E0%A4%A"); invalid escapes like "%ZZ" or "%2" pass through
    # untouched, silently corrupting the credentials. Validate the escapes
    # up front so both malformed shapes fail through the controlled error
    # path, matching Node's decodeURIComponent rejection.
    escape_re = re.compile(r"(?:%[0-9A-Fa-f]{2}|[^%])*")
    for component in (parts.username or "", parts.password or ""):
        if escape_re.fullmatch(component) is None:
            raise ValueError(f"invalid percent-encoding in {component!r}")
    return (
        urllib.parse.unquote(parts.username or "", errors="strict"),
        urllib.parse.unquote(parts.password or "", errors="strict"),
    )


def make_request(url, method='POST', data=data):
    parts = urllib.parse.urlsplit(url)
    headers = {"x-api-key": API_KEY}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if parts.username is not None or parts.password is not None:
        try:
            user, password = decode_userinfo(parts)
        except ValueError as exc:
            print(f"❌ VoceChat URL userinfo is malformed: {exc}", file=sys.stderr)
            sys.exit(1)
        # urllib/http.client do not strip userinfo from the host before
        # connecting, so send credentials as Basic auth (matching Node's
        # options.auth) and rebuild the request URL without the userinfo.
        token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
        url = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc.rsplit("@", 1)[-1],
             parts.path, parts.query, parts.fragment)
        )
    return urllib.request.Request(
        url,
        data=data,
        method=method,
        headers=headers
    )


opener = urllib.request.build_opener(NoRedirect)
method = 'POST'
body = data

try:
    for _ in range(MAX_REDIRECTS + 1):
        # Belt-and-braces check of the overall deadline before every hop (the
        # watchdog above is the enforcement mechanism); also cap the
        # per-operation timeout so a single blocking call cannot outlive the
        # deadline by more than one socket operation.
        remaining = REQUEST_DEADLINE - time.monotonic()
        if remaining <= 0:
            print("❌ VoceChat request exceeded 10s", file=sys.stderr)
            sys.exit(1)
        try:
            with opener.open(make_request(target, method=method, data=body), timeout=min(remaining, REQUEST_TIMEOUT)) as resp:
                # Consume the body so a truncated or reset reply raises
                # (e.g. http.client.IncompleteRead) instead of being counted
                # as delivered.
                resp.read()
                if resp.status is not None and 200 <= resp.status < 300:
                    print(f"✅ VoceChat responded {resp.status}")
                else:
                    print(f"❌ VoceChat responded {resp.status}", file=sys.stderr)
                    sys.exit(1)
            break
        except socket.timeout:
            print("❌ VoceChat request exceeded 10s", file=sys.stderr)
            sys.exit(1)
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location")
            if e.code not in (301, 302, 303, 307, 308) or not location:
                print(f"❌ VoceChat responded {e.code}: {e.reason}", file=sys.stderr)
                sys.exit(1)
            try:
                # Mirror Node's `new URL(location, targetUrl)` semantics: an
                # absolute Location without a host (e.g. "http://",
                # "https:") is invalid, but urljoin would silently return
                # the base URL (self-redirect) or a bare scheme.
                loc_parts = urllib.parse.urlsplit(location)
                if loc_parts.scheme in ("http", "https") and not loc_parts.hostname:
                    raise ValueError("Invalid URL")
                next_url = normalize_url(
                    urllib.parse.urlsplit(urllib.parse.urljoin(target, location))
                )
                if not urllib.parse.urlsplit(next_url).hostname:
                    raise ValueError("Invalid URL")
                # Never forward the API key to a different origin.
                if origin(next_url) != origin(target):
                    print(
                        f"❌ Refusing to follow VoceChat redirect to a different origin: {redact_url(next_url)}",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            except ValueError as exc:
                print(f"❌ Failed to follow VoceChat redirect: {exc}", file=sys.stderr)
                sys.exit(1)
            # 303 See Other (and legacy 301/302) is followed with a bodyless
            # GET; 307/308 repeat the current method and body.
            if e.code in (301, 302, 303):
                method = 'GET'
                body = None
            target = next_url
    else:
        print("❌ VoceChat redirect limit exceeded", file=sys.stderr)
        sys.exit(1)
except Exception as e:
    print(f"❌ Failed to send VoceChat notification: {e}", file=sys.stderr)
    sys.exit(1)
finally:
    # Cancel the watchdog on every terminal path (success, controlled error,
    # unexpected exception) so a late firing cannot override an outcome that
    # has already been printed.
    watchdog.cancel()