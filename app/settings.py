from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path("config.yaml")
CONFIG_ENV_VAR = "DAYGLE_CONFIG"

DEFAULT_CONFIG: dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 8080,
        # Default false: a fresh install keeps serving the LAN (the configured
        # server.host, e.g. 0.0.0.0) even after a Cloudflare Tunnel token is
        # configured, so LAN clients and the tunnel coexist -- the natural
        # posture for a camera app and required for a LAN reverse proxy /
        # split-DNS setup (OPNsense HAProxy + local DNS). Set to true to make
        # a configured token bind the app to 127.0.0.1 so the tunnel is the
        # only ingress.
        "tunnel_loopback_only": False,
    },
    # Host-level tuning for the dashboard GPU health card. warn tints the
    # card amber; critical turns it red. The defaults match the validated
    # Tesla P4 deployment (Pascal, sm_61), whose throttle ceiling is ~90 C;
    # other NVIDIA cards throttle lower/higher, so both are configurable.
    "system": {
        "gpu_temp_warn_c": 85,
        "gpu_temp_critical_c": 90,
    },
    "cloudflare_tunnel": {"binary": "cloudflared"},
    # Built-in Ollama management on the AI page (app/ollama_manager.py).
    # allow_install lets an admin install Ollama as a system service from the
    # web UI; url is Ollama's native API (default http://127.0.0.1:11434, or
    # the DAYGLE_OLLAMA_URL environment variable).
    "ollama": {"allow_install": True},
    "ai": {
        "enabled": True,
        "backend": "onnx",
        "device": "auto",
        "confidence": 0.45,
        "iou_threshold": 0.45,
        "input_size": 640,
        # Mirrors app.ai_settings.default_model_path(); the two are pinned
        # together by tests so the declared default can only change in one
        # place (app.ai_settings._DEFAULT_MODEL).
        "model_path": "models/yolo26n.onnx",
        "labels_path": "models/coco.names",
        "gpu_mem_limit": 0,
    },
    "alerts": {
        "enabled": True,
        "email": {
            "enabled": False,
            "host": "",
            "port": 587,
            "username": "",
            "password": "",
            "from_address": "",
            "use_tls": True,
            "use_ssl": False,
            # Verify the mail server's certificate; off only for a relay with
            # a self-signed certificate (Settings > Email Delivery).
            "verify_tls": True,
        },
        "push_notification": {
            "enabled": False,
            "server_url": "https://ntfy.sh",
            "topic": "",
            "priority": "default",
            "username": "",
            "password": "",
        },
        "rules": [],
    },
    "recording": {
        "pre_event_seconds": 10,
        "post_event_seconds": 15,
        "extension_step_seconds": 45,
        "max_clip_seconds": 300,
        "format": "mp4",
        "chunk_duration_seconds": 3600,
        "retention_days": 14,
        "max_storage_gb": 20,
        "auto_purge_enabled": True,
    },
    "auth": {
        "enabled": True,
        "session_timeout_hours": 12,
        "max_login_attempts": 5,
        "lockout_minutes": 15,
        "cookie_name": "daygle_session",
        "rate_limit_max_attempts": 5,
        "rate_limit_window_seconds": 60,
        "rate_limit_base_delay": 2.0,
        "rate_limit_max_delay": 300.0,
        # Direct peer IPs (or CIDRs-as-equal-list) whose X-Forwarded-For
        # header is honoured. Defaults to loopback so a localhost dev
        # server trusts XFF produced by its own reverse proxy while any
        # other deployment (Docker bridge, LAN, public) must explicitly
        # add the reverse-proxy IP here to avoid client-side IP spoofing.
        "trusted_proxies": ["127.0.0.1", "::1"],
    },
    "storage": {
        "data_dir": "data",
        "database": "data/daygle_ai_camera.sqlite3",
        "snapshots_dir": "data/snapshots",
        "events_dir": "data/events",
        "recordings_dir": "data/recordings",
    },
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a recursive merge without mutating either input dictionary.

    A YAML section written with no value (``server:``) loads as ``None``.
    Treat that as "use the defaults for this section" instead of replacing
    the default mapping with ``None`` and crashing later readers.
    """
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if value is None and isinstance(merged.get(key), dict):
            continue
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def load_settings(path: str | Path | None = None) -> dict[str, Any]:
    """Load YAML settings, falling back to defaults when no config file exists.

    The DAYGLE_CONFIG environment variable is honored so systemd installations can
    keep mutable configuration in /etc while the application runs from /opt.
    """
    config_source = path if path is not None else os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_PATH
    config_path = Path(config_source)
    if not config_path.exists():
        return copy.deepcopy(DEFAULT_CONFIG)

    with config_path.open("r", encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}

    if not isinstance(loaded, dict):
        raise ValueError(f"Configuration file must contain a YAML mapping: {config_path}")

    return deep_merge(DEFAULT_CONFIG, loaded)


def config_file_path() -> Path:
    return Path(os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_PATH)
