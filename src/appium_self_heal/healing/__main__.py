"""Propose a replacement locator for one failed test.

    python -m appium_self_heal.healing test-results/<test-id>

Writes healing.json into the artifact directory and prints it. Exit codes:
0 = a validated replacement was proposed, 1 = no replacement (see status),
2 = not a healing candidate or missing input.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from appium_self_heal.config import config
from appium_self_heal.diagnostics import FAILURE_KIND_LOCATOR_TIMEOUT

EXIT_PROPOSED = 0
EXIT_NOT_HEALED = 1
EXIT_NOT_APPLICABLE = 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m appium_self_heal.healing")
    parser.add_argument("artifact_dir", type=Path, help="test-results/<test-id> directory")
    parser.add_argument(
        "--model", default=config.healing_model, help="LangChain model id (provider:model)"
    )
    args = parser.parse_args(argv)

    failure_path = args.artifact_dir / "failure.json"
    if not failure_path.exists() or not (args.artifact_dir / "page-source.xml").exists():
        print(f"Missing failure.json or page-source.xml in {args.artifact_dir}", file=sys.stderr)
        return EXIT_NOT_APPLICABLE
    failure = json.loads(failure_path.read_text(encoding="utf-8"))
    if failure.get("failure_kind") != FAILURE_KIND_LOCATOR_TIMEOUT:
        print(
            f"Not a healing candidate: failure_kind={failure.get('failure_kind')!r}",
            file=sys.stderr,
        )
        return EXIT_NOT_APPLICABLE
    if args.model.startswith("google_genai:") and not os.getenv("GOOGLE_API_KEY"):
        print("GOOGLE_API_KEY is not set (add it to .env).", file=sys.stderr)
        return EXIT_NOT_APPLICABLE

    from appium_self_heal.healing.agent import heal  # imports LangChain only when needed

    report = heal(args.artifact_dir, args.model)
    output = json.dumps(report, indent=2, ensure_ascii=False)
    (args.artifact_dir / "healing.json").write_text(output, encoding="utf-8")
    print(output)
    return EXIT_PROPOSED if report["status"] == "proposed" else EXIT_NOT_HEALED


if __name__ == "__main__":
    sys.exit(main())
