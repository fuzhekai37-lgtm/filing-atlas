"""Count nonoverlapping literal variants in the fixed English AI lexicon."""
import json
from pathlib import Path
import re


LEXICON = Path(__file__).resolve().parent.parent / "references" / "ai_terms_v1.json"


def load_dictionary():
    dictionary = json.loads(LEXICON.read_text(encoding="utf-8-sig"))
    if len(dictionary) != 20 or len({row["term"] for row in dictionary}) != 20:
        raise ValueError("The v1 dictionary must contain twenty distinct concept families.")
    return dictionary


def score(products, dictionary):
    patterns = []
    for family in dictionary:
        for literal in family["variants"]:
            words = re.split(r"[ -]+", literal)
            # A phrase cannot cross the newline that separates independent source excerpts.
            pattern = r"(?<!\w)" + r"(?:[^\S\r\n]|[\-‐‑‒–—])+".join(map(re.escape, words)) + r"(?!\w)"
            patterns.append((family["term"], re.compile(pattern, re.IGNORECASE)))
    result = []
    for product in products:
        text = product["description_en"]
        candidates = {(m.start(), m.end(), term) for term, regex in patterns for m in regex.finditer(text)}
        accepted = []
        for start, end, term in sorted(candidates, key=lambda m: (m[0]-m[1], m[0], m[2])):
            if all(end <= a or start >= b for a, b, _ in accepted):
                accepted.append((start, end, term))
        matches = [{"start": a, "end": b, "term": term, "text": text[a:b]} for a, b, term in sorted(accepted)]
        result.append({"id": product["id"], "count": len(matches), "hit": int(bool(matches)),
                       "terms": " | ".join(dict.fromkeys(m["term"] for m in matches)),
                       "matched_text": " | ".join(m["text"] for m in matches), "matches": matches})
    return result
