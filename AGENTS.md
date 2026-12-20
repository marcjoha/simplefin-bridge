# AGENTS.md

Project-level instructions for AI coding agents working in `simplefin-bridge`.

## Project Overview

`simplefin-bridge` implements a SimpleFIN Bridge service. Update this file and `README.md` as the stack, architecture, and commands take shape.

## Workspace Customizations

- `.agents/rules/` — Project-specific rules (`*.md`).
- `.agents/skills/` — Project-specific skills (`<skill-name>/SKILL.md`).

## Working Guidelines

- Keep implementations minimal and direct; avoid dead code and unnecessary abstractions.
- Never commit secrets, tokens, credentials, or `.env` files.
- Keep `README.md` and `AGENTS.md` aligned with actual scripts, endpoints, and architecture.
