"""Whose samples these are: the species a study declares, and the taxonomy ids it gives for them.

A sample's own organism field is read in context.py. This module adds what only the study record says.

THE STUDY'S SPECIES. Metabolomics Workbench states the species of the study in its summary and seldom
in a sample. One species there is the species of every biological sample, unless the samples' own fields
name another one. Several are not divided over the samples: they are kept on the unit, and a sample has a
species only if its own fields give one, be it an organism field or another that holds one of the study's
names, such as "Host". A sample gets none if its fields or its name say blank, solvent, pool, quality
control or reference, or if its own organism field says something else, such as "none" or "medium".

THE IDS. ISA tables, SDRF and MB-POST put the NCBI taxonomy id beside the organism's name. It goes into
`ontology_id` as "NCBITaxon:9606", if it is one id for one name. A name to which one study gives two
different ids gets none: that happens when a spreadsheet counts 9606, 9607, 9608 down a column. Nor does
a name in KNOWN_IDS that stands beside another species' id: one of the two is wrong, and nothing says which.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from .context import context_category, names_control, normalize_value, organism_state
from .models import ContextAssertion, Evidence, SampleRecord, StudyRecord

STUDY_SPECIES = "study-species"  # the method of the evidence written here
_BETWEEN_SPECIES = re.compile(r"\s*[;,]\s*|(?<!BALB)\s*/\s*|\s+(?:and|&|\+)\s+", re.IGNORECASE)
_NCBI_TAXON = re.compile(r"(?:(?:(?!NCBITaxon)[^\s;,|])*NCBITaxon[/_:])?(\d+)", re.IGNORECASE)  # one, not a list
KNOWN_IDS = {
    "homo sapiens": "9606", "mus musculus": "10090", "rattus norvegicus": "10116", "bos taurus": "9913",
    "sus scrofa": "9823", "gallus gallus": "9031", "drosophila melanogaster": "7227", "arabidopsis thaliana": "3702",
}
# The fields that say what a sample is, where "Standard" is a reference compound and not a diet.
_SAMPLE_KIND = {"organ", "sample_role", "species"}


@dataclass(frozen=True, slots=True)
class StudySpecies:
    """`names` as the study lists them; `complete` is false if the list also says "others" or "mixed"."""

    names: tuple[str, ...] = ()
    complete: bool = False
    source_field: str = ""
    source_value: str = ""
    taxonomy_ids: dict[str, str] = field(default_factory=dict)


def study_species(payload: dict[str, Any]) -> StudySpecies:
    """Read a study's source payload, as an adapter returns it and as the Catalog stores it."""
    metadata = payload.get("repository_metadata")
    if not isinstance(metadata, dict):
        return StudySpecies()
    found: dict[str, set[str]] = {}
    for name, accession in _named_ids(metadata):
        if match := _NCBI_TAXON.fullmatch(normalize_value(accession)):
            found.setdefault(normalize_value(name).casefold(), set()).add(match.group(1))
    ids = {
        name: f"NCBITaxon:{number}" for name, (number, *more) in found.items()
        if not more and ";" not in name and KNOWN_IDS.get(name, number) == number
    }

    summary = metadata.get("summary")
    declared = [
        value for row in (summary if isinstance(summary, list) else [])
        if isinstance(row, dict) and (value := normalize_value(row.get("species")))
    ]
    parts = [part for value in declared for part in _split(value)]
    names = tuple(dict.fromkeys(part for part in parts if organism_state(part) == "organism"))
    return StudySpecies(
        names, all(organism_state(part) for part in parts), "study summary: species", "; ".join(declared), ids
    )


def add_study_species(study: StudyRecord, species: StudySpecies) -> None:
    """Complete the contexts that the samples' own fields gave, and put the study's species on its units."""
    def assertion(name: str, note: str, field_name: str = "", value: Any = "") -> ContextAssertion:
        return ContextAssertion("species", name, name, species.taxonomy_ids.get(name.casefold(), ""), Evidence(
            study.public_url or study.study_id, field_name or species.source_field,
            normalize_value(value) or species.source_value, STUDY_SPECIES, 0.9, note,
        ))

    without = []
    named = {name.casefold() for name in species.names}
    for sample in (sample for unit in study.analysis_units for sample in unit.samples):
        own = [item for item in sample.contexts if item.category == "species"]
        for item in own:
            named.add(item.normalized_value.casefold())
            item.ontology_id = species.taxonomy_ids.get(item.normalized_value.casefold(), "")
        if not own:
            without.append(sample)
    only = species.names[0] if len(named) == 1 and species.names and species.complete else ""
    known = {} if only else {name.casefold(): name for name in species.names}
    for sample in without if only or known else ():
        if _is_control(sample):
            continue
        if only and not _has_organism_field(sample):
            sample.contexts.append(assertion(only, "The only species of the study; not a field of this sample."))
        for field_name, value in sample.attributes.items():
            if name := known.get(normalize_value(value).casefold()):
                sample.contexts.append(assertion(name, "The field holds a species of the study.", field_name, value))
    for unit in study.analysis_units:
        unit.contexts += [assertion(name, "A species the study names for itself.") for name in species.names]


def _has_organism_field(sample: SampleRecord) -> bool:
    return any(
        context_category(name) == "species" and normalize_value(value) for name, value in sample.attributes.items()
    )


def _is_control(sample: SampleRecord) -> bool:
    return names_control(normalize_value(sample.sample_id), describes_sample=True) or any(
        names_control(normalize_value(value), describes_sample=context_category(name) in _SAMPLE_KIND)
        for name, value in sample.attributes.items()
    )


def _split(value: str) -> list[str]:
    """The names in "Homo sapiens; Mus musculus". What stands in brackets belongs to the name before it."""
    brackets: list[str] = []

    def keep(match: re.Match[str]) -> str:
        brackets.append(match.group())
        return f"\0{len(brackets) - 1}\0"

    parts = _BETWEEN_SPECIES.split(re.sub(r"\([^()]*\)", keep, value))
    return [re.sub(r"\0(\d+)\0", lambda match: brackets[int(match.group(1))], part) for part in parts if part]


def _named_ids(metadata: dict[str, Any]) -> Iterator[tuple[Any, Any]]:
    """Every (organism, accession) pair of the stored record."""
    rows = csv.reader(io.StringIO(str(metadata.get("study_table") or "")), delimiter="\t")  # MetaboLights
    header = [name.strip().casefold() for name in next(rows, [])]
    columns = [
        (index, next((near for near in (index + 1, index + 2) if header[near:near + 1] == ["term accession number"]), 0))
        for index, name in enumerate(header) if context_category(name) == "species"
    ]
    for row in rows:
        yield from ((row[name], row[accession]) for name, accession in columns if 0 < accession < len(row))
    for row in metadata.get("sdrf_rows") or []:  # MetaboBank
        yield row.get("Characteristics[organism]"), row.get("Characteristics[taxonomy_id]")
    for details in (metadata.get("raw_file_details") or {}).values():  # MB-POST
        for group in details.get("presets") or []:
            for item in group.get("presets") or []:
                if item.get("key") == "species":
                    yield item.get("value"), item.get("ontologyValue")
