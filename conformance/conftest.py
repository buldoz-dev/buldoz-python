import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The engine's test vectors and specs, vendored (vendor/SOURCES.json).
ENGINE = ROOT / "vendor" / "buldoz"
FIXTURES = ENGINE / "conformance" / "fixtures"
SPECS = ENGINE / "docs" / "specs" / "m0"

# Make `adapter` importable from test modules without packaging the suite.
sys.path.insert(0, str(Path(__file__).resolve().parent))


def load_json(path: Path):
    return json.loads(path.read_text("utf-8"))
