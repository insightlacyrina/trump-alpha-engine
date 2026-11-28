from __future__ import annotations

import hashlib
import re
from collections import Counter, deque
from collections.abc import Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
TRACKING = {"fbclid", "gclid", "mc_cid", "mc_eid"}


class Dictionary:
    """Aho-Corasick with whole-term boundaries."""

    def __init__(self, entries: dict[str, set[str]]) -> None:
        self.goto: list[dict[str, int]] = [{}]
        self.fail = [0]
        self.output: list[list[tuple[str, str]]] = [[]]
        for term, values in entries.items():
            state = 0
            for char in term:
                if char not in self.goto[state]:
                    self.goto[state][char] = len(self.goto)
                    self.goto.append({})
                    self.fail.append(0)
                    self.output.append([])
                state = self.goto[state][char]
            self.output[state].extend((term, value) for value in values)
        queue = deque(self.goto[0].values())
        while queue:
            state = queue.popleft()
            for char, next_state in self.goto[state].items():
                queue.append(next_state)
                parent = self.fail[state]
                while parent and char not in self.goto[parent]:
                    parent = self.fail[parent]
                self.fail[next_state] = self.goto[parent].get(char, 0)
                self.output[next_state].extend(self.output[self.fail[next_state]])

    def find(self, source: str) -> Iterator[str]:
        text = source.casefold()
        state = 0
        for index, char in enumerate(text):
            while state and char not in self.goto[state]:
                state = self.fail[state]
            state = self.goto[state].get(char, 0)
            for term, value in self.output[state]:
                start, end = index + 1 - len(term), index + 1
                if term[0].isascii() and start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
                    continue
                if term[-1].isascii() and end < len(text) and (text[end].isalnum() or text[end] == "_"):
                    continue
                if value.startswith("ticker:") and source[start:end] != source[start:end].upper():
                    continue
                yield value


def canonical_url(url: str) -> str:
    parts = urlsplit(url)
    query = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True)
             if not name.lower().startswith("utm_") and name.lower() not in TRACKING]
    return urlunsplit((parts.scheme.lower(), (parts.hostname or "").lower(), parts.path.rstrip("/") or "/",
                       urlencode(sorted(query)), ""))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def signature(tokens: list[str]) -> int:
    totals = [0] * 64
    for token, count in Counter(tokens[:2500]).items():
        integer = int.from_bytes(hashlib.blake2b(token.encode(), digest_size=8).digest(), "big")
        for index in range(64):
            totals[index] += count if integer & (1 << index) else -count
    return sum(1 << index for index, value in enumerate(totals) if value > 0)
