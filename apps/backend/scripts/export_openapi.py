"""Export deterministic OpenAPI schema from the FastAPI app into packages/api-contracts."""

from __future__ import annotations

import json
from pathlib import Path

from workbench.api.app import create_app


def build_openapi_document() -> dict[str, object]:
    app = create_app()
    schema: dict[str, object] = app.openapi()
    return schema


def main() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    out_path = repo_root / "packages" / "api-contracts" / "openapi.json"
    schema = build_openapi_document()
    out_path.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote OpenAPI schema ({len(schema.get('paths', {}))} paths) to {out_path}")


if __name__ == "__main__":
    main()
