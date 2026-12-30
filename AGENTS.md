# Agent Guide

## Plugin
- Display name: `Auto-Compact` (plugin id: `auto-compact`).

## Release Title Convention
- Format: `Auto-Compact v<major>.<minor>.<patch> — <Theme>` (em dash U+2014, not hyphen).
- Regex: `^(Auto-Compact) v\d+\.\d+\.\d+ \u2014 \S.*[^.\s]$`
- Rules: exact plugin name `Auto-Compact`; lowercase `v` + semver; a space, em dash, space; non-empty theme that does not end with a period or whitespace.
- Example: `Auto-Compact v1.7.3 — Example Theme & Hardening`
- Validate locally: `python scripts/check_release_title.py --title "..." --tag "vX.Y.Z" --plugin-json plugin.json`

## Version Locations to Bump
Search for the current version string (for v1.7.3: `1.7.3`):
- `plugin.json` (`version`)
- `scripts/auto_compact.py` and `scripts/settings_mcp.py` (`VERSION` constants and docstrings)
- `assets/settings-ui.html` (`UI_VERSION` and header comment)
- `README.md`, `README_zh.md` (What's New / patch bullets and versioned headings)
- `skills/auto-compact/SKILL.md`
- `tests/test_auto_compact.py`, `tests/test_settings_mcp.py` (version assertions and fixtures)

## Tests
- Command: `python -X utf8 -m unittest discover -s tests -p "test_*.py"`

## Release Steps
1. Bump the version in every location above and run the test command.
2. Validate the title: `python scripts/check_release_title.py --title "Auto-Compact vX.Y.Z — Theme" --tag "vX.Y.Z" --plugin-json plugin.json`
3. Create the release: `gh release create vX.Y.Z --title "Auto-Compact vX.Y.Z — Theme" --notes-file <file>`
4. Read it back: `gh release view vX.Y.Z` and confirm title, tag, and notes.

Cross-project release conventions live in `~/.agents/git/release-conventions.md`.
