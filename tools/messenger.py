"""Send a short text alert to Discord (webhook), ntfy (phone push) and/or iMessage.

    send("text", {"discord_webhook": "...", "ntfy_topic": "...", "imessage_to": "+15551234567"})

Every channel is optional; empty ones are skipped. Errors are returned, never raised.
"""
import json
import subprocess
import sys
import urllib.request


def _post(url, data, headers):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def send(text, dest, title="Last Z trucks"):
    errors = []
    dest = dest or {}
    hook = (dest.get("discord_webhook") or "").strip()
    if hook:
        try:
            _post(hook, json.dumps({"content": text[:1990]}).encode(),
                  {"Content-Type": "application/json", "User-Agent": "lastz-truck-census"})
        except Exception as e:
            errors.append(f"discord: {e}")
    topic = (dest.get("ntfy_topic") or "").strip()
    if topic:
        server = (dest.get("ntfy_server") or "https://ntfy.sh").rstrip("/")
        try:
            _post(f"{server}/{topic}", text.encode(), {"Title": title, "Tags": "truck"})
        except Exception as e:
            errors.append(f"ntfy: {e}")
    to = (dest.get("imessage_to") or "").strip()
    if to and sys.platform == "darwin":
        msg = text.replace("\\", "\\\\").replace('"', '\\"')
        script = (f'tell application "Messages" to send "{msg}" to buddy "{to}" of '
                  f'(1st service whose service type = iMessage)')
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        if r.returncode != 0:
            errors.append(f"imessage: {r.stderr.strip()[:200]}")
    return errors


if __name__ == "__main__":  # quick test:  python3 tools/messenger.py
    sys.path.insert(0, ".")
    import yaml
    cfg = yaml.safe_load(open("config.yaml"))
    dest = dict((cfg.get("truck_census") or {}).get("message_to") or {})
    try:
        dest.update({k: v for k, v in (yaml.safe_load(open("state/secrets.yaml")) or {}).items() if v})
    except FileNotFoundError:
        pass
    errs = send("Test from the Last Z truck census - if you can read this, alerts work.", dest)
    print("sent" if not errs else "\n".join(errs))
