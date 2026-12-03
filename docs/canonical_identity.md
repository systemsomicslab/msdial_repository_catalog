# Canonical unit identity (step 2, 0.7.2)

The new identity is the first 20 hex characters of SHA-256 over canonical UTF-8
JSON (sorted keys, no extra whitespace) tagged `repository-unit.v2`.

- Workbench uses repository, accession and analysis ID.
- MetaboLights uses repository, accession and assay filename.
- MetaboBank and MB-POST use repository, accession and the sorted, distinct member
  names. Names retain case; slashes are normalized. Inference values never enter
  the identity. Empty-member placeholders hash the empty set, not their guessed
  acquisition mode, and must not become runnable inputs.
- A Workbench subunit additionally uses its explicit member set. It does not use
  the DDA/DIA label, so correcting a label does not rekey the same files.

The migration helper is only for the **new writable copy**, never the source
Catalog. It creates `unit_alias`, `proposal_alias`, `sample_alias` and `unit_lineage`.
Every old unit has an alias and its original record. A canonical parent that
coalesces several old keys keeps all their proposals, assignments and runs.
Coalesced sample rows keep their original records, attributes and contexts.

Proposal IDs are recomputed once using `class-proposal.v2`, the canonical unit ID,
the original proposal ID, purpose, fields and ordered assignments. The original
ID is a salt preserving distinct approval records, not an inferred field.
For Catalog-saved proposals, the 20-character approved Class digest is the
proposal ID; both old and new forms are recorded. External curated Class digests
are not invented or silently treated as saved proposals. The original ratification JSON and signed manifest
digest remain unchanged. Their approval applies only to the original member set.
Migration **does not authorize subunits**, alter external manifests or ledgers,
or assert that a person approved a newly generated digest.

Legacy run provenance, version numbers and external paths remain historical facts.
The schema-4 builder adds current classification and explicit parent/child links
without overwriting that history. The normal schema-3 Catalog initializer is not
upgraded by this PR; activation remains a separate, author-controlled cutover.

Run tests with `PYTHONPATH=src python -m unittest discover -s tests -t tests`.
