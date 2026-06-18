"""
Custom exceptions for the parser layer.
"""

from __future__ import annotations


class StructureChangedError(Exception):
    """Raised when the marketplace page structure no longer matches the expected format.

    This exception signals that the adapter's parsing logic needs to be updated
    manually. Unlike HTTP errors, this exception is NOT retried — it is propagated
    immediately to the caller so that an admin notification can be sent.
    """
