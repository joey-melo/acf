"""Shared terminal-safe service presentation for the dashboard and sandbox CLI."""
from __future__ import annotations

import re
import unicodedata
from typing import Any
from urllib.parse import urlsplit, urlunsplit

try:
    from .service_endpoints import LOCAL_PORTS
except ImportError:  # Standalone runtime modules are installed in /opt/acf.
    from service_endpoints import LOCAL_PORTS


# Remove whole escape sequences before stripping control characters, including
# OSC hyperlinks / clipboard controls and C1 control-sequence variants.
_ESCAPES = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|$)"
    r"|(?:\x1b[P^_]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|$)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[@-~]",
    re.DOTALL,
)


def clean(value: Any) -> str:
    """Render untrusted container text without terminal controls or bidi tricks."""
    text = _ESCAPES.sub("", str(value))
    return "".join(c for c in text if c.isprintable() and unicodedata.category(c) != "Cf")


def field(value: Any, default: str = "—") -> str:
    return clean(value) if value is not None and value != "" else default


def service_entries(project: dict[str, Any]) -> list[dict[str, str]]:
    """Show service states and only active addresses, hiding desktop internals."""
    reported = project.get("service_items")
    if isinstance(reported, list):
        entries = [{key: clean(item.get(key, "")) for key in ("name", "state", "protocol", "address", "scope", "port")}
                   for item in reported if isinstance(item, dict)]
    else:
        urls = project.get("urls")
        entries = [{"name": "desktop-http" if clean(name).lower() == "desktop" else clean(name),
                    "state": "running" if project.get("status") == "running" else "stopped",
                    "address": clean(address), "scope": "published"}
                   for name, address in urls.items()] if isinstance(urls, dict) else []

    hidden = {"browser-primary", "browser-secondary", "vnc", "vnc-primary", "vnc-secondary",
              "desktop", "desktop-primary", "desktop-secondary", "window-manager",
              "window-manager-primary", "window-manager-secondary", "desktop-display",
              "desktop-session", "desktop-vnc"}
    browser_names = {"novnc": 0, "novnc-primary": 1, "novnc-secondary": 2}
    managed = {"caido": "caido", "files": "files", "desktop-http": "desktop", "browser": "browser",
               **{name: "browser" for name in browser_names}}
    controls = {item["name"]: item for item in service_controls(project)}
    browser_ports = {str(port) for port in LOCAL_PORTS}
    entries = [item for item in entries if (item.get("address") or item["name"].lower() in managed
               or (item.get("protocol") in {"http", "https", "tcp"} and item.get("scope") != "process"))
               and item["name"].lower() not in hidden
               and not (item.get("scope") == "local" and item.get("port") in browser_ports)]
    browsers = [item for item in entries if item["name"].lower() in browser_names]
    browser = min(browsers, key=lambda item: browser_names[item["name"].lower()]) if browsers else None
    visible, represented = [], set()
    for item in entries:
        name = item["name"]
        logical = managed.get(name.lower())
        if name.lower() in browser_names:
            if item is not browser:
                continue
            item["name"] = "Browser"
            try:
                url = urlsplit(item["address"])
                if url.scheme in {"http", "https"} and url.netloc:
                    item["address"] = urlunsplit((url.scheme, url.netloc, "/", "", ""))
            except ValueError:
                pass
        elif name.lower() == "desktop-http":
            item["name"] = "Desktop"
        else:
            item["name"] = name[:1].upper() + name[1:]
        if logical:
            represented.add(logical)
            if logical in controls:
                item["state"] = controls[logical]["state"]
        visible.append(item)
    for name, item in controls.items():
        if name not in represented:
            visible.append({"name": item["label"], "state": item["state"], "address": "", "scope": "published"})

    environment_stopped = project.get("status") not in (None, "", "unknown", "running")
    for item in visible:
        running = not environment_stopped and item.get("state", "").lower() in {"running", "listening", "ready", "healthy"}
        item["state"] = "running" if running else "stopped"
        if not running:
            item["address"] = ""

    def order(item):
        return (item["state"] != "running", item.get("scope") != "published")
    return sorted(visible, key=order)


def service_label(item: dict[str, str]) -> str:
    return field(item.get("name"), "Unnamed service") + f" ({item['state']})"


def service_lines(project: dict[str, Any]) -> list[str]:
    """One service per row; stopped services have no connection address."""
    lines = [service_label(item) + (" " + item["address"] if item.get("address") else "")
             for item in service_entries(project)]
    return lines or ["No services reported."]


SERVICE_LABELS = {"caido": "Caido", "files": "Files", "browser": "Browser", "desktop": "Desktop"}


def service_controls(project: dict[str, Any]) -> list[dict[str, str]]:
    """Only expose the logical services supported by ACF's control API."""
    entries = project.get("service_controls")
    if not isinstance(entries, list):
        return []
    controls = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or entry["name"] not in SERVICE_LABELS:
            continue
        name = entry["name"]
        controls[name] = {"name": name, "label": SERVICE_LABELS[name],
                          "state": clean(entry.get("state", "unknown")).lower()}
        if name == "caido" and type(entry.get("enabled")) is bool:
            controls[name]["enabled"] = entry["enabled"]
    return [controls[name] for name in SERVICE_LABELS if name in controls]
