"""Versioned rules and test summaries presented by both terminal interfaces."""

import json
from pathlib import Path

INDEX = Path(__file__).resolve().parent.parent/"knowledge"/"assistant-strategies.json"


def load_catalog():
    return json.loads(INDEX.read_text(encoding="utf-8"))
