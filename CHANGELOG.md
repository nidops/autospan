# Changelog

## 1.0.1

- Shorten generated evidence paths for long test IDs, step labels and artifact
  names. The manifest retains the full test and step identities.
- Give artifacts distinct filenames when their names differ only by case, even
  when two recorders reserve them at the same time.

## 1.0.0

- Plugin-based test orchestration with CLI, console and pytest integration.
- Resource ownership, hardware access gates and structured run evidence.
