"""
Dev-only noisy eval generator (A9).
Generates programmatic seeded perturbations of evals/golden.yaml into evals/golden_noisy.yaml.
"""
from __future__ import annotations

import argparse
import random
from pathlib import Path
import yaml

EVALS_DIR = Path(__file__).resolve().parent
GOLDEN_PATH = EVALS_DIR / "golden.yaml"
NOISY_PATH = EVALS_DIR / "golden_noisy.yaml"

_ADJACENT = {
    "a": "sqw", "e": "wrd", "i": "uok", "o": "ipl", "u": "yij",
    "t": "ry", "n": "bm", "s": "adw", "r": "et", "p": "ol",
}


def perturb_text(text: str, rng: random.Random) -> str:
    words = text.split()
    out: list[str] = []
    for w in words:
        if len(w) <= 3 or w.startswith("<") or w.isdigit() or rng.random() > 0.35:
            out.append(w)
            continue
        op = rng.choice(["swap", "drop", "double", "adj", "case"])
        chars = list(w)
        idx = rng.randint(1, len(chars) - 2)
        if op == "swap":
            chars[idx], chars[idx + 1] = chars[idx + 1], chars[idx]
        elif op == "drop":
            chars.pop(idx)
        elif op == "double":
            chars.insert(idx, chars[idx])
        elif op == "adj" and chars[idx].lower() in _ADJACENT:
            chars[idx] = rng.choice(_ADJACENT[chars[idx].lower()])
        elif op == "case":
            chars[0] = chars[0].swapcase()
        out.append("".join(chars))
    return " ".join(out)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    cases = yaml.safe_load(GOLDEN_PATH.read_text(encoding="utf-8"))
    noisy_cases = []
    for c in cases:
        nc = dict(c)
        nc["clean_question"] = c["question"]
        nc["question"] = perturb_text(c["question"], rng)
        noisy_cases.append(nc)

    NOISY_PATH.write_text(yaml.safe_dump(noisy_cases, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(f"Wrote {len(noisy_cases)} noisy cases to {NOISY_PATH}")


if __name__ == "__main__":
    main()
