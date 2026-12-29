"""Deadline tests that do not depend on how busy the machine is."""

from collections.abc import Callable

import pytest


def under_growing_budget(
    attempt: Callable[[float], None],
    reached: Callable[[], bool],
    budgets: tuple[float, ...] = (0.5, 2, 8, 30),
) -> None:
    """Run ``attempt(budget)`` until the stalled stage was reached within the budget.

    ``attempt`` asserts on its own that the budget ends the work. A child process that
    starts slowly on a busy machine uses the budget up before the stage under test, which
    proves nothing about that stage; only then is a longer budget tried, whatever error the
    early end produced.
    """
    for budget in budgets:
        try:
            attempt(budget)
        except (Exception, pytest.fail.Exception):
            if reached() or budget == budgets[-1]:
                raise
        if reached():
            return
    pytest.fail(f"the stage under test was not reached within {budgets[-1]} s")
