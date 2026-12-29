# Changelog

## 0.3.4

- Group overlapping findings by electrical issue before writing API and local agent reports.

## 0.3.3

- Added short Altium Designer and KiCad netlist export instructions to the README.

## 0.3.2

- Documented runtime requirements per mode in the README and clarified why Brave Search is used instead of Google Search grounding.

## 0.3.1

- Simplified the README introduction.

## 0.3.0

- Added optional Brave Search for automatic datasheet PDF discovery in API reviews.
- Disabled Gemini's Google Search grounding while retaining the adapter code.
- Documented the review architecture, vendor CLI billing, and datasheet discovery.
- Added Ruff formatting and lint checks to CI.

## 0.2.2

- Added an environment configuration example for local API reviews.

## 0.2.1

- Removed hosted account, authentication, and beta configuration from the local CLI.
- Added review progress on stderr, optional vendor CLI diagnostics, and `diodebug --version`.
- Added offline CLI and parser coverage, GitHub Actions checks, and contributor documentation.

## 0.2.0

- Added local Antigravity and Codex reviews through the signed-in vendor CLIs.
- Added optional PDF inputs for local agent reviews.

## 0.1.1

- Documented supported netlist formats and export limitations.

## 0.1.0

- Released the local netlist inspection and API-backed review CLI.
