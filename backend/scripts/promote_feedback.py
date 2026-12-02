"""Feedback RAG promotion must pass the administrator verification route."""

if __name__ == "__main__":
    raise SystemExit(
        "Use POST /api/admin/feedback/{id}/verify with an independent SQL reference. "
        "Bulk promotion from ratings is disabled."
    )
