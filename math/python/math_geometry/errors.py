"""Typed refusals of the geometry module."""


class GeometryError(ValueError):
    """A geometry request or input was refused; ``code`` names the reason.

    A ``ValueError`` so the Math service answers HTTP 400 with the code.
    """

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
