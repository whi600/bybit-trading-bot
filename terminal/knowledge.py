"""Small, versioned context selected from locally curated Russian cards."""

import hashlib
import json
from pathlib import Path


class Knowledge:
    def __init__(self, path: Path):
        raw = path.read_bytes()
        self.version = hashlib.sha256(raw).hexdigest()[:12]
        entries = json.loads(raw)
        if not isinstance(entries, list) or not 1 <= len(entries) <= 500:
            raise ValueError("Нужен непустой список карточек базы знаний.")
        self.cards = {}
        for card in entries:
            if not isinstance(card, dict):
                raise ValueError("Некорректная карточка базы знаний.")
            token, tags, text, source = (card.get(key) for key in ("id", "tags", "text", "source"))
            scope = card.get("scope", "market")
            requires = card.get("requires", [])
            if (not isinstance(token, str) or not token or token in self.cards or not isinstance(tags, list)
                    or not all(isinstance(tag, str) for tag in tags) or not isinstance(text, str)
                    or not isinstance(source, str) or not 1 <= len(text) <= 650
                    or scope not in ("market", "research") or not isinstance(requires, list)
                    or not all(isinstance(key, str) and key for key in requires)):
                raise ValueError("Некорректная карточка базы знаний.")
            self.cards[token] = {"id": token, "tags": frozenset(tags), "text": text, "source": source,
                                 "scope": scope, "requires": frozenset(requires)}

    @staticmethod
    def applies(card, market):
        return card["scope"] == "market" and all(market.get(key) is not None for key in card["requires"])

    def retrieve(self, weights: dict[str, int], limit=4, *, markets=None) -> list[dict]:
        ranked = []
        for card in self.cards.values():
            if markets is not None and not any(self.applies(card, market) for market in markets):
                continue
            score = sum(weights.get(tag, 0) for tag in card["tags"])
            if score:
                ranked.append((score, card["id"], card))
        return [card for _, _, card in sorted(ranked, key=lambda item: (-item[0], item[1]))[:limit]]
