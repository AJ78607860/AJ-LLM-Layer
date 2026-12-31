"""The brain's made-up finance questions: each answer is worked out again here from the printed question."""
import random
import re

import pytest

from aj_llm_layer.gateway import practice


def numbers(text):
    return [int(n) for n in re.findall(r"-?\d+", text)]


@pytest.mark.parametrize("level", (0, 1, 2))
def test_every_answer_follows_from_the_question(level):
    for seed in range(300):
        q = practice._break_even(random.Random(seed), level)
        price, cost, fixed, *rest = numbers(q.prompt)
        if level < 2:
            need = fixed + (rest[0] if level else 0)
            assert q.answer * (price - cost) == need
        else:
            sold, cut = rest
            assert q.answer * (price - cut - cost) == sold * (price - cost)

        q = practice._portfolio(random.Random(seed), level)
        held = [(int(v), int(r)) for v, r in re.findall(r"(\d+) dollars in \w+, which returned (-?\d+)%", q.prompt)]
        gain = sum(v * r for v, r in held) / 100
        fee = sum(v for v, _ in held) * int(re.search(r"fee of (\d)%", q.prompt)[1]) / 100 if level == 2 else 0
        assert q.answer == (gain if level < 2 else sum(v for v, _ in held) + gain - fee) and len(held) == level + 2

        q = practice._cash_forecast(random.Random(seed), level)
        cash = int(re.search(r"starts with (\d+)", q.prompt)[1])
        sales, costs = ([int(n) for n in re.search(p + r"[^:]*: ([\d, ]+)\.", q.prompt)[1].split(", ")] for p in ("Sales", "Costs"))
        if level == 2:
            sales = [int(re.search(r"and (\d+) dollars from the month before", q.prompt)[1]), *sales[:-1]]
        ends = [cash + sum(sales[:n]) - sum(costs[:n]) for n in range(1, len(costs) + 1)]
        assert q.answer == min(ends)


def test_worked_example():
    q = practice._cash_forecast(random.Random(1), 0)
    assert q.right(f"The lowest balance is {q.answer:,}.")
