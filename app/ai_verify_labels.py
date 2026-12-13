"""Which alerted labels are worth sending to the vision model.

Extracted from ``app/ai_verification.py``. Face and motion alerts are never
verified, and at most ``MAX_LABELS_PER_EVENT`` labels per event are checked,
strongest first. The caller re-imports the names, so the public
``app.ai_verification.<name>`` references do not change.
"""
from __future__ import annotations

import math
from typing import Any

from app.detection_status import GENERIC_TRIGGER_LABELS


# Labels that are never sent to the model: face alerts are identity rules
# (verified by face recognition itself) and motion has no object to check.
_UNVERIFIABLE_LABELS = frozenset(GENERIC_TRIGGER_LABELS | {'face'})

MAX_LABELS_PER_EVENT = 3


def _is_verifiable(alert: dict[str, Any]) -> bool:
    """True when the alert's rule asked for AI verification and it applies."""
    from app.utils import normalize_bool_setting

    if not normalize_bool_setting(alert.get('ai_verify'), False):
        return False
    label = str(alert.get('label') or '').strip().lower()
    if not label or label in _UNVERIFIABLE_LABELS:
        return False
    if alert.get('face_rule_id') or alert.get('face_rule_ids') or alert.get('motion_event'):
        return False
    try:
        confidence = float(alert.get('confidence') or 0.0)
        skip_above = float(alert.get('ai_verify_skip_above', 1.0))
    except (TypeError, ValueError):
        return True
    return not (skip_above < 1.0 and confidence >= skip_above)


def _verify_label(alert: dict[str, Any]) -> str:
    """What the model is asked about for this alert: the rule's group
    (``animal``) when a group rule matched, else the detected label."""
    return str(alert.get('ai_verify_label') or alert.get('label') or '').strip().lower()


def _alert_confidence(alert: dict[str, Any]) -> float:
    try:
        value = float(alert.get('confidence') or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def labels_to_verify(triggered: list[dict[str, Any]]) -> list[str]:
    """Distinct alert labels to ask about, strongest alert first.

    ``ai_required`` alerts come first: they deliver only on the model's yes,
    so one pushed past ``MAX_LABELS_PER_EVENT`` by stronger ordinary alerts
    was dropped without ever being asked. Ordinary alerts past the cap are
    still delivered (unverified), so they lose nothing by going last.
    """
    ordered = sorted(
        (alert for alert in triggered if _is_verifiable(alert)),
        key=lambda alert: (not alert.get('ai_required'), -_alert_confidence(alert)),
    )
    labels: list[str] = []
    for alert in ordered:
        label = _verify_label(alert)
        if label not in labels:
            labels.append(label)
    return labels[:MAX_LABELS_PER_EVENT]
