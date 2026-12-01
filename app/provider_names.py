"""Recognize service labels without guessing whether an unfamiliar person is a doctor."""
from __future__ import annotations

import re
import unicodedata


def _service_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = re.sub(r"[\u064b-\u065f\u0670\u0640\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]", "", text)
    text = text.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه"}))
    return re.sub(r"[\W_]+", " ", text).strip()


_SERVICE_LABELS = {
    _service_key(label) for label in (
        "أشعة", "الأشعة", "أشعة الأسنان", "الأشعة السينية", "أشعة أسنان",
        "استقبال", "الاستقبال", "قسم الاستقبال", "قسم الأشعة", "قسم أشعة الأسنان",
        "عيادة الأشعة", "عيادة أشعة الأسنان", "قسم الأشعة السينية",
        "x-ray", "xray", "x ray", "dental x-ray", "dental xray", "radiology",
        "x-ray department", "radiology department", "reception", "reception department", "front desk",
    )
}


def is_non_doctor_label(value: str) -> bool:
    # Exact normalized labels only: never discard a person because of a missing title or alias.
    return _service_key(value) in _SERVICE_LABELS
