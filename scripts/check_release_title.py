#!/usr/bin/env python3
"""Validate Auto-Compact GitHub release titles (stdlib only)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PLUGIN_NAME = "Auto-Compact"
EM_DASH = "\u2014"
TITLE_RE = re.compile(
    r"^(Auto-Compact) v(\d+\.\d+\.\d+) " + EM_DASH + r" \S.*[^.\s]$"
)


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _diagnose_title(title: str) -> str:
    if "\n" in title or "\r" in title:
        return "release title must be a single line"
    if not title.startswith(PLUGIN_NAME + " v"):
        return f"title must start with '{PLUGIN_NAME} v<major>.<minor>.<patch>'"
    match = re.match(
        r"^" + re.escape(PLUGIN_NAME) + r" v(\d+\.\d+\.\d+)", title
    )
    if match is None:
        return f"title must start with '{PLUGIN_NAME} v<major>.<minor>.<patch>'"
    rest = title[match.end():]
    if not rest.startswith(" " + EM_DASH + " "):
        return (
            "title must use an em dash (U+2014) surrounded by spaces "
            "between version and theme"
        )
    theme = rest[len(" " + EM_DASH + " "):]
    if not theme.strip():
        return "title is missing a theme after the em dash"
    if theme != theme.strip():
        return "theme must not have leading or trailing whitespace"
    if theme.endswith("."):
        return "theme must not end with a period"
    if len(theme) < 2:
        return "theme must be at least two characters long"
    return "title does not match 'Auto-Compact vX.Y.Z " + EM_DASH + " Theme'"


def validate_title(
    title: str,
    tag: str | None = None,
    plugin_json: str | None = None,
) -> str | None:
    match = TITLE_RE.fullmatch(title)
    if match is None:
        return _diagnose_title(title)
    version = match.group(2)

    if tag is not None:
        tag_version = tag[1:] if tag.startswith("v") else tag
        if tag_version != version:
            return f"title version {version} does not match tag '{tag}'"

    if plugin_json is not None:
        try:
            data = json.loads(Path(plugin_json).read_text(encoding="utf-8"))
        except OSError as exc:
            return f"cannot read plugin json '{plugin_json}': {exc}"
        except (ValueError, UnicodeDecodeError) as exc:
            return f"invalid JSON in '{plugin_json}': {exc}"
        plugin_version = data.get("version") if isinstance(data, dict) else None
        if not isinstance(plugin_version, str):
            return f"plugin json '{plugin_json}' has no string 'version'"
        if plugin_version != version:
            return (
                f"title version {version} does not match plugin.json "
                f"version {plugin_version}"
            )
    return None


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    parser = argparse.ArgumentParser(
        description="Validate an Auto-Compact release title."
    )
    parser.add_argument("--title", required=True, help="GitHub release title")
    parser.add_argument(
        "--tag",
        help="Release tag; title version must equal tag without leading 'v'",
    )
    parser.add_argument(
        "--plugin-json",
        help="Path to plugin.json; title version must equal its version",
    )
    args = parser.parse_args(argv)

    error = validate_title(args.title, tag=args.tag, plugin_json=args.plugin_json)
    if error is not None:
        print(f"invalid release title: {error}", file=sys.stderr)
        return 1

    print("release title OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
