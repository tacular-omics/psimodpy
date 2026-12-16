"""Pin the bundled parser output and tie-breaks on small OBO inputs."""

import dataclasses
import hashlib
import json
import warnings
from importlib.resources import files

from psimodpy import parse_obo
from psimodpy.models import PsiModEntry


def test_bundled_parser_digest():
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        db = parse_obo(files("psimodpy.data").joinpath("PSI-MOD.obo"))

    assert len(db) == 2116
    assert sum(not entry.is_obsolete for entry in db) == 1971
    fields = [field.name for field in dataclasses.fields(PsiModEntry)]
    # Public iteration preserves the insertion order used for the original digest.
    rows = [[repr(getattr(entry, field)) for field in fields] for entry in db]
    payload = json.dumps(
        {
            "fields": fields,
            "rows": rows,
            "header": list(db.header_lines),
            "raw": list(db.raw_stanza_lines),
            "warnings": [str(w.message) for w in recorded],
        },
        sort_keys=True,
    )
    digest = hashlib.sha256(payload.encode()).hexdigest()
    # Golden value for the bundled PSI-MOD.obo as parsed before the #120 dispatch rewrite. It
    # pins the parser AND the data, so it changes legitimately in two cases only:
    # - a refresh of src/psimodpy/data/PSI-MOD.obo (the 2116 / 1971 counts above move too), or
    # - a PsiModEntry field added, removed or reordered.
    # Then regenerate it from a commit whose parser logic is unchanged: run this test, check that
    # the counts and the failure are explained by the data or field change alone, and paste the
    # new digest printed below. A mismatch with neither change is a parser regression.
    assert digest == "72e08ba73e0c873294766604413348fca48d57f5c88ecc6a385b5f84657de3de", f"new digest: {digest}"


def test_duplicate_names_and_repeated_xrefs(tmp_path):
    path = tmp_path / "duplicates.obo"
    path.write_text(
        "[Term]\nid: MOD:00001\nname: shared\nis_obsolete: true\nreplaced_by: MOD:00002\n\n"
        '[Term]\nid: MOD:00002\nname: Shared\nxref: Smiles: "CCO"\n'
        'xref: Unimod: "214"\nxref: Unimod: "889"\nxref: Unimod: "214"\nxref: Unimod: "915"\n\n'
        "[Term]\nid: MOD:00003\nname: shared\n",
        encoding="utf-8",
    )
    db = parse_obo(path)
    assert db[1].is_obsolete
    assert db[1].replaced_by == (2,)
    assert db.get_by_name("shared") is db[2]
    assert db[2].xref_smiles == "CCO"
    assert db[2].xref_unimod == "915"
    assert db[2].xrefs_unimod == ("214", "889", "915")


def test_unhandled_tag_warning_order(tmp_path):
    path = tmp_path / "unknown.obo"
    path.write_text(
        "[Term]\nid: MOD:00001\nname: example\nconsider: first\nother: second\nconsider: third\n",
        encoding="utf-8",
    )
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        db = parse_obo(path)
    assert db[1].name == "example"
    assert [str(w.message) for w in recorded] == [
        f"{path}: 2 unrecognised 'consider:' line(s) dropped; first at line 4: 'consider: first'",
        f"{path}: 1 unrecognised 'other:' line(s) dropped; first at line 5: 'other: second'",
    ]
