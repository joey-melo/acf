"""Setup menu state, fields, and redacted summaries for container creation."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


# Each field is (section, option, label, input kind).
STEPS = (
    ("Resources", (
        ("environment", "cpus", "CPUs", "number"),
        ("environment", "memory", "Memory (for example 8g)", "text"),
        ("environment", "image", "Container image", "text"),
        ("environment", "shm_size", "Shared memory", "text"),
        ("environment", "pids_limit", "Process limit", "integer"),
    )),
    ("Network", (
        ("network", "mode", "Egress mode (restricted / offline / open)", "text"),
        ("network", "bind", "Listen address (0.0.0.0 for LAN access)", "text"),
        ("network", "advertise_host", "Advertised IP or hostname (empty = automatic)", "text"),
        ("network", "allow", "Allowed IPv4 addresses / CIDRs (comma separated)", "list"),
        ("network", "block", "Blocked IPv4 addresses / CIDRs (comma separated)", "list"),
    )),
    ("Services", (
        ("services", "caido", "Proxy all browser traffic through Caido (yes / no)", "boolean"),
        ("services", "desktop", "Start desktop automatically (yes / no)", "boolean"),
        ("ports", "caido", "Caido host port (0 = automatic)", "integer"),
        ("ports", "novnc", "Browser host port (0 = automatic)", "integer"),
        ("ports", "files", "Files host port (0 = automatic)", "integer"),
        ("ports", "desktop", "Desktop host port (0 = automatic)", "integer"),
    )),
    ("Out-of-band access", (
        ("oob", "dns", "OOB DNS", "text"),
        ("oob", "ssh_host", "SSH host", "text"),
        ("oob", "ssh_username", "SSH username", "text"),
        ("oob", "ssh_key_path", "SSH private key path on this host", "text"),
    )),
    ("API credentials", (
        ("credentials", "OPENAI_API_KEY", "OpenAI API key", "secret"),
        ("credentials", "ANTHROPIC_API_KEY", "Anthropic API key", "secret"),
        ("credentials", "OPENROUTER_API_KEY", "OpenRouter API key", "secret"),
        ("credentials", "GLM_API_KEY", "GLM API key", "secret"),
        ("credentials", "CAIDO_PAT", "Caido personal access token", "secret"),
        ("credentials", "GMAIL_ACCESS_TOKEN", "Gmail access token", "secret"),
        ("credentials", "GMAIL_CLIENT_ID", "Gmail client ID", "secret"),
        ("credentials", "GMAIL_CLIENT_SECRET", "Gmail client secret", "secret"),
        ("credentials", "GMAIL_REFRESH_TOKEN", "Gmail refresh token", "secret"),
        ("integrations", "enabled", "Enabled integrations (comma separated)", "list"),
        ("integrations", "openrouter_model", "OpenRouter model", "text"),
        ("integrations", "glm_model", "GLM model", "text"),
    )),
)


def input_value(value: Any, kind: str) -> str:
    if kind == "boolean":
        return "yes" if value else "no"
    if kind == "list":
        return ", ".join(value)
    return str(value)


def field_value(settings: dict, field: tuple) -> str:
    section, key, _, kind = field
    value = settings.get(section, {}).get(key, "")
    if kind == "secret":
        return "configured" if value else "not set"
    return input_value(value, kind) or "(empty)"


def field_label(field: tuple) -> str:
    """Keep row labels short; explanations belong beside the focused field."""
    return {
        ("services", "caido"): "Caido browser proxy",
        ("services", "desktop"): "Start desktop",
        ("network", "advertise_host"): "Advertised host",
        ("network", "allow"): "Allowed IPv4 / CIDRs",
        ("network", "block"): "Blocked IPv4 / CIDRs",
        ("oob", "ssh_key_path"): "SSH private key",
    }.get(field[:2], field[2].split(" (")[0])


def field_hint(field: tuple) -> str:
    section, key, _, kind = field
    if section == "ports":
        return "0 = automatic. Choose a unique host port from 1 to 65535."
    if kind == "secret":
        return "Optional. Only enabled integrations receive this credential."
    return {
        ("environment", "cpus"): "CPUs: greater than 0, up to 1024. Fractions such as 2.5 are allowed.",
        ("environment", "memory"): "Memory limit, for example 8g or 512m.",
        ("environment", "shm_size"): "Shared memory size, for example 1g or 512m.",
        ("environment", "pids_limit"): "Maximum processes in the container; at least 64.",
        ("environment", "image"): "Docker image used to create the container.",
        ("network", "mode"): "restricted: public Internet only; offline: no egress; open: unrestricted.",
        ("network", "bind"): "0.0.0.0 allows LAN access; 127.0.0.1 allows only this host.",
        ("network", "advertise_host"): "IP or hostname shown in service links. Empty = automatic.",
        ("network", "allow"): "Allowed IPv4 addresses or CIDRs, separated by commas.",
        ("network", "block"): "Blocked IPv4 addresses or CIDRs, separated by commas.",
        ("services", "caido"): "Yes routes all browser traffic through Caido; No connects directly.",
        ("services", "desktop"): "Start the desktop automatically when this container starts.",
        ("oob", "ssh_key_path"): "Key file on this host. Relative paths start at the checkout.",
        ("integrations", "enabled"): "Choose: codex, claude, openrouter, glm, caido, oob, gmail.",
    }.get((section, key), "Optional." if section == "oob" else "Enter edits this value in place.")


def field_choices(field: tuple) -> tuple[str, ...]:
    return ("restricted", "offline", "open") if field[:2] == ("network", "mode") else ()


def parse_value(value: str, kind: str) -> Any:
    if kind == "boolean":
        value = value.strip().lower()
        if value not in ("yes", "no", "true", "false"):
            raise ValueError("Choose yes or no.")
        return value in ("yes", "true")
    if kind == "integer":
        return int(value)
    if kind == "number":
        number = float(value)
        return int(number) if number.is_integer() else number
    if kind == "list":
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


def review_sections(settings: dict) -> list[tuple[str, list[tuple[str, str]]]]:
    """A compact, complete review; credentials are represented only by status."""
    sections = []
    for title, fields in STEPS[:2]:
        entries = []
        for field in fields:
            label = field_label(field).replace(" / CIDRs", "")
            value = field_value(settings, field)
            if field[:2] == ("network", "advertise_host") and not settings["network"]["advertise_host"]:
                value = "Automatic"
            elif field[3] == "list" and not settings[field[0]][field[1]]:
                value = "None"
            entries.append((label, value))
        sections.append((title, entries))

    services = [("Caido proxy", input_value(settings["services"]["caido"], "boolean")),
                ("Start desktop", input_value(settings["services"]["desktop"], "boolean"))]
    ports = settings["ports"]
    if all(ports[field[1]] == 0 for field in STEPS[2][1] if field[0] == "ports"):
        services.append(("Host ports", "Automatic"))
    else:
        services.extend((field_label(field), str(ports[field[1]]) if ports[field[1]] else "Automatic")
                        for field in STEPS[2][1] if field[0] == "ports")
    for port in ports.get("extra", []):
        host = str(port["host"]) if port["host"] else "Automatic"
        services.append((port.get("name") or "Extra port", f"{host} → {port['container']} ({port.get('protocol', 'auto')})"))
    sections.append(("Services", services))

    oob = [(field_label(field), field_value(settings, field)) for field in STEPS[3][1]
           if settings[field[0]][field[1]]]
    sections.append(("OOB", oob or [("Access", "Not configured")]))

    keys = [field for field in STEPS[4][1] if field[3] == "secret"]
    configured = [field for field in keys if settings[field[0]][field[1]]]
    credentials = [("Credentials", f"{len(configured)} of {len(keys)} configured")]
    credentials.extend((field_label(field), "configured") for field in configured)
    credentials.extend((field_label(field), field_value(settings, field)) for field in STEPS[4][1]
                       if field[3] != "secret")
    sections.append(("API credentials", credentials))
    return sections


def review_lines(settings: dict) -> list[str]:
    lines = []
    for title, entries in review_sections(settings):
        if lines:
            lines.append("")
        lines.append(title)
        label_width = max(len(label) for label, _ in entries)
        lines.extend(f"  {label:<{label_width}}  {value}" for label, value in entries)
    return lines


@dataclass
class InlineEdit:
    value: str
    cursor: int
    select_all: bool = True
    error: str = ""


@dataclass
class SetupMenu:
    """A freely navigable menu; settings are only a draft until creation."""

    name: str
    settings: dict
    defaults: dict
    page: int = 0
    selected: int = 0
    offset: int = 0
    edit: InlineEdit | None = None

    tabs = ("Main", "Resources", "Network", "Services", "OOB", "API keys", "Review")
    main_items = (("Resources", "1"), ("Network", "2"), ("Services", "3"), ("OOB", "4"),
                  ("API credentials", "5"), ("Review settings", "r"), ("Continue", "c"), ("Cancel", "ESC"))
    continue_index = len(STEPS) + 1

    @property
    def reviewing(self) -> bool:
        return self.page == len(self.tabs) - 1

    @property
    def selected_field(self) -> tuple | None:
        return STEPS[self.page - 1][1][self.selected] if 0 < self.page <= len(STEPS) else None

    def open(self, page: int) -> None:
        self.page = page % len(self.tabs)
        # Returning to Main should offer to keep a customized draft.
        self.selected = self.continue_index if self.page == 0 and self.settings != self.defaults else 0
        self.offset = 0
        self.edit = None

    def rows(self) -> list[str]:
        if self.reviewing:
            return review_lines(self.settings)
        if self.page:
            return [f"{field_label(field)}: [{field_value(self.settings, field)}]"
                    for field in STEPS[self.page - 1][1]]
        label_width = max(len(label) for label, _ in self.main_items)
        return [f"{label:<{label_width}}  {key}" for label, key in self.main_items]

    def hint(self) -> str:
        if self.page == 0:
            if self.selected == self.continue_index:
                return "Create this container with the current settings. Unchanged values use your defaults."
            if self.selected == len(self.main_items) - 1:
                return "Cancel setup without creating a container."
            if self.selected == len(STEPS):
                return "Review the settings before continuing."
            return "Open a section to customize it, or press c to continue with these settings."
        if self.reviewing:
            return "c continues with these settings; 1-5 opens a section to edit."
        return field_hint(self.selected_field)
