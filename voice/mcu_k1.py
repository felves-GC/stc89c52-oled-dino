#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Voice -> MCU virtual key bridge client (K1 taps and K2 crouch pulse).

The dino mirror server is the sole owner of COM3.  This module only asks that
server to write one 'K' byte (virtual K1), one 'C' byte (virtual K2 crouch
pulse, auto-released by firmware after ~1 s), one 'A' byte (virtual K4 tap,
toggles auto_mode), or one 'M' byte (virtual MANUAL: forces auto_mode = 0).
It never opens a serial port itself and never injects a keyboard key.

One send_k1 call = at most one POST = at most one virtual K1 tap.  Callers
must NOT retry on timeout/unknown result, otherwise one spoken "跳" could
become two presses.  send_double_tap deliberately sends exactly two taps for
"飞".  The firmware itself has no persistent held-key state for K1, and its
K2 pulse self-expires; if this process exits, nothing on the MCU stays pressed.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8765/api/virtual-key/k1"
DEFAULT_K2_URL = "http://127.0.0.1:8765/api/virtual-key/k2"
DEFAULT_K4_URL = "http://127.0.0.1:8765/api/virtual-key/k4"
DEFAULT_MANUAL_URL = "http://127.0.0.1:8765/api/virtual-key/manual"
DEFAULT_TIMEOUT_S = 0.25
DEFAULT_DOUBLE_GAP_MS = 80.0

# Localhost only: bypass any system/env HTTP proxy that could swallow 127.0.0.1.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def send_k1(url: str = DEFAULT_URL, timeout: float = DEFAULT_TIMEOUT_S) -> tuple[bool, str, float]:
    """POST exactly once to the mirror bridge.

    Returns (ok, detail, elapsed_ms):
      ok=True  -> HTTP 200 and JSON {"sent": true} (server wrote one 'K').
      ok=False -> disconnected/rejected/HTTP error/timeout; detail says which.
    """
    return _post_once(url, timeout)


def send_k2(url: str = DEFAULT_K2_URL, timeout: float = DEFAULT_TIMEOUT_S) -> tuple[bool, str, float]:
    """POST once to the K2 endpoint; firmware writes 'C' and holds K2 ~1 s."""
    return _post_once(url, timeout)


def send_k4(url: str = DEFAULT_K4_URL, timeout: float = DEFAULT_TIMEOUT_S) -> tuple[bool, str, float]:
    """POST once to the K4 endpoint; firmware toggles auto_mode like physical K4."""
    return _post_once(url, timeout)


def send_manual(url: str = DEFAULT_MANUAL_URL, timeout: float = DEFAULT_TIMEOUT_S) -> tuple[bool, str, float]:
    """POST once to the manual endpoint; firmware forces auto_mode=0 (idempotent)."""
    return _post_once(url, timeout)


def _post_once(url: str, timeout: float) -> tuple[bool, str, float]:
    t0 = time.perf_counter()
    req = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={"Content-Type": "application/octet-stream", "Cache-Control": "no-store"},
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(4096)
            status = int(getattr(resp, "status", 0) or 0)
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, ValueError):
                payload = {}
            ok = bool(status == 200 and payload.get("sent") is True)
            detail = "sent" if ok else "unexpected_response"
            return ok, detail, (time.perf_counter() - t0) * 1000.0
    except urllib.error.HTTPError as exc:
        detail = "http_%d" % int(exc.code or 0)
        try:
            exc.close()
        except Exception:
            pass
        return False, detail, (time.perf_counter() - t0) * 1000.0
    except Exception as exc:
        return False, type(exc).__name__, (time.perf_counter() - t0) * 1000.0


def send_double_tap(url: str = DEFAULT_URL, gap_ms: float = DEFAULT_DOUBLE_GAP_MS,
                    timeout: float = DEFAULT_TIMEOUT_S) -> tuple[bool, int, str, float]:
    """Send two virtual K1 taps for one accepted "飞" command.

    Returns (fully_ok, taps_sent, detail, total_elapsed_ms).
      fully_ok=True -> both POSTs were accepted (taps_sent=2, detail="double_sent").
      First tap fails -> no second attempt (taps_sent=0, detail="first_<reason>").
      First succeeds, second fails -> taps_sent=1, detail="second_<reason>".

    The gap lets the firmware's main loop consume the first 'K' and enter its
    normal K1 double-tap window before the second 'K' arrives.  No retries.
    """
    t0 = time.perf_counter()
    ok1, d1, _ = send_k1(url, timeout=timeout)
    if not ok1:
        return False, 0, "first_" + d1, (time.perf_counter() - t0) * 1000.0
    gap = max(0.0, float(gap_ms)) / 1000.0
    if gap:
        time.sleep(gap)
    ok2, d2, _ = send_k1(url, timeout=timeout)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if not ok2:
        return False, 1, "second_" + d2, elapsed_ms
    return True, 2, "double_sent", elapsed_ms
