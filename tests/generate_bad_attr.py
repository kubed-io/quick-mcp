"""A target module whose own import raises an AttributeError."""

object().nope  # noqa: B018
