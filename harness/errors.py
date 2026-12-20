"""Errors shared by the harness and the apps, kept free of heavy imports so app tests stay fast."""


class ToolCallError(Exception):
    """A remote tool answered with an error. The text is the tool's own message."""
