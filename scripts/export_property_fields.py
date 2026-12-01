"""Write the property form's field rules, taken from the API's own validation.

    python scripts/export_property_fields.py

Writes docs/property-fields.json and, when the admin app is next to the backend, its copy.
Run it after changing PropertyCreate; tests/test_property_details.py fails when either file
is out of date.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.schemas.property import property_field_rules  # noqa: E402

BACKEND_COPY = ROOT / "docs" / "property-fields.json"
ADMIN_COPY = ROOT.parent / "pixel-perfect-view/src/features/property/property-fields.json"


def main() -> None:
    content = json.dumps(property_field_rules(), indent=2) + "\n"
    for path in (BACKEND_COPY, ADMIN_COPY):
        if path.parent.is_dir():
            path.write_text(content, encoding="utf-8", newline="\n")
            print("Wrote", path)


if __name__ == "__main__":
    main()
