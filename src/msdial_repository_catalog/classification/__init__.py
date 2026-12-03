"""Evidence-level classification of analysis units (docs/classification_reorganization.md, step 1).

The rule engine the design calls for: canonical vocabulary with raw values kept, evidence records
at five levels that are never joined into one string, a resolver that decides, contests or leaves a
field unknown, and per-repository extractors that read only stored source payloads.

In this release the engine is used only by the read-only `classify-report` command and by tests.
It changes no stored data, no schema, no unit_id and no adapter output.
"""

from .engine import FIELDS, EvidenceSet, classify, is_high_resolution
from .evidence import LEVELS, RULE_VERSION, STATES, Evidence, Resolution, resolve
from .extractors import EXTRACTORS, UnitInput, extract
from .vocabulary import VOCABULARY, strip_reference_materials

__all__ = [
    "EXTRACTORS",
    "FIELDS",
    "LEVELS",
    "RULE_VERSION",
    "STATES",
    "VOCABULARY",
    "Evidence",
    "EvidenceSet",
    "Resolution",
    "UnitInput",
    "classify",
    "extract",
    "is_high_resolution",
    "resolve",
    "strip_reference_materials",
]
