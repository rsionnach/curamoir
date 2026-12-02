"""The R5 gate's lens files and their loader (cm-8ap.29, spec R5-R2, R5-R55).

Each round-1 reviewer is given one lens: a Markdown file under ``lenses/``
holding its review criteria and the findings contract it must end on. The
file starts with a small YAML header the gate reads (the lens's spelling,
whether the scheduled review job runs it by default, the target types it
applies to, its tier, whether it is blocking), and the rest is the text sent
to the reviewer, header removed.

Two things are held here rather than left to the files being right:

- The header is read with ``config.safe_load_unique``, so a repeated key is
  refused, and an unknown or missing key is a LensError. A typo such as
  ``tiers:`` would otherwise be a silently absent setting.
- The tier is a NAME, ``deep`` or ``cheap``, never a model id (R5-R55): which
  model a tier means is config's (``models``), and a lens file that named one
  would pin it past a config change.

``blocking`` is informational. Whether a lens blocks is ``gate.blocking``'s
decision, not the file's, so nothing reads this field to decide anything.

The loader checks the contract only for its heading and its lens literal. That
the four contracts agree word for word is a test (tests/test_gate_lenses.py),
since the loader sees one file at a time.

Syntax that imports on 3.9, like the rest of ``gate``.
"""

import re
from dataclasses import dataclass

from curamoir import plugin_files
from curamoir.config import RefusedYAMLError, safe_load_unique

#: The round-1 lens set (R5-R2), in the spelling of the spec's findings
#: contract: ``edge_cases``, not ``edge-cases``.
LENS_NAMES = ("correctness", "edge_cases", "provenance", "clarity")

TIERS = ("deep", "cheap")

KEYS = ("name", "default", "targets", "tier", "blocking")

CONTRACT_HEADING = "## Output contract"

# A tier that names a model (claude-opus-5, gpt-5, opus-4-1) rather than a tier.
_MODEL_ID = re.compile(r"claude|gpt|opus|sonnet|haiku|gemini|\d", re.IGNORECASE)

# The two places a contract names its lens: the example line and the
# sentence that says it is always that lens.
_EXAMPLE_LENS = re.compile(r'R5-FINDINGS: \[\{"lens": "([^"]*)"')
_ALWAYS_LENS = re.compile(r'`lens` is always `"([^"]*)"`')


class LensError(ValueError):
    """A lens file the gate cannot use; the message says which and why."""


@dataclass(frozen=True)
class Lens:
    name: str
    default: bool
    targets: tuple
    tier: str
    blocking: bool
    #: The text sent to the reviewer: the file with its header removed.
    body: str


def load(name, root=plugin_files.LENSES):
    if name not in LENS_NAMES:
        raise LensError(f"unknown lens {name!r}: the lenses are {', '.join(LENS_NAMES)}")
    path = root / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as unreadable:
        raise LensError(f"lens {name!r}: cannot read {path}: {unreadable}") from unreadable
    header, body = _split(name, text)
    fields = _fields(name, header)
    _check_contract(name, body)
    return Lens(name=name, default=fields["default"], targets=tuple(fields["targets"]),
                tier=fields["tier"], blocking=fields["blocking"], body=body)


def load_all(names=LENS_NAMES, root=plugin_files.LENSES):
    return {name: load(name, root) for name in names}


def _split(name, text):
    """The header text and the body of a lens file, line endings made LF so
    the contract check sees what the header check did."""
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[0] != "---":
        raise LensError(f"lens {name!r}: the file does not start with a `---` header line")
    for index in range(1, len(lines)):
        if lines[index] == "---":
            return "\n".join(lines[1:index]), "\n".join(lines[index + 1:])
    raise LensError(f"lens {name!r}: the header has no closing `---` line")


def _fields(name, header):
    try:
        fields = safe_load_unique(header)
    except RefusedYAMLError as refused:
        raise LensError(f"lens {name!r}: header refused: {refused}") from refused
    except Exception as malformed:
        raise LensError(f"lens {name!r}: header is not YAML: {malformed}") from malformed
    if not isinstance(fields, dict):
        raise LensError(f"lens {name!r}: the header is not a mapping of keys")
    unknown = sorted(str(key) for key in fields if key not in KEYS)
    if unknown:
        raise LensError(f"lens {name!r}: unknown header key(s) {', '.join(unknown)}")
    missing = [key for key in KEYS if key not in fields]
    if missing:
        raise LensError(f"lens {name!r}: missing header key(s) {', '.join(missing)}")
    if fields["name"] != name:
        raise LensError(f"lens {name!r}: header name is {fields['name']!r}, not the file's")
    for key in ("default", "blocking"):
        if not isinstance(fields[key], bool):
            raise LensError(f"lens {name!r}: `{key}` must be true or false")
    targets = fields["targets"]
    if (not isinstance(targets, list) or not targets
            or not all(isinstance(item, str) and item for item in targets)):
        raise LensError(f"lens {name!r}: `targets` must be a non-empty list of target types")
    tier = fields["tier"]
    if not isinstance(tier, str):
        raise LensError(f"lens {name!r}: `tier` must be a tier name")
    if _MODEL_ID.search(tier):
        raise LensError(f"lens {name!r}: tier {tier!r} looks like a model id; "
                        f"name a tier ({', '.join(TIERS)}) and let config pick the model")
    if tier not in TIERS:
        raise LensError(f"lens {name!r}: tier {tier!r} is not one of {', '.join(TIERS)}")
    return fields


def _check_contract(name, body):
    lines = body.split("\n")
    if CONTRACT_HEADING not in lines:
        raise LensError(f"lens {name!r}: no `{CONTRACT_HEADING}` section")
    contract = "\n".join(lines[lines.index(CONTRACT_HEADING):])
    named = _EXAMPLE_LENS.findall(contract) + _ALWAYS_LENS.findall(contract)
    if not named:
        raise LensError(f"lens {name!r}: the output contract does not name its lens")
    wrong = sorted({literal for literal in named if literal != name})
    if wrong:
        raise LensError(f"lens {name!r}: the output contract names lens "
                        f"{', '.join(map(repr, wrong))}")
