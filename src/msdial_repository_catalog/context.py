from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from .models import ContextAssertion, Evidence, SampleRecord


FIELD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # The first rule that matches wins. The organ names come before "organism", because ISA calls the
    # tissue of a sample "Organism part".
    ("organ", (
        "organ", "organs", "organism part", "body part", "body site", "plant part", "brain region",
        "tissue", "anatomical", "sample source", "biosource",
    )),
    ("species", ("species", "organism", "taxon")),
    ("cell_type", ("cell type", "cell line", "cell subtype", "cell_type")),
    ("disease", ("disease", "diagnosis", "pathology", "health status", "phenotype")),
    ("inflammation", ("inflammation", "inflammatory", "cytokine", "immune activation")),
    ("aging", ("age", "aging", "age group", "developmental stage", "senescence")),
    ("sex", ("sex", "gender")),
    ("genotype", ("genotype", "strain", "gene", "knockout", "mutation")),
    ("intervention", ("treatment", "drug", "diet", "intervention", "exposure", "perturbation")),
    ("time", ("time", "time point", "duration", "sampling time")),
    ("condition", ("condition", "group", "class", "cohort")),
    ("sample_role", ("sample type", "file type", "quality control", "blank")),
)

CONTEXT_VOCABULARY: dict[str, tuple[str, ...]] = {
    "aging": ("aging", "aged", "elderly", "old", "senescence", "senescent"),
    "inflammation": ("inflammation", "inflammatory", "cytokine", "immune activation"),
    "stress": ("stress", "oxidative stress", "starvation", "hypoxia"),
    "development": ("development", "developmental", "differentiation", "maturation"),
    "recovery": ("recovery", "regeneration", "repair", "remission"),
    "nutrition": ("diet", "nutrition", "feeding", "fasting", "starvation"),
    "disease": ("disease", "cancer", "diabetes", "infection", "degeneration"),
}


# WHAT STANDS WHERE AN ORGANISM IS EXPECTED. Repositories ask for the organism of every injection, so a
# blank, a solvent or a reference compound gets an answer too: 3,341 MetaboLights rows say "blank".
# CONTROL is a word that says it in any field, but C57BLKS is a mouse and CAL-27 a cell line; "Standard"
# also names a diet and "Water" a treatment, so REFERENCE is a whole value and is read only in the fields
# that say what a sample is; NO_ORGANISM adds what is no organism in an organism column, such as a
# culture medium. The words come from the values stored in 2026-12.
_CONTROL = re.compile(
    r"(?<![a-z0-9])(?:(?:mtd|media|m)?(?:blanks?|blk)|[biprt]?qcs?|quality controls?|qcpool|poolqc|pooledqc|pool(?:s|ed)?"
    r"|solvents?|conditioning meoh|no cells?|[iq]stds?|(?:external|chemical) st(?:andar)?ds?|nist(?:plasma)?|srm ?\d+"
    r"|calibrat(?:or|ion)s?|cal(?: curve| ?1?\d(?!\d))|(?:ch|hh)ear reference|reference (?:materials?|plasma|serum))"
    r"(?![a-z])"
)
_REFERENCE = re.compile(
    r"(?:[\w%]+ ){0,2}\d*(?:standards?|stds?)\d*(?! (?:diet|chow))(?: .*)?|srm|calibrant(?: .*)?|alkanes?(?: .*)?"
    r"|(?:\w+ ){0,2}reference(?: (?:compounds?|samples?|standards?|mix(?:ture)?|p?\d+)){0,3}"
    r"|water|buffer|pbs(?: buffer)?|acetonitrile|methanol"
)
_NO_ORGANISM = re.compile(
    r"(?:.* )?(?:culture|growth|fresh|spent|unspent|complete|artificial|minimal|blank|cell|sputum|nutrient)"
    r" (?:medium|media|broth)|medium|media|(?:non sample |injection |negative )?control(?: sample| analyte)?"
    r"|chemicals?|matrix|synthetic|simulated data|(?:.* )?enzyme solution|recombinant protein(?: .*)?"
)
_NOT_STATED = re.compile(
    r"\W*|n ?a|none|null|nan|unknown|unidentified|others?|various|mixed|all|not \w+(?: .*)?|missing(?: .*)?"
    r"|species specified in .*"
)


def _words(value: str) -> str:
    return re.sub(r"[\s_./:-]+", " ", value.casefold()).strip()


@lru_cache(maxsize=65536)
def names_control(value: str, *, describes_sample: bool = False) -> bool:
    """Whether a value says that the sample is a blank, solvent, pool, quality control or reference."""
    text = _words(value)
    return bool(_CONTROL.search(text) or (describes_sample and _REFERENCE.fullmatch(text)))


def organism_state(value: str) -> str:
    """What an organism column says: "organism", "control" for no organism, "" when it says nothing."""
    text = _words(value)
    if _NOT_STATED.fullmatch(text):
        return ""
    if names_control(value, describes_sample=True) or _NO_ORGANISM.fullmatch(text):
        return "control"
    return "organism"


def normalize_field_name(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def normalize_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "; ".join(filter(None, (normalize_value(item) for item in value)))
    if isinstance(value, dict):
        return "; ".join(f"{key}={normalize_value(item)}" for key, item in sorted(value.items()))
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value))).strip()


@lru_cache(maxsize=16384)
def context_category(field_name: str) -> str:
    normalized = normalize_field_name(field_name)
    if any(
        token in normalized
        for token in (
            "analyticalcondition", "analytical condition", "chromatography",
            "instrument", "ionization", "collision energy", "fragmentation",
            "acquisition", "mass spectrometry", "scan mode", "mass range",
        )
    ):
        return ""
    for category, names in FIELD_RULES:
        if any(name == normalized or _contains_token(normalized, name) for name in names):
            return category
    return ""


def extract_contexts(
    sample: SampleRecord,
    source: str,
) -> list[ContextAssertion]:
    contexts: list[ContextAssertion] = []
    seen: set[tuple[str, str, str]] = set()
    for field_name, raw_value in sample.attributes.items():
        value = normalize_value(raw_value)
        if not value:
            continue
        category = context_category(field_name)
        note = ""
        if category == "species" and (state := organism_state(value)) != "organism":
            category = "sample_role" if state else ""
            note = "The organism field names no organism."
        if category:
            _append_context(
                contexts, seen, category, value, source, field_name, value, "field-map", 0.95, note
            )
        lowered = value.casefold()
        for vocabulary in _vocabulary(lowered):
            _append_context(
                contexts, seen, "biological_process", vocabulary, source,
                field_name, value, "controlled-vocabulary", 0.8,
            )
    return contexts


def extract_study_topics(study_text: str, source: str) -> list[ContextAssertion]:
    contexts: list[ContextAssertion] = []
    seen: set[tuple[str, str, str]] = set()
    lowered = normalize_value(study_text).casefold()
    for vocabulary in _vocabulary(lowered):
        _append_context(
            contexts, seen, "study_topic", vocabulary, source,
            "title/description", study_text, "study-text", 0.6,
            "Study-level topic; do not treat as a sample assignment without review.",
        )
    return contexts


def context_values(samples: Iterable[SampleRecord]) -> str:
    return " ".join(
        assertion.normalized_value or assertion.value
        for sample in samples
        for assertion in sample.contexts
    )


def _append_context(
    target: list[ContextAssertion],
    seen: set[tuple[str, str, str]],
    category: str,
    value: str,
    source: str,
    field_name: str,
    source_value: str,
    method: str,
    confidence: float,
    note: str = "",
) -> None:
    normalized = normalize_value(value)
    key = (category, normalized.casefold(), field_name.casefold())
    if key in seen:
        return
    seen.add(key)
    target.append(
        ContextAssertion(
            category=category,
            value=value,
            normalized_value=normalized,
            evidence=Evidence(
                source=source,
                source_field=field_name,
                source_value=source_value,
                method=method,
                confidence=confidence,
                note=note,
            ),
        )
    )


@lru_cache(maxsize=65536)
def _vocabulary(text: str) -> tuple[str, ...]:
    return tuple(
        name for name, tokens in CONTEXT_VOCABULARY.items() if any(_contains_token(text, token) for token in tokens)
    )


def _contains_token(text: str, token: str) -> bool:
    escaped = re.escape(token.casefold()).replace(r"\ ", r"\s+")
    return bool(re.search(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", text))
