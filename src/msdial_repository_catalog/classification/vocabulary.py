"""Canonical vocabulary (design section 4.2) and the rules that map one raw value onto it.

Every function here reads ONE value -- a structured field's value, or one piece of text -- and
returns the canonical values it states. None of them joins values from different sources: the
caller records each reading as its own Evidence, at its own level, and the resolver decides.

Text rules remove reference-material tokens ("SRM 1950", "NIST SRM 1950", "SRM1950", "SRM-1957",
"SRM 1849a") before they look for acquisition or targeted words, and remove the name of MS-DIAL
("Mass Spectrometry-Data Independent Analysis software") before they look for DIA.
"""

from __future__ import annotations

import re
from typing import Iterable

# LC-DAD and GC-FID are not mass spectrometry; the MetaboLights adapter names them so that they enter no LC-MS
# or GC-MS selection.
SEPARATION = (
    "LC-MS", "GC-MS", "CE-MS", "IC-MS", "SFC-MS", "DI-MS", "MALDI/imaging", "NMR", "LC-DAD", "GC-FID", "Unknown",
)
CHROMATOGRAPHY = (
    "Reversed phase", "HILIC", "Normal phase", "Ion exchange", "Mixed mode", "Not applicable", "Unknown",
)
ACQUISITION = (
    "DDA", "DIA", "AIF", "SWATH", "PRM", "FullScan", "MRM", "SRM", "SIM", "Product-ion only", "Mixed",
    "Unknown",
)
ION_MODE = ("Positive", "Negative", "Switching", "Both", "Unknown")
INSTRUMENT_CLASS = ("QTOF-type", "FT", "QqQ", "ion trap", "other", "Unknown")
FRAGMENTATION = ("CID/HCD", "EAD", "OAD", "UVPD", "ETD", "Unknown")
ION_MOBILITY = ("Enabled", "Disabled", "Unknown")
TARGET_OMICS = ("Lipidomics", "Metabolomics", "Both", "Unknown")
UNTARGETED = ("true", "false", "unknown")

VOCABULARY: dict[str, tuple[str, ...]] = {
    "separation": SEPARATION,
    "chromatography": CHROMATOGRAPHY,
    "acquisition_mode": ACQUISITION,
    "ion_mode": ION_MODE,
    "instrument_class": INSTRUMENT_CLASS,
    "fragmentation": FRAGMENTATION,
    "ion_mobility": ION_MOBILITY,
    "target_omics": TARGET_OMICS,
    "untargeted": UNTARGETED,
}

TARGETED_ACQUISITION = frozenset({"MRM", "SRM", "SIM"})
UNTARGETED_ACQUISITION = frozenset({"DDA", "DIA", "AIF", "SWATH"})
HIGH_RESOLUTION_CLASSES = frozenset({"QTOF-type", "FT"})


def text_of(value: object) -> str:
    """Casefolded text with underscores read as spaces and runs of whitespace collapsed."""
    return re.sub(r"\s+", " ", re.sub(r"_+", " ", str(value or ""))).strip().casefold()


# ---------------------------------------------------------------------------------------------
# Removed before a rule reads text.

# A NIST STANDARD REFERENCE MATERIAL IS NOT SELECTED REACTION MONITORING (PR #16, 2026-10-28).
# "SRM" followed by a catalogue number is the material: "NIST SRM 1950", "SRM1950", "SRM-1957",
# "NIST-SRM-1950", "SRM 1849a", "SRM(R) 1950". "SRM transitions", "SRM mode", "scheduled SRM" stay,
# and so does "SRM 100 ms", where the number is a dwell time.
REFERENCE_MATERIAL = re.compile(
    r"(?<![a-z0-9])(?:nist[\s_-]*)?srm[\s_]*(?:®|\(r\))?[\s_]*-?[\s_]*\d{3,4}[a-z]?(?![a-z0-9])"
    r"(?![\s_]*(?:(?:ms|msec)(?![\w/-])|transitions?\b|channels?\b))",
    re.IGNORECASE,
)
# MS-DIAL's own name is "Mass Spectrometry-Data Independent Analysis"; a study that used it did not
# thereby acquire DIA data.
_SOFTWARE_NAME = re.compile(
    r"\bms[- ]?dial\b\s*\d*(?:\.\d+)*"
    r"|mass spectrometry[- ]+data[- ]+independent[- ]+analysis(?:\s+software)?"
    r"|data[- ]+independent[- ]+analysis\s+software",
    re.IGNORECASE,
)
# An instrument name is instrument evidence, not separation text: "LCMS-8060", "GCMS-QP2010",
# "LCMS-IT-TOF".
_INSTRUMENT_NAME = re.compile(r"\b(?:lc|gc)ms[- ]?(?:it[- ]?tof|qp\s?\d+\w*|tq\d*\w*|\d{3,5}\w*)", re.IGNORECASE)


def strip_reference_materials(text: str) -> str:
    return REFERENCE_MATERIAL.sub(" ", text)


def strip_software_names(text: str) -> str:
    return _SOFTWARE_NAME.sub(" ", text)


# ---------------------------------------------------------------------------------------------
# Separation.

_SEPARATION_TEXT: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("NMR", re.compile(r"\bnmr\b|nuclear magnetic resonance")),
    ("MALDI/imaging", re.compile(
        r"\bmaldi\b|\bdesi\b|\bir-maldi\b|mass spectrometry imaging|imaging mass spectrometry|\bmsi\b|\bms ?imaging\b"
    )),
    ("GC-MS", re.compile(
        r"\bgc\s*[x×]\s*gc|\bgc[- /]?(?:ms|tof|qtof|q-tof|orbitrap|qqq|ms/ms|itq|fid)|gas chromatograph"
    )),
    ("CE-MS", re.compile(r"\bce[- /]?(?:ms|tof|qtof|q-tof|esi)|capillary electrophoresis|capillary zone electrophoresis")),
    ("IC-MS", re.compile(r"\bic[- /]?(?:ms|ftms|hrms|orbitrap)|\bion chromatograph")),
    ("SFC-MS", re.compile(r"\bsfc\b|supercritical fluid|\bupc2\b|\bucc\b")),
    ("DI-MS", re.compile(
        r"direct[- ]infusion|\bdir\.? ?inf|flow[- ]injection|flow induction|\bfia\b|\bdi[- /]ms\b|infusion[- ]ms"
        r"|shotgun lipidom|\bpesi\b|probe electrospray|\bdart\b|direct analysis in real time|paper spray"
    )),
    ("LC-MS", re.compile(
        r"\b(?:u?hplc|uplc|nano-?lc|rplc|rp-lc|lc)[- /]?(?:q?q?q|q?-?tof|orbitrap|ms|esi|hrms|qtrap)"
        r"|liquid chromatograph|\buhplc\b|\bhplc\b|\buplc\b|\bhilic\b|reversed?[- ]phase"
    )),
)
# In a structured field a bare abbreviation is the technique: chromatography_type "GC", "CE", "LC".
_SEPARATION_BARE: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GC-MS", re.compile(r"^gc\b|\bgc$|\bgc\s+(?:ion trap|qqq|qtof)")),
    ("CE-MS", re.compile(r"^ce\b|\bce$")),
    ("IC-MS", re.compile(r"^ic\b|\bic$|^targeted ic$")),
    ("DI-MS", re.compile(r"^fia\b|^none \(direct infusion\)$|^flow induction")),
    ("LC-MS", re.compile(
        r"^lc\b|^lc$|^(?:reversed?|reverse) ?phase\b|^hilic\b|^normal[- ]phase\b|^ion[- ]pair|^phenyl$"
        r"|^amide$|^isocratic$|^uplc$|^reversed phase/hilic$"
    )),
)


def separation_values(value: object, *, structured: bool) -> set[str]:
    """The separations one value states. `structured` admits bare abbreviations ("GC")."""
    text = _INSTRUMENT_NAME.sub(" ", text_of(value))
    if not text:
        return set()
    found = {name for name, pattern in _SEPARATION_TEXT if pattern.search(text)}
    if structured:
        found |= {name for name, pattern in _SEPARATION_BARE if pattern.search(text)}
    # "LC-DAD-MS" and "LC-MS/MS" are LC; a GC-FID analysis is not mass spectrometry.
    if re.search(r"\bgc[- ]fid\b", text) and "GC-MS" in found and not re.search(r"\bgc[- /]?ms", text):
        found.discard("GC-MS")
    return found


def separation_from_ionization(value: object) -> tuple[set[str], tuple[str, ...]]:
    """(values, excludes) from an ionization field: EI/CI are GC; ESI/APCI are not GC."""
    text = text_of(value)
    if not text:
        return set(), ()
    if re.search(r"\bmaldi\b|\bdesi\b|\bsims\b|gcib|laser desorption", text):
        return {"MALDI/imaging"}, ()
    if re.search(r"\bpesi\b|probe electrospray|\bdart\b|direct analysis in real time|paper spray", text):
        return {"DI-MS"}, ()
    if re.search(r"^ei\b|\bei$|electron (?:impact )?ioni[sz]ation|^ci$|(?<!pressure )chemical ioni[sz]ation|field ioni[sz]ation", text):
        return {"GC-MS"}, ()
    if re.search(r"\besi\b|electrospray|\bapci\b|\bappi\b|\bapi\b|atmospheric pressure|nano ?esi|nanoelectrospray|heated", text):
        return set(), ("GC-MS",)
    return set(), ()


def separation_from_chromatograph(value: object) -> set[str]:
    """The separation a chromatograph's name states, when it states one plainly."""
    text = text_of(value)
    if not text or text in {"missing", "none", "n/a", "-"}:
        return set()
    if re.search(r"gas chromatograph|\bgc\b|\bgc-?\d|\b6890|\b7890|\b8890|\btrace 1310|\bgc-?2010|\bgc-?2030", text):
        return {"GC-MS"}
    if re.search(r"capillary electrophoresis|\bce\b(?! ?ms)|\b7100\b", text):
        return {"CE-MS"}
    if re.search(r"\bupc2\b|\bsfc\b|nexera uc\b|supercritical", text):
        return {"SFC-MS"}
    if re.search(r"\bics-?\d+|ion chromatograph|dionex ics|\bic system", text):
        return {"IC-MS"}
    if re.search(
        r"u?hplc|uplc|nano-?lc|\blc\b|liquid chromatograph|vanquish|acquity|nexera|ultimate|ultimate 3000"
        r"|infinity|\b1290\b|\b1260\b|\b1200\b|\b1100\b|accela|prominence|elute|exion|easy-nlc|micro ?lc",
        text,
    ):
        return {"LC-MS"}
    return set()


# ---------------------------------------------------------------------------------------------
# Chromatography.

def chromatography_from_declared(value: object) -> set[str]:
    """A declared chromatography type ("Reversed phase", "LC_HILIC", "SFC_Normal phase")."""
    text = text_of(value)
    if not text or text in {"unspecified", "other", "n/a", "na", "none", "missing", "-", "unknown"}:
        return set()
    if re.search(r"capillary|fused[- ]?(?:silica|filica)", text):
        return {"Not applicable"}
    found: set[str] = set()
    if re.search(r"mixed[- ]mode", text):
        found.add("Mixed mode")
    if re.search(r"\bhilic\b|hydrophilic interaction|\bamide\b", text):
        found.add("HILIC")
    if re.search(r"revers\w*[- ]?phase|\brp\b|\bods\b|\bc18\b|\bc8\b|ion[- ]pair|\bphenyl\b|pentafluorophenyl|\bpfpp?\b", text):
        found.add("Reversed phase")
    if re.search(r"normal[- ]?phase", text):
        found.add("Normal phase")
    if re.search(r"ion[- ]exchange|anion|cation|exchage|ion chromatography|^targeted ic$|^ic\b", text):
        found.add("Ion exchange")
    if re.search(
        r"^gc$|^ce$|not applicable|direct infusion|flow induction|^fia$|low[- ]polarity|medium[- ]polarity"
        r"|high[- ]polarity|^gc\b|^ce\b",
        text,
    ) and not found:
        found.add("Not applicable")
    return found


_COLUMN_MIXED = re.compile(
    r"mixed[- ]mode|scherzo|intrada|hilic\W?aex|primesep|obelisc|trinity|newcrom|\bwax\b|\bwcx\b"
)
_COLUMN_HILIC = re.compile(
    r"hilic|\bamide\b|\bnh2\b|amino(?:propyl)?\b(?!\s+acid)|\bzic\b|zic-|\bdiol\b|polyhydroxy|\bpoly-?hydroxyethyl"
)
_COLUMN_RP = re.compile(
    r"\bd?c18\b|\bc-18\b|\bc8\b|\bc30\b|\bc4\b|\bt3\b|\bods\b|\bpfpp?\b|\bf5\b|pentafluoro|phenyl|\brp\b|rp-|-rp\b"
    r"|\baq\b|reverse|\bcsh\b|shield rp|polar[- ]?c18|\bec-c18\b|\bsb-c18\b"
)
_COLUMN_ION_EXCHANGE = re.compile(r"ion ?pac|ion[- ]exchange|anion|cation|\bsax\b|\bscx\b|\bas11\b|\bas-?\d{1,2}\b")
_COLUMN_GAS = re.compile(
    r"\b(?:db|hp|rxi|rtx|vf|zb|cp-sil|bpx|tg|dexsil)[- ]?\d+\w*|\binertcap\b|fused[- ]silica|\bdb-wax|\bstabilwax"
)


def chromatography_from_column(value: object) -> set[str]:
    """The chromatography a column's name states (C18, HSS T3, PFP are reversed phase; Amide, ZIC-HILIC
    are HILIC). A name naming two columns states both."""
    text = text_of(value)
    if not text or text in {"missing", "none", "n/a", "-", "not used"}:
        return set()
    if _COLUMN_GAS.search(text):
        return {"Not applicable"}
    text = re.sub(r"\brp-amide\b", "rp", text)
    if _COLUMN_MIXED.search(text):
        return {"Mixed mode"}
    found: set[str] = set()
    if _COLUMN_HILIC.search(text):
        found.add("HILIC")
    if _COLUMN_RP.search(text):
        found.add("Reversed phase")
    if _COLUMN_ION_EXCHANGE.search(text):
        found.add("Ion exchange")
    return found


def chromatography_in_text(value: object) -> set[str]:
    text = text_of(value)
    found: set[str] = set()
    if re.search(r"\bhilic\b|hydrophilic interaction", text):
        found.add("HILIC")
    if re.search(r"revers\w*[- ]phase|\brp[- ]?(?:lc|hplc|uplc)\b|\brplc\b|\bc18\b|\bc8\b|\bc30\b", text):
        found.add("Reversed phase")
    if re.search(r"normal[- ]phase|\bnp[- ]?lc\b", text):
        found.add("Normal phase")
    if re.search(r"mixed[- ]mode", text):
        found.add("Mixed mode")
    return found


# ---------------------------------------------------------------------------------------------
# Acquisition.

_ACQUISITION_TEXT: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("MRM", re.compile(r"\bmrm\b|multiple reaction monitoring|\bsmrm\b")),
    ("SRM", re.compile(r"\bsrm\b|selected reaction monitoring")),
    ("SIM", re.compile(r"\bsim\b(?!-\d)|selected ion monitoring|single ion monitoring")),
    ("PRM", re.compile(r"\bprm\b|parallel reaction monitoring")),
    ("SWATH", re.compile(r"\bswath")),
    ("AIF", re.compile(r"\baif\b|all[- ]ions?[- ]fragmentation|\bms\^?all\b|\bmse\b|\bhdmse\b|\bms\^e\b")),
    ("DIA", re.compile(r"\bdia\b|data[- ]independent")),
    ("DDA", re.compile(
        r"\bdda\b|data[- ]dependent|\bdd[- ]?ms2\b|\bddms\b|auto ?ms/?ms|iterative ?ms/?ms"
        r"|information[- ]dependent|\bpasef\b"
        r"|\btop[- ]?\d+\b[^.;]{0,60}\b(?:ms/?ms|ms2)\b"
    )),
    ("Product-ion only", re.compile(r"product[- ]ion scan")),
    ("FullScan", re.compile(r"full[- ]?(?:ms[- ]+)?scan|\bms1[- ]only\b|\bruns? (?:are |were )?ms1 data\b|\bscan mode\b|^scan$")),
)


def acquisition_in_text(value: object) -> set[str]:
    """The acquisition modes a piece of text names, after removing reference materials and the
    name of MS-DIAL. Within one text, a full scan beside a data-dependent or independent mode is
    that mode's survey scan, SRM beside MRM is the same thing, and DIA beside SWATH or AIF is that
    flavour of DIA."""
    text = strip_software_names(strip_reference_materials(text_of(value)))
    if not text:
        return set()
    found = {name for name, pattern in _ACQUISITION_TEXT if pattern.search(text)}
    if found - {"FullScan"}:
        found.discard("FullScan")
    if "MRM" in found:
        found.discard("SRM")
    if found & {"SWATH", "AIF"}:
        found.discard("DIA")
    return found


def acquisition_from_field(value: object) -> set[str]:
    """A structured acquisition field: MB-POST instrumentMode, an SDRF "Data acquisition method",
    a "Scan m/z range" that says "MRM mode" instead of a range."""
    text = text_of(value)
    if not text or text in {"missing", "none", "n/a", "-"}:
        return set()
    if text == "scan":
        return {"FullScan"}
    if re.search(r"\bpasef\b", text):
        return {"DDA"}
    if re.search(r"selected reaction monitoring chromatogram", text):
        return {"SRM"}
    return acquisition_in_text(text)


# ---------------------------------------------------------------------------------------------
# Ion mode.

def ion_mode_from_field(value: object) -> set[str]:
    """A polarity field: "POSITIVE", "negative scan", "alternating", "Positive and Negative"."""
    text = text_of(value)
    if not text or text in {"unspecified", "none", "missing", "n/a", "-", "unknown"}:
        return set()
    if re.search(r"alternat|switch", text):
        return {"Switching"}
    found: set[str] = set()
    if re.search(r"\bpos(?:itive)?\b|^\+$|\(\+\)", text):
        found.add("Positive")
    if re.search(r"\bneg(?:ative)?\b|^-$|\(-\)", text):
        found.add("Negative")
    if re.search(r"\bboth\b", text):
        found |= {"Positive", "Negative"}
    return found


_NOT_POLARITY = re.compile(
    r"\b(?:negative|positive)\s+(?:control|controls|correlat\w*|regulat\w*|effects?|selection|feedback"
    r"|associat\w*|predictive|charges?d?|samples?|results?|impact|role|staining|cells?)\b"
    r"|\b(?:gram|hiv|false|true|double|triple|er|her2|pr|sero|antibody|culture|test)[- ](?:negative|positive)\b"
)
_POLARITY_IN_CONTEXT = re.compile(
    r"\b(positive|negative|pos|neg)(?:itive|ative)?\s*(?:ion(?:i[sz]ation)?|mode|polarity|esi|electrospray"
    r"|scan|apci|ms)\b"
    r"|\b(?:esi|electrospray(?: ionization)?|ion(?:i[sz]ation)? mode|ion mode|polarity|ionization)\s*[:=(\-]?\s*"
    r"(positive|negative|pos|neg)\b"
    r"|\besi\s*\(?\s*([+\-])(?![a-z])"
    r"|\b(positive|negative)\s+(?:and|&|/|or)\s+(positive|negative)\s*(?:ion|mode|polarit|esi|ionization)"
)
_SWITCHING_TEXT = re.compile(
    r"alternating polarit|polarity[- ]switch|switching polarit|switching between (?:positive|negative)|polarity alternat"
)


def ion_mode_in_text(value: object, *, strict: bool) -> set[str]:
    """Polarities a piece of text names. `strict` (study text) requires an ion-mode context such as
    "negative ion mode" or "ESI(-)"; a short unit label ("HILIC POSITIVE") may name it bare. Neither
    reads "Negative control", "Gram-negative" or "false positive"."""
    text = _NOT_POLARITY.sub(" ", text_of(value))
    if not text:
        return set()
    if _SWITCHING_TEXT.search(text):
        return {"Switching"}
    found: set[str] = set()
    for match in _POLARITY_IN_CONTEXT.finditer(text):
        for word in filter(None, match.groups()):
            found.add("Positive" if word in {"positive", "pos", "+"} else "Negative")
    if not strict:
        for match in re.finditer(r"\b(positive|negative|pos|neg)\b", text):
            found.add("Positive" if match.group(1).startswith("pos") else "Negative")
    return found


_POLARITY_TOKEN = re.compile(r"^(?P<mode>pos|neg)(?:itive|ative)?\d*$", re.IGNORECASE)


_NOT_POLARITY_NEXT = frozenset({"control", "controls", "ctrl", "ctl", "ctrls"})


def file_polarity(name: object) -> str:
    """The polarity a file name states token-wise ("lcorbi_hilic_pos_2_000_aa.raw"), or "".

    "Negative_control_1.raw" names a sample, not a polarity."""
    tokens = [token for token in re.split(r"[^A-Za-z0-9]+", str(name or "")) if token]
    found = {
        match.group("mode").casefold()
        for index, token in enumerate(tokens)
        if (match := _POLARITY_TOKEN.match(token))
        and not (index + 1 < len(tokens) and tokens[index + 1].casefold() in _NOT_POLARITY_NEXT)
    }
    if len(found) != 1:
        return ""
    return "Positive" if found.pop() == "pos" else "Negative"


def file_fragmentation(name: object) -> str:
    tokens = {token.casefold() for token in re.split(r"[^A-Za-z0-9]+", str(name or "")) if token}
    for token, value in (("oad", "OAD"), ("ead", "EAD"), ("uvpd", "UVPD"), ("etd", "ETD")):
        if token in tokens:
            return value
    return ""


# ---------------------------------------------------------------------------------------------
# Instrument.

_CLASS_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("FT", re.compile(
        r"orbitrap|exactive|exploris|fusion|lumos|tribrid|\bid-?x\b|astral|ltq[- ]?ft|ft[- ]?icr|fticr|solarix"
        r"|\bapex\b|\bftms\b|\bitft\b|kingdon|\bq-?e\b(?: ?(?:plus|hf))?|\borbi"
    )),
    ("QTOF-type", re.compile(
        r"tof\b|tof[- /]|q-?tof|tripletof|triple tof|zeno ?tof|\btims|synapt|\bvion\b|xevo g2|\bimpact\b|maxis"
        r"|\bcompact\b|\b65[2-6]\d\b|\b62[23]\d\b|it-?tof|lcms-?9030|lcms-?9050|pegasus|\bx500|time[- ]of[- ]flight"
        r"|\b5600\b|\b6600\b|\b7600\b"
    )),
    ("QqQ", re.compile(
        r"triple[- ]?quad|\bqqq\b|\bqqqms\b|xevo tq|\btq-?s|\btq-?xs|\btqd\b|\btsq\b|q ?trap|quantiva|altis|endura"
        r"|vantage|\b64[1-9]\d\b|lcms-?80[3-6]\d|\bapi ?[2-6]\d00\b|triple stage quadrupole|\bqqq\b"
        r"|sciex (?:4500|5500|6500|7500)\b|\b(?:4500|5500|6500|7500)\+?\s*(?:qtrap|triple)"
    )),
    ("ion trap", re.compile(
        r"ion trap|\bltq\b|\blcq\b|amazon|esquire|\bitq\b|\bhct\b|\bqit\b"
    )),
    ("other", re.compile(
        r"single[- ]?quad|\bquadrupole\b|\bmsd\b|\b59[78]\d\w?\b|qp-?20\d\d|qp\d{4}|\bisq\b|\bsq\b|\bsqd\b|\bmass selective"
    )),
)


def instrument_class(value: object) -> str:
    """The class of an instrument name or analyzer description, or "" when it states none."""
    text = text_of(value)
    if not text or text in {"missing", "none", "n/a", "-", "other", "unspecified", "several", "multiple"}:
        return ""
    for name, pattern in _CLASS_RULES:
        if pattern.search(text):
            return name
    return ""


_VENDORS = (
    ("Thermo Fisher Scientific", r"thermo|exactive|orbitrap|tsq|ltq|exploris|vanquish|lcq|dionex|q-?e\b"),
    ("SCIEX", r"sciex|ab ?sciex|applied biosystems|qtrap|tripletof|triple tof|zeno ?tof|\bx500|\bapi ?\d"),
    ("Waters", r"waters|xevo|synapt|\bvion\b|acquity|micromass|q-?tof premier|\bselect series"),
    ("Agilent", r"agilent|\b6[2-5]\d\d\b|\b59[78]\d\b|\b7890"),
    ("Bruker", r"bruker|timstof|maxis|impact|solarix|\bapex\b|compact|amazon|esquire|micro ?tof"),
    ("Shimadzu", r"shimadzu|lcms-?\d|gcms|nexera|it-?tof"),
    ("LECO", r"leco|pegasus"),
    ("JEOL", r"jeol|accutof"),
)


def instrument_vendor(value: object) -> str:
    text = text_of(value)
    for vendor, pattern in _VENDORS:
        if re.search(pattern, text):
            return vendor
    return ""


def mass_spectrometer_part(value: object) -> tuple[str, str]:
    """(mass spectrometer, chromatograph) from a combined field such as MB-POST's
    "LC, Nexera X2 (Shimadzu Co.); MS, Q Exactive HF (Thermo Fisher Scientific Inc.)"."""
    raw = " ".join(str(value or "").split())
    parts = [part.strip() for part in re.split(r"\s*;\s*|\s*/\s*(?=ms\b)", raw, flags=re.IGNORECASE) if part.strip()]
    ms = chromatograph = ""
    for part in parts:
        label, _, rest = part.partition(",") if re.match(r"^(?:ms|lc|gc|sfc|ce|ic)\s*,", part, re.IGNORECASE) else part.partition(":")
        key = label.strip().casefold()
        if key == "ms" and rest.strip():
            ms = rest.strip()
        elif key in {"lc", "gc", "sfc", "ce", "ic"} and rest.strip():
            chromatograph = rest.strip()
    return (ms or raw), chromatograph


# ---------------------------------------------------------------------------------------------
# Fragmentation, target omics, untargeted.

def fragmentation_from_field(value: object) -> set[str]:
    text = text_of(value)
    if not text or text in {"not applicable", "none", "n/a", "-", "missing"}:
        return set()
    found: set[str] = set()
    if re.search(r"\bcid\b|\bhcd\b|collision[- ]induced|higher[- ]energy|\bcad\b|collisionally", text):
        found.add("CID/HCD")
    if re.search(r"\bead\b|electron[- ]activated", text):
        found.add("EAD")
    if re.search(r"\boad\b|oxygen attachment", text):
        found.add("OAD")
    if re.search(r"\buvpd\b|ultraviolet photodissociation", text):
        found.add("UVPD")
    if re.search(r"\betd\b|electron[- ]transfer", text):
        found.add("ETD")
    return found


_LIPIDOMICS = re.compile(
    r"\blipidom\w*|\blipids\b|\blipid\s+(?:profil\w*|species|class(?:es)?|analysis|identification|annotation"
    r"|panel|quantification|screening|composition)|shotgun lipid"
)
_METABOLOMICS = re.compile(
    r"\bmetabolom\w*|\bmetabonom\w*|\bmetabolites\b|\bmetabolite\s+(?:profil\w*|analysis|identification"
    r"|annotation|panel|quantification|screening|target analysis)|\bmetabolic\s+profil\w*"
)


def omics_in_text(value: object) -> set[str]:
    """Lipidomics or metabolomics named as what was measured. The singular "lipid" in a biology
    phrase ("lipid metabolism") is not evidence; the plural and the -omics words are."""
    text = text_of(value)
    found: set[str] = set()
    if _LIPIDOMICS.search(text):
        found.add("Lipidomics")
    if _METABOLOMICS.search(text):
        found.add("Metabolomics")
    return found


_UNTARGETED_WORDS = re.compile(
    r"\b(?:untargeted|non[- ]?targeted|global metabol\w*|global lipid\w*)\b"
)
_TARGETED_WORDS = re.compile(r"(?<!non-)(?<!non )\b(?:targeted|mrm|srm|sim(?!-\d)|quantitative panel)\b")


def untargeted_in_text(value: object) -> set[str]:
    """"true" for untargeted words ("non-targeted" included), "false" for targeted words after
    reference materials are removed (PR #16), both when a text says both."""
    text = text_of(value)
    found: set[str] = set()
    if _UNTARGETED_WORDS.search(text):
        found.add("true")
    if _TARGETED_WORDS.search(strip_reference_materials(text)):
        found.add("false")
    return found


def untargeted_from_field(value: object) -> set[str]:
    """A structured study-type or measurement-type value: "untargeted analysis", "targeted
    metabolite profiling", "metabolite target analysis"."""
    text = text_of(value)
    found: set[str] = set()
    if _UNTARGETED_WORDS.search(text):
        found.add("true")
    elif re.search(r"\btargeted\b|target analysis", text):
        found.add("false")
    return found


def omics_from_field(value: object) -> set[str]:
    return omics_in_text(value)


def first_nonempty(values: Iterable[object]) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""
