"""Shared static-fitting eligibility rules for single and batch loan signing."""
from core.errors import DomainError
from domain import pressure_review, static_maps

OFFSET_LIMIT_MM = 3
# A pressure margin no larger than this share of the reference threshold is
# reported as riding the scoring line.
NEAR_LINE_RATIO = 0.10


def evaluate(conn, fitting_row):
    """Return structured eligibility details for one assessed fitting.

    ``eligible`` is true only when both witnessed states latch, stay within
    the 3 mm offset allowance, and pass the empty/loaded pressure scoring.
    """
    code = fitting_row["code"]
    evidence = static_maps.tests(conn, code)
    scores = pressure_review.scores(conn, code)

    reasons = []
    if len(evidence) != 2:
        reasons.append("missing_empty_or_loaded_trial")
    if len(scores) != 2:
        reasons.append("missing_empty_or_loaded_score")

    latched = bool(evidence) and all(item["brackets_latched"] for item in evidence)
    if evidence and not latched:
        reasons.append("brackets_not_latched")

    offset_headroom = None
    if evidence:
        offset_headroom = min(OFFSET_LIMIT_MM - abs(item["level_delta_mm"]) for item in evidence)
        if any(abs(item["level_delta_mm"]) > OFFSET_LIMIT_MM for item in evidence):
            reasons.append("static_offset_exceeds_3mm")

    pressure_margin = None
    near_line = False
    if scores:
        margins = [s["maximum_residual"] - s["relative_residual"] for s in scores]
        pressure_margin = min(margins)
        near_line = any(
            (s["maximum_residual"] - s["relative_residual"])
            <= NEAR_LINE_RATIO * s["maximum_residual"]
            for s in scores
        )
        if pressure_margin < 0:
            reasons.append("pressure_score_above_reference")

    return {
        "eligible": not reasons and fitting_row["phase"] == "assessed",
        "reasons": reasons if reasons else (
            [] if fitting_row["phase"] == "assessed" else [f"phase_{fitting_row['phase']}_not_assessed"]
        ),
        "latched": latched,
        "offset_headroom_mm": offset_headroom,
        "pressure_margin": pressure_margin,
        "near_line": near_line,
    }


def require_assessed_eligible(conn, fitting_row):
    """Single-loan gate, preserving the original 409 wording."""
    result = evaluate(conn, fitting_row)
    if fitting_row["phase"] != "assessed" or not result["eligible"]:
        if any(reason in result["reasons"] for reason in (
            "missing_empty_or_loaded_trial", "missing_empty_or_loaded_score",
            "brackets_not_latched", "static_offset_exceeds_3mm",
        )):
            raise DomainError(
                409,
                "Both empty and loaded static levels and latched brackets must be witnessed",
            )
        if "pressure_score_above_reference" in result["reasons"]:
            raise DomainError(409, "Static pressure distribution is outside its reconstructed reference")
        raise DomainError(409, f"Static fitting must be assessed")
    return result
