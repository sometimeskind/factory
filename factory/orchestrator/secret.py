"""A credential the orchestrator holds and never prints: a run's board token, a run's GitHub
token. Its `repr` and `str` say only that it is one, so a log line, an exception message or a
dataclass's repr that names it shows no value. `reveal()` is the one way to the value, for
the call that hands it on."""


class Secret:
    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("a secret can't be empty")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)

    def __reduce__(self):
        # Pickling would write the value out; nothing here needs it.
        raise TypeError("a Secret is not pickled")
