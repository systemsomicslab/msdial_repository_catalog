"""Evidence records, evidence levels and the resolver (design section 3, principles 1 to 3).

A field is decided from the highest evidence level that speaks. Levels are never joined into one
string: each piece of evidence keeps its level, its source and source field, the raw value it read
and the canonical value a named rule made of it. A lower level fills Unknown or is recorded as a
conflict; it never overrides a higher one.

When evidence at the deciding level disagrees, the field is `contested`, with every candidate kept,
if that level describes the unit itself. A study-level disagreement is not a contradiction about
the unit -- a study describes all of its analyses at once -- so the field is then `unknown`, and the
candidates are still listed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Iterable, Sequence

RULE_VERSION = "classification-rules-1.3.0"

LEVELS: tuple[str, ...] = (
    "manual",
    "raw_header",
    "unit_structured",
    "unit_text",
    "study_structured",
    "study_text",
)
UNIT_LEVELS = frozenset(("manual", "raw_header", "unit_structured", "unit_text"))
STUDY_LEVELS = frozenset(("study_structured", "study_text"))

STATES: tuple[str, ...] = ("decided", "contested", "unknown")

_RAW_LIMIT = 240


@dataclass(frozen=True)
class Evidence:
    """One piece of evidence about one field of one unit.

    `canonical_value` is None when the raw value was read and kept but maps to no canonical value
    (an off-vocabulary chromatography such as "Isocratic", an ion mode "UNSPECIFIED"). `excludes`
    names canonical values this evidence rules out without proposing one of its own: an ESI source
    says nothing about LC versus direct infusion, but it is not GC-MS.
    """

    field: str
    level: str
    source: str
    source_field: str
    raw_value: str
    canonical_value: str | None
    rule_id: str
    rule_version: str = RULE_VERSION
    excludes: tuple[str, ...] = ()
    count: int = 1
    confidence: float = 1.0
    decisive: bool = True

    def __post_init__(self) -> None:
        if self.level not in LEVELS:
            raise ValueError(f"Unknown evidence level: {self.level}")
        if not 0 <= self.confidence <= 1:
            raise ValueError('Evidence confidence must be finite and between zero and one')
        raw = " ".join(str(self.raw_value or "").split())
        if len(raw) > _RAW_LIMIT:
            raw = raw[: _RAW_LIMIT - 1] + "…"
        object.__setattr__(self, "raw_value", raw)

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["excludes"] = list(self.excludes)
        if not self.excludes:
            del data["excludes"]
        if self.count == 1:
            del data["count"]
        if self.confidence == 1:
            del data['confidence']
        if self.decisive:
            del data['decisive']
        return data


@dataclass
class Resolution:
    field: str
    value: str
    level: str | None
    state: str
    candidates: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    note: str = ""
    rule_version: str = RULE_VERSION

    def as_dict(self, *, with_evidence: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "value": self.value,
            "level": self.level,
            "state": self.state,
            "rule_version": self.rule_version,
        }
        if self.candidates:
            data["candidates"] = self.candidates
        if self.conflicts:
            data["conflicts"] = self.conflicts
        if self.note:
            data["note"] = self.note
        if with_evidence:
            data["evidence"] = [item.as_dict() for item in self.evidence]
        return data


Combine = Callable[[set[str]], "str | None"]


def single_value(values: set[str]) -> str | None:
    return next(iter(values)) if len(values) == 1 else None


def resolve(
    field_name: str,
    evidence: Iterable[Evidence],
    *,
    combine: Combine = single_value,
    unknown: str = "Unknown",
) -> Resolution:
    """Resolve one field from its evidence by level precedence.

    `combine` reduces the canonical values seen at one level to one value, or returns None when
    they cannot be reconciled (ion mode reduces Positive and Negative to Both; most fields reduce
    only identical values).
    """
    items = [item for item in evidence if item.field == field_name]
    by_level: dict[str, list[Evidence]] = {level: [] for level in LEVELS}
    for item in items:
        by_level[item.level].append(item)

    for index, level in enumerate(LEVELS):
        speaking = [item for item in by_level[level] if item.canonical_value is not None and item.decisive]
        if not speaking:
            continue
        values = {str(item.canonical_value) for item in speaking}
        candidates = _candidates(speaking)
        combined = combine(values)
        if combined is None:
            if level in UNIT_LEVELS:
                return Resolution(
                    field_name, unknown, level, "contested", candidates, [], items,
                    note=f"the {level} evidence disagrees: " + ", ".join(sorted(values)),
                )
            # A study names several values: it describes all of its analyses, not this unit. A
            # lower study level cannot say more about this unit, so the field stays unknown.
            return Resolution(
                field_name, unknown, None, "unknown", candidates, [], items,
                note=f"the {level} evidence names several values for the whole study: "
                + ", ".join(sorted(values)),
            )
        weak_conflicts = [item for item in items if not item.decisive and item.canonical_value is not None
                          and combine({combined, str(item.canonical_value)}) != combined]
        if weak_conflicts and level != 'manual':
            return Resolution(field_name, unknown, 'raw_header', 'contested',
                              candidates + _candidates(weak_conflicts), [], items,
                              note='Low-confidence header evidence conflicts with other evidence; review required')
        # Exclusions at this level or above (an ESI source against GC-MS).
        excluded_by = [
            item for item in items
            if combined in item.excludes and LEVELS.index(item.level) <= index
        ]
        if excluded_by:
            candidates.extend(
                {"value": f"not {combined}", "level": item.level, "source_field": item.source_field,
                 "raw_value": item.raw_value}
                for item in excluded_by
            )
            return Resolution(
                field_name, unknown, level, "contested", candidates, [], items,
                note=f"{combined} at {level} is ruled out by "
                + ", ".join(sorted({f'{item.source_field} {item.raw_value!r}' for item in excluded_by})),
            )
        conflicts = [
            {
                "value": item.canonical_value,
                "level": item.level,
                "source_field": item.source_field,
                "raw_value": item.raw_value,
                "rule_id": item.rule_id,
            }
            for lower in LEVELS[index + 1:]
            for item in by_level[lower]
            if item.canonical_value is not None
            and combine({combined, str(item.canonical_value)}) != combined
        ]
        return Resolution(field_name, combined, level, "decided", candidates, conflicts, items)

    return Resolution(field_name, unknown, None, "unknown", [], [], items)


def _candidates(items: Sequence[Evidence]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for item in items:
        entry = seen.setdefault(
            str(item.canonical_value),
            {"value": item.canonical_value, "level": item.level, "source_fields": [], "count": 0},
        )
        if item.source_field not in entry["source_fields"]:
            entry["source_fields"].append(item.source_field)
        entry["count"] += item.count
    return list(seen.values())
