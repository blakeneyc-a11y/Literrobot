"""Bug reports: everything needed to diagnose a problem, with personal details removed."""

from __future__ import annotations

import json
import re
import time

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
LONG_HEX = re.compile(r"\b[0-9a-fA-F]{24,}\b")
SENSITIVE_KEYS = ("serial", "id", "user", "email", "token", "password", "ssid", "mac")


def redact(text: str, secrets: list[str]) -> str:
    for s in sorted({s for s in secrets if s and len(s) > 2}, key=len, reverse=True):
        text = text.replace(s, "<removed>")
    text = JWT.sub("<token>", text)
    text = EMAIL.sub("<email>", text)
    return LONG_HEX.sub("<id>", text)


def scrub(data):
    """Mask values of keys that identify the robot or the account."""
    if isinstance(data, dict):
        return {k: ("<removed>" if any(w in k.lower() for w in SENSITIVE_KEYS) and not isinstance(v, (dict, list))
                    else scrub(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [scrub(v) for v in data]
    return data


def build(*, version: str, mac: str, snapshot: dict, robot_data: dict | None, robots_found: list[str],
          log_text: str, secrets: list[str]) -> str:
    settings = dict(snapshot.get("settings", {}))
    settings["email"] = "<set>" if settings.get("email") else "<not set>"
    settings["ntfy_topic"] = "<set>" if settings.get("ntfy_topic") else "<not set>"
    state = {k: snapshot.get(k) for k in ("phase", "message", "fixAttempt", "restartsToday", "lastFix", "busy")}
    state["lastCheck"] = _when(snapshot.get("lastCheck"))
    activity = "\n".join(f"{_when(h['t'])}  [{h['kind']}] {h['text']}" for h in snapshot.get("history", [])[:80])

    parts = [
        "LitterWatch bug report",
        f"Made: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"App: {version}",
        f"Mac: {mac}",
        "",
        "== What's happening (please describe) ==",
        "",
        "",
        "== State ==",
        json.dumps(state, indent=2, default=str),
        "",
        "== Robots on the account ==",
        ", ".join(robots_found) or "none found",
        "",
        "== Robot data from Whisker ==",
        json.dumps(scrub(robot_data), indent=2, sort_keys=True, default=str) if robot_data else "not connected",
        "",
        "== Settings ==",
        json.dumps(settings, indent=2, default=str),
        "",
        "== Update ==",
        json.dumps(snapshot.get("update", {}), indent=2, default=str),
        "",
        "== Activity (newest first) ==",
        activity or "none",
        "",
        "== Log (most recent last) ==",
        log_text.strip() or "empty",
    ]
    return redact("\n".join(parts), secrets) + "\n"


def _when(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "never"
