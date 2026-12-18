"""Errors for a subject's permission slice."""


class PermissionError(Exception):
    """Base error for per-subject permissions."""


class PermissionDenied(PermissionError):
    """The active subject does not hold this action."""

    def __init__(self, action: str) -> None:
        self.action = action
        super().__init__(f"permission denied: {action}")


class UnknownRole(PermissionError):
    """The role name is not in this store's catalog."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"unknown role: {name}")


class PermissionNotHeld(PermissionError):
    """Revoke asked for a role or capability this subject does not hold."""
