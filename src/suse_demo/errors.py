class DemoError(Exception):
    """An error with a message meant for the user; printed without a traceback."""


class ValidationError(DemoError):
    """The environment or a component definition is wrong. Carries every problem found."""

    def __init__(self, problems: list[str], hint: str | None = None):
        self.problems = problems
        self.hint = hint  # printed after the problems
        super().__init__("\n".join(problems))
