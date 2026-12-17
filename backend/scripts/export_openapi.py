"""Export deterministic OpenAPI 3.1 JSON schema without touching live storage."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = BACKEND_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def build_openapi_schema() -> dict[str, Any]:
    """Construct the FastAPI OpenAPI document using an inert container stub."""
    from presentation.api.app import create_app
    from presentation.api.schemas import JobEventDTO, PilotImportResponse

    app = create_app(container=object())
    schema: dict[str, Any] = json.loads(json.dumps(app.openapi()))
    components = schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})

    for name, model in (
        ("JobEvent", JobEventDTO),
        ("PilotImportResponse", PilotImportResponse),
    ):
        model_schema = model.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        defs = model_schema.pop("$defs", None)
        if isinstance(defs, dict):
            for def_name, def_schema in defs.items():
                schemas.setdefault(def_name, def_schema)
        schemas[name] = model_schema

    return schema


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export deterministic DigDeeper Local OpenAPI JSON."
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Destination path for openapi.json (writes to stdout if omitted).",
    )
    args = parser.parse_args(argv)

    schema = build_openapi_schema()
    rendered = json.dumps(schema, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
