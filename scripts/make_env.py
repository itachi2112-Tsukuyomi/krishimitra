"""Create .env from .env.example with random passwords. Refuses to overwrite an existing .env."""

import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
example = ROOT / ".env.example"
target = ROOT / ".env"

if target.exists():
    sys.exit(".env already exists; delete it first if you really want new passwords.")

lines = []
for line in example.read_text(encoding="utf-8").splitlines():
    if line.endswith("=change-me"):
        # token_urlsafe only uses [A-Za-z0-9_-], so it is safe inside connection URLs.
        line = line.removesuffix("change-me") + secrets.token_urlsafe(24)
    lines.append(line)

target.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"Wrote {target}")
