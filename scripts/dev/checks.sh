#!/usr/bin/env bash
set -euo pipefail

uv run --locked python -m unittest discover -s tests -v
