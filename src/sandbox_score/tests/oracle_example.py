"""Example oracle module used by the tests: a trivial "business logic"
function the tests compare Kotlin reconstructions against."""


def oracle(x: int) -> int:
    # Pretend "real" scoring logic extracted from the decompiled app.
    if x < 0:
        return -x * 2
    return x * x + 3
