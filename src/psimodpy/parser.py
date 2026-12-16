"""OBO file parser for PSI-MOD protein modification ontology."""

from __future__ import annotations

import re
import warnings
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from psimodpy.errors import PsimodParseError
from psimodpy.models import (
    AminoAcid,
    Crosslink,
    PsiModEntry,
    Relationship,
    RelationshipType,
    Source,
    Synonym,
    SynonymType,
    TermSpec,
)

if TYPE_CHECKING:
    from psimodpy.database import PsiModDatabase

# Compiled regexes (module-level, compiled once)
_OBO_TRAILING = r'(?:\s*\{(?:[^}"\\]|\\.|"(?:[^"\\]|\\.)*")*\})?(?:\s*!.*)?\s*$'
_IS_OBSOLETE_RE = re.compile(rf"^is_obsolete:\s+(true|false){_OBO_TRAILING}")
# Consume runs of ordinary characters at once, stopping for escaped characters.
_QUOTED = r'[^"\\]*(?:\\.[^"\\]*)*'
_DBXREF_LIST = rf'[^\]"\\]*(?:(?:\\.|"{_QUOTED}")[^\]"\\]*)*'
_DEF_RE = re.compile(rf'^def:\s+"({_QUOTED})"\s+\[({_DBXREF_LIST})\]{_OBO_TRAILING}')
_SYNONYM_RE = re.compile(rf'^synonym:\s+"({_QUOTED})"\s+(\w+)\s+(\S+)\s+\[\]{_OBO_TRAILING}')
_IS_A_RE = re.compile(r"^is_a:\s+MOD:(\d+)")
_REPLACED_BY_RE = re.compile(r"^replaced_by:\s+MOD:(\d+)\s*(?:!.*)?$")
_RELATIONSHIP_RE = re.compile(r"^relationship:\s+(\S+)\s+MOD:(\d+)")
_PLAIN_XREF_RE = re.compile(r'([^:\s]+): "([^"\\]*)"')
_XREF_RE = re.compile(rf'^xref:\s+([^:]+):\s+"({_QUOTED})"{_OBO_TRAILING}')

_OBO_UNESCAPE = {
    "n": "\n",
    "W": " ",
    "t": "\t",
    ":": ":",
    ",": ",",
    '"': '"',
    "\\": "\\",
    "(": "(",
    ")": ")",
    "[": "[",
    "]": "]",
    "{": "{",
    "}": "}",
}


def _unescape_obo(text: str) -> str:
    """Decode OBO 1.2 backslash escape sequences in a single pass."""
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt in _OBO_UNESCAPE:
                out.append(_OBO_UNESCAPE[nxt])
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


_DBXREF_STRUCTURAL_ESCAPES = frozenset({"\\", ",", '"', "{", "}"})
_DBXREF_QUOTED_STRUCTURAL = frozenset({"\\", '"'})
_DBXREF_MOD_STRUCTURAL = frozenset({"\\", '"', "{", "}"})


def _should_preserve_id_ws_escape(text: str, pos: int, chunk_start: int, in_id_part: bool) -> bool:
    r"""Keep \W / \t escaped when decoding it would merge identifier content with separator whitespace."""
    if not in_id_part:
        return False
    n = len(text)

    j = pos
    has_literal_ws = False
    while j > chunk_start:
        if text[j - 1] in (" ", "\t"):
            has_literal_ws = True
            j -= 1
        elif j - 2 >= chunk_start and text[j - 2] == "\\" and text[j - 1] in ("W", "t"):
            bs = 0
            k_bs = j - 3
            while k_bs >= chunk_start and text[k_bs] == "\\":
                bs += 1
                k_bs -= 1
            if bs % 2 == 1:
                break
            j -= 2
        else:
            break
    run_start = j

    k = pos + 2
    while k < n:
        if text[k] in (" ", "\t"):
            has_literal_ws = True
            k += 1
        elif text[k] == "\\" and k + 1 < n and text[k + 1] in ("W", "t"):
            k += 2
        else:
            break
    run_end = k

    at_chunk_start = chunk_start > 0 and run_start == chunk_start
    at_list_start = run_start == 0
    before_sep = run_end < n and text[run_end] in (",", '"', "{")
    at_list_end = run_end == n

    if at_chunk_start or before_sep:
        return True
    if (at_list_start or at_list_end) and has_literal_ws:
        return True
    return False


def _unescape_dbxref_list(text: str) -> str:
    """Decode content escapes in a DBxref citation list while preserving citation syntax."""
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    chunk_start = 0
    in_quotes = False
    in_braces = False
    in_brace_quotes = False
    in_id_part = True
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if in_quotes or in_brace_quotes:
                keep = _DBXREF_QUOTED_STRUCTURAL
            elif in_braces:
                keep = _DBXREF_MOD_STRUCTURAL
            else:
                keep = _DBXREF_STRUCTURAL_ESCAPES
            if nxt in keep or (
                not in_quotes
                and not in_braces
                and nxt in ("W", "t")
                and _should_preserve_id_ws_escape(text, i, chunk_start, in_id_part)
            ):
                out.append(text[i : i + 2])
                i += 2
                continue
            if nxt in _OBO_UNESCAPE:
                out.append(_OBO_UNESCAPE[nxt])
                i += 2
                continue
        if in_braces:
            if ch == '"':
                in_brace_quotes = not in_brace_quotes
            elif ch == "}" and not in_brace_quotes:
                in_braces = False
        elif in_quotes:
            if ch == '"':
                in_quotes = False
        else:
            if ch == '"':
                in_quotes = True
                in_id_part = False
            elif ch == "{":
                in_braces = True
                in_id_part = False
            elif ch == ",":
                chunk_start = i + 1
                in_id_part = True
        out.append(ch)
        i += 1
    return "".join(out)


_XREF_UNIPROT_RE = re.compile(rf'^xref:\s+(uniprot\.ptm):((?:[^\s\\{{!"]|\\.)+){_OBO_TRAILING}')
_SUBSET_SLIM_RE = re.compile(r"^subset:\s+PSI-MOD-slim")


class _Issues:
    """Collects recoverable problems during one parse and reports them as grouped warnings."""

    def __init__(self) -> None:
        self.unknown: dict[tuple[str, str], list[int]] = {}
        self.unrecognised: dict[str, list[tuple[int, str]]] = {}

    def enum_value[E: StrEnum](self, enum: type[E], field: str, value: str, lineno: int) -> E | str:
        """Return ``enum(value)``, or ``value`` itself (recorded for a warning) if it is not a member."""
        try:
            return enum(value)
        except ValueError:
            self.unknown.setdefault((field, value), []).append(lineno)
            return value

    def line(self, key: str, lineno: int, line: str) -> None:
        self.unrecognised.setdefault(key, []).append((lineno, line))

    def warn(self, path: Path | str) -> None:
        for (field, value), lines in self.unknown.items():
            warnings.warn(
                f"{path}: unknown {field} {value!r} kept as a plain string ({len(lines)} occurrence(s), "
                f"first at line {lines[0]}); psimodpy may need an update",
                UserWarning,
                stacklevel=3,
            )
        for key, lines in self.unrecognised.items():
            lineno, text = lines[0]
            warnings.warn(
                f"{path}: {len(lines)} unrecognised {key!r} line(s) dropped; first at line {lineno}: {text!r}",
                UserWarning,
                stacklevel=3,
            )


def _convert[T](convert: Callable[[str], T], value: str, field: str, where: str) -> T:
    try:
        return convert(value)
    except (ValueError, IndexError):
        raise PsimodParseError(f"{where}: malformed {field} {value!r}") from None


def _parse_str_or_none(value: str | None) -> str | None:
    if value is None or value == "none":
        return None
    return value


def _parse_formal_charge(value: str) -> int:
    """Parse '1+' → 1, '2-' → -2."""
    if value.endswith("+"):
        return int(value[:-1])
    if value.endswith("-"):
        return -int(value[:-1])
    return int(value)


def _parse_origin(value: str) -> AminoAcid | Crosslink | None:
    """Parse an Origin xref value into a typed representation.

    - ``"none"`` → ``None``
    - Single letter code → :class:`AminoAcid`
    - Comma-separated, multi-residue, or MOD reference → :class:`Crosslink`
    """
    if value == "none":
        return None
    parts = [p.strip() for p in value.split(",")]
    if len(parts) == 1:
        try:
            return AminoAcid(parts[0])
        except ValueError:
            # MOD:NNNNN reference or unrecognised code
            return Crosslink(sites=(parts[0],))
    return Crosslink(sites=tuple(parts))


def _parse_mod_id(mod_str: str) -> int:
    """Parse 'MOD:NNNNN' to int."""
    if not mod_str.startswith("MOD:"):
        raise ValueError(mod_str)
    return int(mod_str[4:])


_NO_TAG_KEY = "(no tag)"


def _unhandled_key(line: str) -> str | None:
    """Return the warning key for a ``[Term]`` line no rule handled, or None to stay silent.

    None is for a comment line. The OBO 1.4 guide, under Comments: "An OBO file may contain
    any number of lines beginning with ``!``, at any point in the file." - "These lines are
    ignored by parsers." Reporting one would be reporting legal content as lost.

    Otherwise the key is the tag, so lines sharing a tag group into one warning. A line that
    is not tag-shaped - no colon, or something with whitespace in front of the colon - has no
    tag to group by, and keying it by its own text would give one warning per line, which is
    what the grouping exists to avoid; all of those share ``(no tag)``. Leading whitespace is
    stripped first, so an indented ``consider:`` groups with a flush one.
    """
    stripped = line.lstrip()
    if stripped.startswith("!"):
        return None
    tag = stripped.partition(":")[0]
    if ":" not in stripped or not tag or any(ch.isspace() for ch in tag):
        return _NO_TAG_KEY
    return f"{tag}:"


def _build_entry(block: list[tuple[int, str]], path: Path | str, issues: _Issues) -> PsiModEntry | None:
    """Parse the numbered OBO lines of one [Term] block into a PsiModEntry.

    Returns None (with a warning) for a block without an id or name. Raises
    PsimodParseError for a malformed id, mass, charge or remap value.
    """
    entry_id: int | None = None
    name: str | None = None
    definition: str = ""
    definition_ref: str = ""
    synonyms: list[Synonym] = []
    is_a: list[int] = []
    relationships: list[Relationship] = []
    comment: str | None = None
    in_slim_subset: bool = False
    is_obsolete: bool = False
    xrefs: dict[str, tuple[str, int]] = {}
    unimod_xrefs: list[str] = []
    xref_uniprot_ptm: str | None = None
    replaced_by: list[int] = []

    for lineno, line in block:
        tag, sep, value = line.partition(": ")
        if not sep:
            tag = ""
        if tag == "xref":
            # Most xrefs have a plain quoted value and no trailing modifiers.
            m = _PLAIN_XREF_RE.fullmatch(value)
            if m:
                key, xref_val = m.groups()
            elif m := _XREF_RE.match(line):
                key, xref_val = m.group(1), _unescape_obo(m.group(2))
            elif m := _XREF_UNIPROT_RE.match(line):
                # Pre-1.039 unquoted uniprot.ptm form.
                xref_uniprot_ptm = _unescape_obo(m.group(2))
                continue
            else:
                issues.line("xref:", lineno, line)
                continue
            if xref_val:
                xrefs[key] = (xref_val, lineno)
                # Keep distinct Unimod values in source order as well as the last value.
                if key == "Unimod" and xref_val not in unimod_xrefs:
                    unimod_xrefs.append(xref_val)
        elif tag == "id":
            if line.startswith("id: MOD:"):
                token = line[8:].split(maxsplit=1)
                entry_id = _convert(int, token[0] if token else "", "id", f"{path}, line {lineno}")
        elif tag == "name":
            name = _unescape_obo(value)
        elif tag == "def":
            m = _DEF_RE.match(line)
            if m:
                definition = _unescape_obo(m.group(1))
                definition_ref = _unescape_dbxref_list(m.group(2).strip())
            else:
                issues.line("def:", lineno, line)
        elif tag == "synonym":
            m = _SYNONYM_RE.match(line)
            if m:
                value, scope, type_str = _unescape_obo(m.group(1)), m.group(2), m.group(3)
                syn_type = issues.enum_value(SynonymType, "synonym type", type_str, lineno)
                synonyms.append(Synonym(value=value, type=syn_type, scope=scope))
            else:
                issues.line("synonym:", lineno, line)
        elif tag == "is_a":
            m = _IS_A_RE.match(line)
            if m:
                is_a.append(int(m.group(1)))
            else:
                issues.line("is_a:", lineno, line)
        elif tag == "relationship":
            m = _RELATIONSHIP_RE.match(line)
            if m:
                rel_type = issues.enum_value(RelationshipType, "relationship type", m.group(1), lineno)
                relationships.append(Relationship(type=rel_type, target_id=int(m.group(2))))
            else:
                issues.line("relationship:", lineno, line)
        elif tag == "comment":
            comment = _unescape_obo(value)
        elif tag == "replaced_by":
            m = _REPLACED_BY_RE.match(line)
            if m:
                replaced_by.append(int(m.group(1)))
            else:
                issues.line("replaced_by:", lineno, line)
        elif obsolete_match := _IS_OBSOLETE_RE.fullmatch(line):
            # OBO 1.4 permits trailing modifiers and comments on every tag-value pair.
            # Preserve the default-false behavior (including repeated false tags).
            if obsolete_match.group(1) == "true":
                is_obsolete = True
        elif _SUBSET_SLIM_RE.match(line):
            in_slim_subset = True
        else:
            key = _unhandled_key(line)
            if key is not None:
                issues.line(key, lineno, line)

    if entry_id is None or name is None:
        first = block[0][0] if block else 0
        label = f"MOD:{entry_id:05d}" if entry_id is not None else f"name {name!r}"
        missing = "name" if entry_id is not None else "id"
        warnings.warn(
            f"{path}: [Term] at line {first - 1} ({label}) has no {missing}; skipped", UserWarning, stacklevel=3
        )
        return None

    def raw(key: str) -> str | None:
        return xrefs[key][0] if key in xrefs else None

    def where(key: str) -> str:
        return f"{path}, line {xrefs[key][1]} (MOD:{entry_id:05d})"

    def number(key: str) -> float | None:
        value = raw(key)
        if value is None or value == "none":
            return None
        try:
            return float(value)
        except ValueError:
            raise PsimodParseError(f"{where(key)}: malformed {key} {value!r}") from None

    def enum_xref[E: StrEnum](enum: type[E], key: str) -> E | str | None:
        if key not in xrefs:
            return None
        value, lineno = xrefs[key]
        return issues.enum_value(enum, key, value, lineno)

    return PsiModEntry(
        id=entry_id,
        name=name,
        definition=definition,
        synonyms=tuple(synonyms),
        is_a=tuple(is_a),
        relationships=tuple(relationships),
        comment=comment,
        diff_mono=number("DiffMono"),
        diff_avg=number("DiffAvg"),
        diff_formula=_parse_str_or_none(raw("DiffFormula")),
        mass_mono=number("MassMono"),
        mass_avg=number("MassAvg"),
        formula=_parse_str_or_none(raw("Formula")),
        origin=_parse_origin(xrefs["Origin"][0]) if "Origin" in xrefs else None,
        term_spec=enum_xref(TermSpec, "TermSpec"),
        source=enum_xref(Source, "Source"),
        formal_charge=(
            _convert(_parse_formal_charge, xrefs["FormalCharge"][0], "FormalCharge", where("FormalCharge"))
            if "FormalCharge" in xrefs
            else None
        ),
        xref_unimod=raw("Unimod"),
        xref_uniprot_ptm=raw("uniprot.ptm") or xref_uniprot_ptm,
        xref_gnome=raw("GNOme"),
        xref_smiles=raw("Smiles"),
        xref_remap=_convert(_parse_mod_id, xrefs["Remap"][0], "Remap", where("Remap")) if "Remap" in xrefs else None,
        in_slim_subset=in_slim_subset,
        is_obsolete=is_obsolete,
        definition_ref=definition_ref,
        xrefs_unimod=tuple(unimod_xrefs),
        replaced_by=tuple(replaced_by),
    )


def parse_obo(path: Path | str) -> PsiModDatabase:
    """Parse a PSI-MOD OBO file and return a PsiModDatabase.

    Args:
        path: Path to the OBO file (str or Path).

    Returns:
        A PsiModDatabase populated with all parsed entries. Other stanzas are
        preserved in ``raw_stanza_lines`` without interpreting their contents.

    Raises:
        PsimodParseError: for a malformed id, mass, charge or remap value (the message
            names the file, line and entry), and for a file with no ``[Term]`` stanza at
            all, such as an empty file, a plain-text file, an HTML error page or a file
            that holds only a header (the message names the file). Such a file would
            otherwise load as an empty database that answers every lookup with nothing.
        PsimodError: if two terms share an id.

    Recoverable problems are reported with ``warnings.warn`` and do not abort the
    load: a [Term] without an id or name is skipped; an unknown synonym type,
    relationship type, TermSpec or Source is kept as a plain string; and a line
    whose syntax is not recognised, or whose tag no rule handles, is dropped. A
    ``def:``, ``synonym:`` or ``xref:`` line whose quoted value holds an unescaped
    quote is one of those: it is reported and dropped rather than silently truncated
    at the quote. An unhandled tag, such as ``consider:`` or ``property_value:``, is
    reported the same way, one warning per tag, so content psimodpy does not read is
    visible instead of vanishing. A comment line beginning with ``!`` is not reported,
    nor is ``is_obsolete: false``.

    OBO 1.2 escapes are decoded in every value except ``definition_ref``, which keeps
    the escapes that carry citation-list syntax (``\\,`` ``\\"`` ``\\{`` ``\\}``
    ``\\\\``, and ``\\W``/``\\t`` where they stand next to a separator) and decodes
    only the content ones, because the field is one flat string and a decoded ``\\,``
    would be indistinguishable from the comma between two citations. So a
    ``definition_ref`` that is not a citation list, such as ``'DB:a}b'``, comes back
    from a write and a re-parse as its escaped form ``'DB:a\\}b'``, and stays there on
    every later round trip.
    """
    path = Path(path)
    return _parse_obo(path, path)


def _parse_obo(path: Path, shown: Path | str) -> PsiModDatabase:
    """Parse ``path``, naming ``shown`` in every message.

    ``shown`` differs from ``path`` only when a file is parsed under a temporary name, as
    ``download`` does, so that errors name the file the user asked for.
    """
    from psimodpy.database import PsiModDatabase

    issues = _Issues()
    entries: list[PsiModEntry] = []
    header_lines: list[str] = []
    raw_stanza_lines: list[str] = []
    in_raw_stanza = False
    current_block: list[tuple[int, str]] = []
    in_term = False
    past_header = False
    seen_term = False

    def flush() -> None:
        entry = _build_entry(current_block, shown, issues)
        if entry is not None:
            entries.append(entry)

    with path.open(encoding="utf-8") as fh:
        for lineno, raw_line in enumerate(fh, start=1):
            line = raw_line.rstrip("\r\n")

            if line == "[Term]":
                if in_term and current_block:
                    flush()
                seen_term = True
                in_term = True
                in_raw_stanza = False
                past_header = True
                current_block = []
                continue

            if line.startswith("["):
                # End of a term block when another stanza starts
                if in_term and current_block:
                    flush()
                in_term = False
                in_raw_stanza = True
                raw_stanza_lines.append(line)
                past_header = True
                current_block = []
                continue

            if in_term:
                if line == "":
                    # Blank line ends the current block
                    if current_block:
                        flush()
                    in_term = False
                    current_block = []
                else:
                    current_block.append((lineno, line))
            elif in_raw_stanza:
                raw_stanza_lines.append(line)
            elif not past_header:
                header_lines.append(line)

    # Handle last block if file doesn't end with blank line
    if in_term and current_block:
        flush()

    if not seen_term:
        raise PsimodParseError(
            f"{shown}: no [Term] stanza found, so this is not a PSI-MOD OBO file "
            "(an empty file, a plain-text file, an HTML error page or a header-only file?)"
        )

    issues.warn(shown)
    while header_lines and header_lines[-1] == "":
        header_lines.pop()
    return PsiModDatabase(entries, header_lines=tuple(header_lines), raw_stanza_lines=tuple(raw_stanza_lines))
