#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
python3 -c "import sys; sys.exit(sys.version_info < (3, 12))" \
  || { echo "python 3.12+ required"; exit 1; }
python3 -m venv .venv
./.venv/bin/pip install -q --upgrade pip
./.venv/bin/pip install -q -e .
[ -f .env ] || echo "no .env yet — cp .env.example .env and fill in your LLM endpoint"
./.venv/bin/python - <<'EOF'
from agents import Agent, Runner, function_tool
import playwright, prompt_toolkit
print("setup OK")
EOF
echo "next: export OPENAI_API_KEY=... && ./.venv/bin/python -m cli"
