"""Consolidated continuous learning, verification, promotion, and regression package."""
from app.learning.failure_capture import capture_failure
from app.learning.promotion import promote_verified_example
from app.learning.verification import is_constant_free_and_safe, result_multiset, verify_candidate_against_reference

__all__ = [
    "capture_failure",
    "is_constant_free_and_safe",
    "promote_verified_example",
    "result_multiset",
    "verify_candidate_against_reference",
]
