"""Verify simple explicit arithmetic without executing model-supplied code."""
import re
from decimal import Decimal, DivisionByZero, InvalidOperation, localcontext

from open_notebook.services.query import numeric_facts

_NUMBER = r"\d{1,15}(?:[.,]\d{1,10})?"
_UNIT = r"(?:[a-zа-яё]{1,12})?"
_FORMULA = re.compile(
    rf"(?<![\d.,%])(?P<left>{_NUMBER})\s*{_UNIT}\s*"
    rf"(?P<op>[+*/×÷−–-])\s*(?P<right>{_NUMBER})\s*{_UNIT}(?![\w%]|[.,]\d)",
    re.IGNORECASE,
)


def verified_results(sentence: str, evidence: str) -> set[str]:
    """Return exact numeric results of simple formulas with source-backed inputs.

    Only explicit binary expressions are considered. Percentages, dates, nested
    expressions and implicit constants remain unsupported. Semantic validity,
    units, and relevance must still be checked independently.
    """
    available = numeric_facts(evidence)
    if "%" in sentence or "процент" in sentence.casefold() or "percent" in sentence.casefold():
        return set()
    # Avoid accepting a subexpression of an unverified chain.
    matches = list(_FORMULA.finditer(sentence))
    if len(matches) != 1:
        return set()
    match = matches[0]
    before, after = sentence[:match.start()].rstrip(), sentence[match.end():].lstrip()
    if (before and before[-1] in "+*/×÷−–-(") or (after and after[0] in "+*/×÷−–-)"):
        return set()
    left = match["left"].replace(",", ".")
    right = match["right"].replace(",", ".")
    if left not in available or right not in available:
        return set()
    try:
        with localcontext() as context:
            context.prec = 40
            a, b = Decimal(left), Decimal(right)
            op = match["op"]
            result = {"+": lambda: a + b, "-": lambda: a - b, "−": lambda: a - b,
                      "–": lambda: a - b, "*": lambda: a * b, "×": lambda: a * b,
                      "/": lambda: a / b, "÷": lambda: a / b}[op]()
            if not result.is_finite() or result.adjusted() > 20:
                return set()
            return {format(result.normalize(), "f")}
    except (InvalidOperation, DivisionByZero, ZeroDivisionError, OverflowError):
        return set()
