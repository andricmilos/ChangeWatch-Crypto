"""Generate .env.example from Settings: python -m app.tools.gen_env_example"""

import json
from pathlib import Path
from typing import Any

from app.config import Settings

ENV_EXAMPLE_PATH = Path(__file__).resolve().parents[2] / ".env.example"

HEADER = "# Generiše `python -m app.tools.gen_env_example` iz app/config.py; ne menjaj ručno.\n"

# The field that opens each section; fields that follow belong to it until the next one.
SECTION_STARTS = {
    "app_env": "Aplikacija",
    "database_url": "Baza",
    "supported_symbols": "Binance",
    "spread_warning_percent": "Prikaz i čuvanje podataka",
    "orderbook_enabled": "Knjiga naloga",
    "event_queue_size_latest": "Red događaja",
    "paper_trading_enabled": "Virtuelno trgovanje",
}


def format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        # Compact JSON, the format pydantic-settings expects for list settings.
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def render_env_example() -> str:
    fields = Settings.model_fields
    # A renamed field would otherwise silently drop its section header.
    unknown = SECTION_STARTS.keys() - fields.keys()
    if unknown:
        raise ValueError(f"SECTION_STARTS names unknown settings: {sorted(unknown)}")

    lines = [HEADER]
    for name, field in fields.items():
        if name in SECTION_STARTS:
            lines.append(f"# --- {SECTION_STARTS[name]} ---\n")
        value = "" if field.is_required() else format_value(field.default)
        lines.append(f"# {field.description}\n{name.upper()}={value}\n")
    return "\n".join(lines)


def main() -> None:
    ENV_EXAMPLE_PATH.write_text(render_env_example(), encoding="utf-8")
    print(f"Wrote {ENV_EXAMPLE_PATH}")


if __name__ == "__main__":
    main()
