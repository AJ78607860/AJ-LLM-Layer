"""Questions the brain asks models by itself, so it learns without waiting for a platform to grade an answer.

Every question is made up on the spot by code that also works out the answer, so a check is exact and costs nothing.
Nothing in them comes from a platform, a user or a real document, and nothing a model writes is ever run.

Only work with one right answer can be tested this way: sums, logic, reading code, and pulling facts out of text and
tables. Conversation, writing, translation and research have no single right answer: only a platform's grades
(`POST /v1/feedback`) can teach the Layer who is good at those.
"""
from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass

LEVEL = {"fast": 0, "standard": 1, "smart": 2}      # a stronger model gets a harder question
MAX_TOKENS = 4000
NAMES = ("Ada", "Ben", "Cleo", "Dov", "Esme", "Finn", "Gita", "Hugo", "Iris", "Jude", "Kira", "Leo")
GOODS = ("lamps", "chairs", "cables", "folders", "desks", "mugs", "batteries", "frames")
_NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


@dataclass(frozen=True)
class Question:
    prompt: str
    answer: object           # a whole number, a name, or a dict for JSON answers

    @property
    def json_mode(self) -> bool:
        return isinstance(self.answer, dict)

    def right(self, text: str) -> bool:
        """Exact, but forgiving about wrapping: **42**, "42." and a fenced JSON block all count."""
        text = (text or "").strip()
        if isinstance(self.answer, dict):
            body = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
            try:
                return json.loads(body) == self.answer
            except ValueError:
                return False
        if isinstance(self.answer, int):
            found = _NUMBER.findall(text)
            return bool(found) and float(found[-1].replace(",", "")) == self.answer
        words = re.findall(r"[A-Za-z]+", text)
        return bool(words) and words[-1].lower() == str(self.answer).lower()


def mathematics(rng: random.Random, level: int) -> Question:
    boxes, each, sold = rng.randint(12, 48), rng.randint(13, 39), rng.randint(15, 95)
    left = boxes * each - sold
    text = f"A shop has {boxes} boxes with {each} {rng.choice(GOODS)} in each. It sells {sold} of them."
    if level == 0:
        return Question(text + " How many are left? Reply with the number only.", left)
    packs = rng.randint(7, 19)
    text += f" The rest are repacked into cartons of {packs}, filling as many as possible."
    if level == 1:
        return Question(text + " How many are left over? Reply with the number only.", left % packs)
    cartons, price, off = left // packs, rng.randint(11, 60) * 20, rng.choice((5, 15, 25, 35))
    total = cartons * price * (100 - off) // 100
    return Question(text + f" Each full carton sells for {price} dollars, less a {off}% discount, and leftovers aren't"
                           " sold. How many dollars does it take for the cartons? Reply with the number only.", total)


def reasoning(rng: random.Random, level: int) -> Question:
    order = rng.sample(NAMES, (4, 6, 9)[level])
    clues = [f"{a} finished just before {b}." if rng.random() < .5 else f"{b} finished just after {a}."
             for a, b in zip(order, order[1:])]
    rng.shuffle(clues)
    place = rng.randint(2, len(order) - 1)
    if level == 2:
        ask, answer = f"Who finished {place} places from last, counting the last runner as 1?", order[-place]
    else:
        ask, answer = f"Who finished in place {place}, counting the winner as 1?", order[place - 1]
    return Question(f"{len(order)} people ran a race. {' '.join(clues)} {ask} Reply with the name only.", answer)


def coding(rng: random.Random, level: int) -> Question:
    x, times, divisor, step = rng.randint(5, 99), (3, 6, 10)[level], rng.randint(2, 5), rng.randint(3, 29)
    code = (f"x = {x}\ntotal = 0\nfor i in range({times}):\n    if x % {divisor} == 0:\n        x = x // {divisor} + i\n"
            f"    else:\n        x = x + {step}\n    total += x\nprint(total)")
    total = 0
    for i in range(times):
        x = x // divisor + i if x % divisor == 0 else x + step
        total += x
    return Question(f"What does this Python program print?\n\n{code}\n\nReply with the number only.", total)


def extraction(rng: random.Random, level: int) -> Question:
    who, other = rng.sample(NAMES, 2)
    ref, old = rng.sample(range(1000, 9999), 2)
    count, was, days = rng.randint(3, 60), rng.randint(61, 99), rng.randint(3, 28)
    goods = rng.choice(GOODS)
    note = f"Hello, {who} here. Please send {count} {goods} against order {ref}. We need them within {days} days."
    answer = {"name": who, "order": ref, "quantity": count}
    if level:
        note = (f"Hello, {who} here, {other} is away this week. Order {old} was cancelled, so ignore it. Please send "
                f"{was} {goods} against order {ref}, no sorry, make that {count}. We need them within {days} days.")
        answer["days"] = days
    if level == 2:
        sent = rng.randint(1, count - 1)
        note += f" By the way, {sent} of the {count} arrived this morning, so only the balance is still to come."
        answer["outstanding"] = count - sent
    keys = ", ".join(answer)
    return Question(f"Read this message and reply with a JSON object with exactly these keys: {keys}. `order` is the live "
                    f"order number, `quantity` the final amount ordered. Numbers must be JSON numbers.\n\n{note}", answer)


def structured_data(rng: random.Random, level: int) -> Question:
    rows = [(rng.choice(("north", "south", "west")), rng.choice(GOODS[:3]), rng.randint(2, 90))
            for _ in range((6, 12, 20)[level])]
    region, goods = rows[0][0], rows[0][1]
    table = "\n".join(["region,item,units", *(f"{a},{b},{n}" for a, b, n in rows)])
    kept = [n for a, b, n in rows if a == region and (level == 0 or b == goods)]
    which = f"region is {region}" + ("" if level == 0 else f" and item is {goods}")
    answer = {"rows": len(kept), "units": sum(kept)}
    if level == 2:
        answer["largest"] = max(kept)
    return Question(f"From this CSV, use only the rows where {which}. Reply with a JSON object with exactly these keys: "
                    f"{', '.join(answer)}. `rows` is how many rows match, `units` the sum of their units"
                    + (", `largest` their biggest units value" if level == 2 else "") + f".\n\n{table}", answer)


MAKERS = {"mathematics": mathematics, "reasoning": reasoning, "coding": coding, "extraction": extraction,
          "structured_data": structured_data}


def question(family: str, tier: str, rng: random.Random) -> Question:
    return MAKERS[family](rng, LEVEL[tier])
