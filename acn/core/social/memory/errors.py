"""Errors for a subject's memory slice."""


class MemoryError(Exception):
    """Base error for per-subject memory."""


class MemoryNotFound(MemoryError):
    """This subject has no entry with that id."""
