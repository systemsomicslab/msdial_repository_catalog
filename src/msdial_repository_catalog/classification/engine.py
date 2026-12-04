"""Per-field rules (design section 4.3): evidence in, one resolution per field out.

The extractors (extractors.py) turn a study's stored payload into Evidence records; this module
adds the derived evidence the rules allow, resolves each field and returns the classification.
Nothing here reads a database or a repository service, and nothing writes.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from .evidence import Evidence, LEVELS, RULE_VERSION, UNIT_LEVELS, Resolution, resolve, single_value
from .vocabulary import (
    HIGH_RESOLUTION_CLASSES,
    TARGETED_ACQUISITION,
    acquisition_in_text,
    text_of,
)

FIELDS: tuple[str, ...] = (
    "separation",
    "chromatography",
    "acquisition_mode",
    "ion_mode",
    "instrument",
    "instrument_class",
    "fragmentation",
    "ion_mobility",
    "target_omics",
    "untargeted",
)


class EvidenceSet:
    """Collects evidence for one unit, one record per (field, level, source field, raw value,
    canonical value, rule), with a count of the rows that said it."""

    def __init__(self) -> None:
        self._items: dict[tuple[Any, ...], Evidence] = {}

    def add(
        self,
        field: str,
        level: str,
        source: str,
        source_field: str,
        raw_value: object,
        values: Iterable[str] | None,
        rule_id: str,
        *,
        excludes: tuple[str, ...] = (),
        keep_unmapped: bool = True,
    ) -> None:
        raw = " ".join(str(raw_value or "").split())
        if not raw:
            return
        canonical = sorted(set(values or ()))
        if not canonical and not excludes:
            if not keep_unmapped:
                return
            canonical_values: list[str | None] = [None]
        else:
            canonical_values = list(canonical) or [None]
        for value in canonical_values:
            key = (field, level, source, source_field, raw, value, rule_id, excludes)
            existing = self._items.get(key)
            if existing is None:
                self._items[key] = Evidence(field, level, source, source_field, raw, value, rule_id, excludes=excludes)
            else:
                self._items[key] = Evidence(
                    field, level, source, source_field, raw, value, rule_id,
                    excludes=excludes, count=existing.count + 1,
                )

    def extend(self, items: Iterable[Evidence]) -> None:
        for item in items:
            self._items[(item.field, item.level, item.source, item.source_field, item.raw_value,
                         item.canonical_value, item.rule_id, item.excludes)] = item

    def items(self) -> list[Evidence]:
        return list(self._items.values())


# ---------------------------------------------------------------------------------------------
# How values at one level combine.

def _combine_ion_mode(values: set[str]) -> str | None:
    if 'Switching' in values and values <= {'Positive', 'Negative', 'Both', 'Switching'}:
        return 'Switching'
    if values <= {"Positive", "Negative", "Both"}:
        if "Both" in values or {"Positive", "Negative"} <= values:
            return "Both"
        return single_value(values)
    return single_value(values)


def _combine_omics(values: set[str]) -> str | None:
    if values <= {"Lipidomics", "Metabolomics", "Both"}:
        if "Both" in values or {"Lipidomics", "Metabolomics"} <= values:
            return "Both"
    return single_value(values)


def _combine_chromatography(values: set[str]) -> str | None:
    if "Mixed mode" in values and values <= {"Mixed mode", "HILIC", "Ion exchange", "Reversed phase"}:
        return "Mixed mode"
    return single_value(values)


def _combine_separation(values: set[str]) -> str | None:
    # MALDI and other imaging sources have no chromatography: "None (Direct infusion)" beside
    # ms_type MALDI is the same statement.
    if values == {"DI-MS", "MALDI/imaging"}:
        return "MALDI/imaging"
    return single_value(values)


def _combine_instrument_class(values: set[str]) -> str | None:
    # Hybrids name two analyzers: a QTRAP is a triple quadrupole with a linear ion trap, an LTQ
    # Orbitrap or LTQ-FT an ion trap in front of a Fourier-transform analyzer.
    if values == {"QqQ", "ion trap"}:
        return "QqQ"
    if values == {"FT", "ion trap"}:
        return "FT"
    return single_value(values)


def _combine_acquisition(values: set[str]) -> str | None:
    if 'Mixed' in values:
        return 'Mixed'
    reduced = set(values)
    if "MRM" in reduced:
        reduced.discard("SRM")
    if reduced & {"SWATH", "AIF"}:
        reduced.discard("DIA")
    return single_value(reduced)


def _instrument_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text_of(name))


def _combine_instrument(values: set[str]) -> str | None:
    keys = {_instrument_key(value) for value in values}
    if len(keys) == 1:
        return sorted(values, key=len)[-1]
    # "Q Exactive" and "Thermo Scientific Q Exactive" name the same instrument.
    ordered = sorted(keys, key=len)
    if all(ordered[0] in key for key in ordered):
        return sorted(values, key=len)[-1]
    return None


COMBINE = {
    "separation": _combine_separation,
    "instrument_class": _combine_instrument_class,
    "ion_mode": _combine_ion_mode,
    "target_omics": _combine_omics,
    "chromatography": _combine_chromatography,
    "acquisition_mode": _combine_acquisition,
    "instrument": _combine_instrument,
}

UNKNOWN = {"untargeted": "unknown", "instrument": ""}


# ---------------------------------------------------------------------------------------------
# Study sentences that name this unit's instrument.

_VENDOR_WORDS = frozenset({
    "thermo", "fisher", "scientific", "agilent", "technologies", "waters", "sciex", "ab", "shimadzu",
    "bruker", "leco", "jeol", "corporation", "corp", "co", "inc", "ltd", "system", "systems", "mass",
    "spectrometer", "spectrometry", "ms", "with", "and", "the", "usa", "japan", "germany", "uk",
    "lc", "gc", "hplc", "uhplc", "uplc", "series", "instrument", "instruments", "model", "high",
    "resolution", "quadrupole", "time", "flight", "of", "tof", "qtof", "ion", "trap", "plus", "hf",
})
_MODEL_WORDS = frozenset({
    "exactive", "orbitrap", "exploris", "fusion", "lumos", "tripletof", "zenotof", "qtrap", "xevo",
    "synapt", "vion", "timstof", "impact", "maxis", "pegasus", "tsq", "ltq", "astral", "solarix",
})


def instrument_tokens(names: Iterable[str]) -> set[str]:
    """Distinctive tokens of instrument names: a model word or a token carrying a digit."""
    tokens: set[str] = set()
    for name in names:
        for token in re.split(r"[^a-z0-9+\-]+", text_of(name)):
            token = token.strip("-+")
            if len(token) < 3 or token in _VENDOR_WORDS:
                continue
            if token in _MODEL_WORDS or (re.search(r"\d", token) and re.search(r"[a-z]", token) or re.fullmatch(r"\d{4}", token)):
                tokens.add(token)
    return tokens


def sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.;!?])\s+|\n+", str(text or "")) if part.strip()]


def study_text_acquisition(
    evidence: EvidenceSet, source: str, source_field: str, text: str, instrument_names: Iterable[str],
) -> None:
    """Acquisition from study text, read only in a sentence that names this unit's instrument.

    A study's text describes every analysis it holds, so an acquisition word in it is not about
    this unit unless the sentence names this unit's instrument ("SRM 1950 was analysed on a Q
    Exactive in DDA mode"). MS-DIAL's name and reference materials are removed first.
    """
    tokens = instrument_tokens(instrument_names)
    if not tokens:
        return
    for sentence in sentences(text):
        words = set(re.split(r"[^a-z0-9+\-]+", text_of(sentence)))
        if not tokens & words:
            continue
        # A study's "full scan" sentence describes the survey scan as often as an MS1-only run, and
        # the MS/MS that follows it is usually in the next sentence; only a unit field or the raw
        # headers say a unit is MS1-only or product-ion only.
        values = acquisition_in_text(sentence) - {"FullScan", "Product-ion only"}
        if values:
            evidence.add("acquisition_mode", "study_text", source, source_field, sentence, values,
                         "acquisition.study_sentence_names_instrument")


# ---------------------------------------------------------------------------------------------

def classify(
    evidence: Iterable[Evidence],
    *,
    ion_mobility_view: Mapping[str, Any] | None = None,
) -> dict[str, Resolution]:
    """Resolve every field of one unit from its evidence."""
    collected = EvidenceSet()
    collected.extend(evidence)
    result: dict[str, Resolution] = {}

    def run(field: str) -> Resolution:
        resolution = resolve(
            field, collected.items(), combine=COMBINE.get(field, single_value),
            unknown=UNKNOWN.get(field, "Unknown"),
        )
        result[field] = resolution
        return resolution

    separation = run("separation")
    chromatography = run("chromatography")
    if chromatography.state == "unknown" and separation.state == "decided":
        # GC, CE, direct infusion, imaging and NMR have no LC chemistry to name.
        fill = {"GC-MS": "Not applicable", "CE-MS": "Not applicable", "DI-MS": "Not applicable",
                "MALDI/imaging": "Not applicable", "NMR": "Not applicable", "IC-MS": "Ion exchange"}
        if separation.value in fill:
            collected.add("chromatography", str(separation.level), "classification", "separation",
                          separation.value, {fill[separation.value]}, "chromatography.from_separation")
            run("chromatography")

    acquisition = run("acquisition_mode")
    run("ion_mode")
    run("instrument")
    run("instrument_class")
    run("fragmentation")
    run("target_omics")

    analyzer = result['instrument_class']
    if (acquisition.state == 'unknown' and analyzer.state == 'decided'
            and analyzer.value == 'QqQ' and analyzer.level in UNIT_LEVELS
            and separation.state == 'decided' and separation.value == 'LC-MS'):
        # Targeted eligibility can be inferred; MRM versus SRM versus SIM cannot.
        collected.add('untargeted', str(analyzer.level), 'classification', 'instrument_class',
                      'QqQ', {'false'}, 'untargeted.qqq_targeted_fallback')
        acquisition.note = 'Targeted eligibility inferred from LC-MS QqQ; exact acquisition mode not observed'

    if acquisition.state == "decided" and acquisition.level in UNIT_LEVELS and acquisition.value in TARGETED_ACQUISITION:
        # A unit whose own record says MRM, SRM or SIM is targeted, whatever the study's prose says.
        collected.add("untargeted", str(acquisition.level), "classification", "acquisition_mode",
                      acquisition.value, {"false"}, "untargeted.from_targeted_acquisition")
    if acquisition.state == 'decided' and acquisition.level == 'raw_header':
        if acquisition.value in {'DDA', 'DIA', 'AIF', 'SWATH'}:
            collected.add('untargeted', 'raw_header', 'classification', 'acquisition_mode',
                          acquisition.value, {'true'}, 'untargeted.raw_header_msms')
        elif acquisition.value in {'PRM', 'FullScan', 'Product-ion only'}:
            collected.add('untargeted', 'raw_header', 'classification', 'acquisition_mode',
                          acquisition.value, {'false'}, 'untargeted.raw_header_out_of_scope')
    run("untargeted")

    result["ion_mobility"] = _ion_mobility(ion_mobility_view, result.get("instrument"))
    higher_mobility = [item for item in collected.items()
                       if item.field == 'ion_mobility' and item.level in {'manual', 'raw_header'}]
    if higher_mobility:
        result['ion_mobility'] = resolve('ion_mobility', higher_mobility + result['ion_mobility'].evidence)
    explicit_mobility = [item for item in collected.items() if item.field == 'ion_mobility']
    if explicit_mobility:
        result['ion_mobility'] = resolve('ion_mobility', [*result['ion_mobility'].evidence, *explicit_mobility],
                                         combine=single_value, unknown='Unknown')
    return result


def _ion_mobility(view: Mapping[str, Any] | None, instrument: Resolution | None) -> Resolution:
    """Ion mobility from the unit's own rows, fields and containers (ion_mobility.py, 2026-10-03)."""
    if view is None:
        return Resolution("ion_mobility", "Unknown", None, "unknown", note="no unit view was given")
    from ..ion_mobility import ion_mobility_evidence

    unit_view = dict(view)
    if instrument is not None and instrument.state == "decided" and instrument.value:
        unit_view["instrument"] = instrument.value
    reading = ion_mobility_evidence(unit_view)
    state = reading["state"]
    evidence = [
        Evidence("ion_mobility", "unit_structured" if source != "study_text" else "study_text",
                 "ion_mobility_evidence", source, reading["reason"],
                 {"enabled": "Enabled", "none": "Disabled", "mixed": None, "unknown": None}[state]
                 if source != "study_text" else None,
                 "ion_mobility.unit_evidence")
        for source in reading["sources"] or []
    ]
    summary = {key: reading[key] for key in (
        "state", "source", "sources", "ion_mobility_instruments", "container_formats",
        "rows_with_ion_mobility_evidence", "rows_saying_ion_mobility_off", "study_text_mentions_ion_mobility",
    )}
    if state == "enabled":
        return Resolution("ion_mobility", "Enabled", "unit_structured", "decided", evidence=evidence,
                          note=reading["reason"], candidates=[summary])
    if state == "none":
        return Resolution("ion_mobility", "Disabled", "unit_structured", "decided", evidence=evidence,
                          note=reading["reason"], candidates=[summary])
    if state == "mixed":
        # Option A (2026-10-03): a mixed unit is not excluded at plan time; Interactive's per-file
        # header check and split exclude its mobility inputs.
        return Resolution("ion_mobility", "Unknown", "unit_structured", "contested", evidence=evidence,
                          note="mixed: " + reading["reason"], candidates=[summary])
    return Resolution("ion_mobility", "Unknown", None, "unknown", evidence=evidence,
                      note=reading["reason"], candidates=[summary])


def is_high_resolution(classification: Mapping[str, Resolution]) -> bool:
    resolution = classification.get("instrument_class")
    return bool(resolution and resolution.state == "decided" and resolution.value in HIGH_RESOLUTION_CLASSES)


__all__ = [
    "COMBINE", "EvidenceSet", "FIELDS", "LEVELS", "RULE_VERSION", "classify", "instrument_tokens",
    "is_high_resolution", "sentences", "study_text_acquisition",
]
