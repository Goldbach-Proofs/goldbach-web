r"""Layer 1: versioned textual fingerprints for candidate-duplicate hints.

Deliberately conservative. Fingerprints are grouping hints for reviewers; they
are never task IDs, never written to the catalogue, and a fingerprint match is
reported at level `unknown`, not as any form of equivalence.

Rule history (NORMALIZER_VERSION in ../__init__.py):
  1.0.0  R1 whitespace collapse, R2 fullwidth punctuation -> ASCII.
         No Unicode letter folding: NFKC would map (R) to R, conflating
         distinct Lean identifiers, so letter folding is deliberately absent.
         No bracket rewriting: brackets change grouping, and dropping them is
         not a safe textual operation.

The digit-masked fingerprint (token_pattern) mirrors the numeric token filter
already inside register() (deploy/reductions.py, numeric_pattern): tokens are
`\w+|[^\w\s]`, ASCII decimal tokens masked to None. A masked match is the
`token-pattern` check level. It can conflate statements that differ only in
numbers (x^2 <= 4 vs x^3 <= 4); that is why it, too, is only a hint.
"""

import hashlib
import re
import unicodedata

from . import NORMALIZER_VERSION

# Fullwidth forms used by some statement sources; mapped to their ASCII twins.
_FULLWIDTH_TABLE = {
    0xFF08: "(", 0xFF09: ")", 0xFF1A: ":", 0xFF1B: ";", 0xFF0C: ",",
    0xFF0E: ".", 0xFF1C: "<", 0xFF1E: ">", 0xFF1D: "=", 0xFF0B: "+",
    0xFF0A: "*", 0xFF03: "#", 0xFF3B: "[", 0xFF3D: "]", 0xFF5B: "{",
    0xFF5D: "}", 0xFF01: "!", 0xFF1F: "?", 0xFF5C: "|", 0xFF5E: "~",
    0x3000: " ",
}

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def normalize(text, version=NORMALIZER_VERSION):
    """Return (fingerprint, rules) for the fixed rule set of `version`.

    The original statement is never modified or replaced; callers keep it and
    hash it separately if they need the raw digest.
    """
    if version != NORMALIZER_VERSION:
        raise ValueError(f"unsupported normalizer version {version!r}")
    rules = []
    out = unicodedata.normalize("NFC", text)
    if out != text:
        rules.append("nfc")
        text = out
    translated = text.translate(_FULLWIDTH_TABLE)
    if translated != text:
        rules.append("fullwidth-punct")
        text = translated
    collapsed = re.sub(r"\s+", " ", text).strip()
    if collapsed != text:
        rules.append("whitespace-collapse")
        text = collapsed
    return hashlib.sha256(text.encode("utf-8")).hexdigest(), tuple(rules)


def token_pattern(text):
    """Digit-masked token tuple, mirroring register()'s numeric_pattern."""
    tokens = _TOKEN_RE.findall(text)
    return tuple(
        None if t.isascii() and t.isdecimal() else t for t in tokens
    )


def token_fingerprint(text):
    """Fingerprint of the digit-masked token stream (token-pattern level)."""
    return hashlib.sha256(
        repr(token_pattern(text)).encode("utf-8")
    ).hexdigest()


def group_by_fingerprint(statements):
    """Group (item_id, statement) pairs by normalized fingerprint.

    Returns {fingerprint: [item_id, ...]}; groups of size >= 2 are candidate
    duplicates. Same-normalizer-version inputs only.
    """
    groups = {}
    for item_id, statement in statements:
        fp, _ = normalize(statement)
        groups.setdefault(fp, []).append(item_id)
    return {fp: ids for fp, ids in sorted(groups.items()) if len(ids) >= 2}


def group_by_token_pattern(statements):
    """Group (item_id, statement) pairs by digit-masked token fingerprint.

    Groups are raw masked matches over every statement. Members that also
    share a plain fingerprint are deliberately NOT excluded here: dropping
    whole members would also drop their numeric variants — the very pairs the
    masked layer exists for. The caller applies priority per pair
    (exact > fingerprint > token-pattern) and filters plain-matching pairs
    itself.
    """
    groups = {}
    for item_id, statement in statements:
        fp = token_fingerprint(statement)
        groups.setdefault(fp, []).append(item_id)
    return {fp: ids for fp, ids in sorted(groups.items()) if len(ids) >= 2}
