"""Synthetic names. Every party name is an invented word plus a generic noun and ends in
"(synthetic)"; customers are numbered. No real people, companies or card data."""

from random import Random

SUFFIX = " (synthetic)"

_ONSETS = ("b", "br", "d", "dr", "f", "g", "k", "l", "m", "n", "p", "qu", "r", "s", "t", "v", "z")
_VOWELS = ("a", "e", "i", "o", "u", "ae", "io", "ou")
_CODAS = ("", "", "l", "n", "r", "s", "x", "nd", "rk")

PAYEE_TRADES = (
    "Supplies",
    "Print",
    "Logistics",
    "Cleaning",
    "Software",
    "Catering",
    "Freight",
    "Studio",
    "Hardware",
    "Packaging",
)
MERCHANT_TRADES = ("Goods", "Outfitters", "Market", "Homewares", "Works")


def word(rng: Random) -> str:
    """An invented, pronounceable word of two or three syllables."""
    syllables = rng.choice((2, 2, 3))
    text = "".join(rng.choice(_ONSETS) + rng.choice(_VOWELS) for _ in range(syllables))
    return (text + rng.choice(_CODAS)).capitalize()


def unique(rng: Random, used: set[str], make) -> str:
    for _ in range(1000):
        name = make(rng)
        if name not in used:
            used.add(name)
            return name
    raise RuntimeError("could not draw a unique synthetic name")  # pragma: no cover


def merchant(rng: Random, used: set[str]) -> str:
    return unique(rng, used, lambda r: f"{word(r)} {r.choice(MERCHANT_TRADES)}{SUFFIX}")


def payee(rng: Random, used: set[str]) -> str:
    return unique(rng, used, lambda r: f"{word(r)} {r.choice(PAYEE_TRADES)}{SUFFIX}")


def lookalike(name: str, used: set[str]) -> str:
    """A payee whose name differs from `name` by one word, for wrong-payee distractors."""
    base = name.removesuffix(SUFFIX)
    candidate = f"{base} Group{SUFFIX}"
    used.add(candidate)
    return candidate


def seller(rng: Random, used: set[str]) -> str:
    return unique(rng, used, lambda r: f"Seller {word(r)}{SUFFIX}")


def customer(number: int) -> str:
    return f"Customer {number:04d}{SUFFIX}"
