"""Convert explicit, active author overrides to auditable classification evidence."""

import json

from .evidence import Evidence
from .vocabulary import VOCABULARY


def override_evidence(records):
    evidence, unmapped = [], []
    for row in records:
        field = row['field_name']
        if field not in VOCABULARY and field != 'instrument':
            unmapped.append(row['override_id'])
            continue
        raw = json.loads(row['new_value_json'])
        value = ('true' if raw else 'false') if isinstance(raw, bool) else str(raw)
        if field in VOCABULARY and value not in VOCABULARY[field]:
            raise ValueError(f"Non-canonical manual override {row['override_id']} for {field}")
        evidence.append(Evidence(field, 'manual', 'manual_override:' + row['override_id'], field,
                                 row['new_value_json'], value, 'manual.reviewed_override'))
    return evidence, unmapped
