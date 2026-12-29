"""Advisory Lean-level equivalence checks for cut premises (PR3).

Non-blocking review lint. It never changes register()/cut acceptance, task
identity, credits, or proof assembly: every file here is net-new, and nothing
imports the production server modules.

Layering (see docs/advisory-eq.md):
  layer 0  exact statement reuse / numeric token pattern; production-recorded
           duplicate_cut is restated (when the manifest carries it), never
           recomputed by this tool
  layer 1  versioned textual fingerprints -> candidate hints only
  layer 2  Lean kernel probe: Iff.rfl defeq check on elaborated premises
  layer 3  Lean kernel probe: bounded searcher, kernel-checked iff artifact

Only a kernel-checked iff proof (layer 3) may be reported as `iff-proved`, and
`defeq` as definitional equality. Everything else stays `unknown`. There is no
`not-equivalent` verdict anywhere in this tool.
"""

VERSION = "1.2.1"
# Bump when the textual normalizer rules change; fingerprints from different
# versions are never compared with each other.
NORMALIZER_VERSION = "1.0.0"
# Bump when the generated Lean probe files change shape or the searcher script
# changes; proof artifacts name it so replays stay reproducible.
PROBE_VERSION = "1.2.1"
# Schema of the JSON report emitted by run_check.py.
REPORT_SCHEMA = "advisory-eq/report@2"
# Schema of the input manifest (see manifest.py).
MANIFEST_SCHEMA = "advisory-eq/manifest@1"
