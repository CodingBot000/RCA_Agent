"""Fixed pilot errors shared by the CLI and host-side helpers."""


class Blocked(ValueError):
    """A fixed reason safe to expose without exception details."""
