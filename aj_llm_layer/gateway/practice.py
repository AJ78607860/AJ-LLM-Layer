"""Questions the brain asks models by itself, so it learns without waiting for a platform to grade an answer.

Every question is made up on the spot by code that also works out the answer, so a check is exact and costs nothing.
Nothing in them comes from a platform, a user or a real document, and nothing a model writes is ever run.

Only work with one right answer can be tested this way: sums, logic, reading code, pulling facts out of text and
tables, bookkeeping and money sums. Conversation, writing, translation and research have no single right answer: only a platform's grades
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


# -- accounting ----------------------------------------------------------------------------
# Every figure is a whole number and every rule needed is in the question, so a wrong answer is the model's mistake and
# never a matter of which country's rules it had in mind.
def _posting(rng: random.Random, level: int) -> Question:
    """Double entry: which accounts are debited and credited, and by how much."""
    net, rate = rng.randint(40, 950) * 20, rng.choice((5, 10, 20))
    vat, bought = net * rate // 100, rng.choice(("Rent", "Software", "Travel", "Legal fees", "Repairs"))
    if level == 0:
        text, debit, credit = f"We paid {net} from the bank for {bought.lower()}. There is no VAT.", {bought: net}, {"Bank": net}
    elif level == 1:
        text = f"A supplier sent us an invoice for {bought.lower()}: {net} plus {rate}% VAT, which we can reclaim. It is unpaid."
        debit, credit = {bought: net, "VAT": vat}, {"Trade payables": net + vat}
    else:
        back = rng.randint(1, net // 40) * 20
        text = (f"A supplier had invoiced us for {bought.lower()}: {net} plus {rate}% VAT, which we reclaim. That invoice is "
                f"already posted and unpaid. Today the supplier sent a credit note for {back} plus {rate}% VAT, and we paid "
                "the rest of the invoice from the bank. Post today's two events as one combined entry, with one net amount "
                "for each account.")
        gross, credited = net + vat, back + back * rate // 100
        debit, credit = {"Trade payables": gross}, {"Bank": gross - credited, bought: back, "VAT": credited - back}
    return Question(f"{text}\n\nAccounts: Bank, Trade receivables, Trade payables, VAT, Sales, Rent, Software, Travel, Legal "
                    "fees, Repairs.\n\nReply with a JSON object with exactly two keys, \"debit\" and \"credit\". Each is an "
                    "object from account name to amount, with only the accounts that change. Amounts are JSON numbers.",
                    {"debit": debit, "credit": credit})


def _vat(rng: random.Random, level: int) -> Question:
    """VAT owed for a period."""
    rate = rng.choice((5, 10, 20))
    sales, costs = rng.randint(200, 900) * 100, rng.randint(20, 190) * 100
    if level == 0:
        return Question(f"Sales in the quarter were {sales} before VAT, all at {rate}%. How much VAT is charged on them? "
                        "Reply with the number only.", sales * rate // 100)
    gross = costs * (100 + rate) // 100
    text = (f"In the quarter, sales were {sales} before VAT and purchases were {gross} including VAT. Both are at {rate}%, "
            "and VAT on purchases can be reclaimed")
    due = (sales - costs) * rate // 100
    if level == 2:
        meals, exempt = rng.randint(2, 15) * 100, rng.randint(10, 90) * 100
        text += (f", except on client entertaining, which is {meals * (100 + rate) // 100} of those purchases, including VAT. "
                 f"There were also VAT-exempt sales of {exempt}, not in the sales figure above. Ignore any limit on "
                 "reclaiming that exempt sales might cause")
        due = (sales - costs + min(meals, costs)) * rate // 100
    return Question(text + ". How much VAT is owed to the tax authority? Reply with the number only.", due)


def _bank(rng: random.Random, level: int) -> Question:
    """Bank reconciliation."""
    book, cheque, deposit = rng.randint(3000, 40000), rng.randint(100, 2500), rng.randint(100, 2500)
    if level == 0:
        return Question(f"Our cash book shows {book}. A cheque we wrote for {cheque} hasn't reached the bank yet. Nothing "
                        "else differs. What balance does the bank statement show? Reply with the number only.", book + cheque)
    fee, interest = rng.randint(5, 90), rng.randint(5, 90)
    text = (f"Our cash book shows {book} before any corrections. The bank statement has a fee of {fee} and interest received "
            f"of {interest}, and neither is in the cash book. A cheque we wrote for {cheque} and a deposit we made of "
            f"{deposit} are in the cash book but not yet on the statement.")
    true = book - fee + interest
    if level == 2:
        a, b = rng.sample(range(1, 10), 2)
        wrong, right = 100 * a + 10 * b, 100 * b + 10 * a
        text += f" A payment to a supplier of {right} was entered in the cash book as {wrong}. The bank has the right amount."
        true += wrong - right
    return Question(text + " Reply with a JSON object with exactly these keys: cash_book (the corrected cash book balance) "
                    "and statement (the balance the bank statement shows). Both are JSON numbers.",
                    {"cash_book": true, "statement": true + cheque - deposit})


def _asset(rng: random.Random, level: int) -> Question:
    """Depreciation, and the gain or loss when an asset is sold."""
    years, yearly, scrap = rng.randint(3, 8), rng.randint(10, 90) * 120, rng.randint(1, 20) * 100
    cost = years * yearly + scrap
    text = (f"A machine cost {cost}. It is depreciated in equal amounts over {years} years down to a residual value of "
            f"{scrap}")
    if level == 0:
        return Question(text + ". What is the depreciation for one full year? Reply with the number only.", yearly)
    months = rng.randint(13, years * 12 - 1)
    left = cost - yearly * months // 12
    text += f", charged monthly. It has been in use for exactly {months} months"
    if level == 1:
        return Question(text + ". What is its carrying amount now? Reply with the number only.", left)
    gain = rng.choice((-1, 1)) * rng.randint(1, max(1, left // 20)) * 10
    return Question(text + f" and has just been sold for {left + gain}. Reply with a JSON object with exactly these keys: "
                    "carrying_amount (just before the sale) and gain (negative if it is a loss). Both are JSON numbers.",
                    {"carrying_amount": left, "gain": gain})


def _cut_off(rng: random.Random, level: int) -> Question:
    """Costs in the right period: prepayments and accruals."""
    monthly, start = rng.randint(20, 400), rng.randint(2, 11)
    used = 13 - start
    month = ("January February March April May June July August September October November December").split()[start - 1]
    text = f"Our year ends on 31 December. On 1 {month} we paid {monthly * 12} for 12 months of insurance starting that day."
    if level == 0:
        return Question(text + " How much of it is prepaid at the year end? Reply with the number only.",
                        monthly * (12 - used))
    owed = rng.randint(100, 4000)
    text += f" We also used electricity in December. The bill, for {owed}, hadn't arrived by the year end and isn't posted."
    answer = {"insurance_expense": monthly * used, "prepayment": monthly * (12 - used), "accrual": owed}
    if level == 2:
        old = rng.randint(100, 4000)
        paid = old + rng.randint(-90, 900)
        text += (f" Last year's accounts included an electricity accrual of {old}, reversed on 1 January. The bill for it was "
                 f"{paid}, paid and posted to expense in January. No other electricity was used or billed this year.")
        answer["electricity_expense"] = paid - old + owed
    return Question(text + " Reply with a JSON object with exactly these keys, for this year's accounts: "
                    f"{', '.join(answer)}. All are JSON numbers.", answer)


def _currency(rng: random.Random, level: int) -> Question:
    """Exchange gains and losses."""
    amount, first = rng.randint(10, 90) * 100, rng.randint(70, 130)
    second, third = (first + rng.choice((-1, 1)) * rng.randint(2, 15) for _ in range(2))
    if level == 0:
        return Question(f"Our books are in pounds. We were invoiced ${amount} when $1 was worth £{first / 100:.2f}. How many "
                        "pounds do we record? Reply with the number only.", amount * first // 100)
    text = (f"Our books are in pounds. We invoiced a customer ${amount} when $1 was worth £{first / 100:.2f}. ")
    if level == 1:
        text += f"They paid in full, in the same year, when $1 was worth £{second / 100:.2f}."
        answer = {"received": amount * second // 100, "gain": amount * (second - first) // 100}
    else:
        text += (f"At the year end it was unpaid, $1 was worth £{second / 100:.2f}, and the balance was retranslated. They "
                 f"paid in full the next year, when $1 was worth £{third / 100:.2f}.")
        answer = {"first_year_gain": amount * (second - first) // 100, "second_year_gain": amount * (third - second) // 100}
    return Question(text + f" Reply with a JSON object with exactly these keys: {', '.join(answer)}. All are JSON numbers in "
                    "pounds. A loss is a negative gain.", answer)


def _audit(rng: random.Random, level: int) -> Question:
    """Checking supplier invoices before they are paid."""
    n, bad = (4, 7, 11)[level], (1, 2, 4)[level]
    suppliers = [f"{name} Ltd" for name in rng.sample(NAMES, n)]
    rows = [[f"R{ref}", s, rng.randint(3, 60), rng.randint(5, 90)]
            for ref, s in zip(rng.sample(range(100, 999), n + bad), suppliers)]
    lines = [(ref, s, q, q, price, q * price) for ref, s, q, price in rows]
    answer = {}
    refs = iter(rng.sample(sorted(set(range(1000, 9999))), bad))
    for i, at in enumerate(rng.sample(range(n), bad)):
        ref, s, q, got, price, total = lines[at]
        kind = rng.choice(("duplicate", "short_delivery", "wrong_total"))
        if kind == "duplicate":                  # the same bill again, under a new reference
            again = f"R{next(refs)}"
            lines.append((again, s, q, got, price, total))
            answer[again] = kind
        elif kind == "short_delivery":
            lines[at] = (ref, s, q, got - rng.randint(1, 2), price, total)
            answer[ref] = kind
        else:
            lines[at] = (ref, s, q, got, price, total + rng.choice((-1, 1)) * rng.randint(1, 9))
            answer[ref] = kind
    table = "\n".join(["invoice,supplier,quantity_billed,quantity_received,unit_price,total",
                       *(",".join(map(str, line)) for line in lines)])
    return Question("Check these supplier invoices before they are paid. An invoice is wrong in one of three ways: "
                    "\"duplicate\" (an earlier line has the same supplier, quantities, price and total; name the later one), "
                    "\"short_delivery\" (fewer received than billed) or \"wrong_total\" (the total isn't the quantity billed "
                    "times the unit price). Reply with a JSON object from the number of each wrong invoice to its problem, and "
                    f"leave out the ones that are right.\n\n{table}", answer)


BOOKKEEPING = (_posting, _vat, _bank, _asset, _cut_off, _currency, _audit)


def accounting(rng: random.Random, level: int) -> Question:
    """One of the seven jobs, drawn afresh each time, so 30 questions cover them all."""
    return rng.choice(BOOKKEEPING)(rng, level)


# -- finance -------------------------------------------------------------------------------
# Money questions with one right answer. They can show that a model is bad at finance, never that it is good enough to be
# trusted with it: that takes real grades (HIGH_STAKES in evidence.py).

def _break_even(rng: random.Random, level: int) -> Question:
    margin, cost, units = rng.randint(6, 40), rng.randint(8, 90), rng.randint(120, 900)
    text = f"A product sells for {cost + margin} dollars and costs {cost} dollars a unit to make. Fixed costs are "
    if level == 0:
        return Question(text + f"{margin * units} dollars a month. How many units a month must be sold to break even? "
                               "Reply with the number only.", units)
    more = rng.randint(20, 200)
    if level == 1:
        return Question(text + f"{margin * units} dollars a month. How many units a month must be sold for a profit of "
                               f"{margin * more} dollars? Reply with the number only.", units + more)
    cut = rng.randint(1, margin // 2)
    sold = (margin - cut) * rng.randint(10, 60)
    return Question(text + f"{rng.randint(100, 900)} dollars a month, and {sold} units a month are sold. The price is to be "
                           f"cut by {cut} dollar{'s' if cut > 1 else ''}. How many units a month must be sold in total for "
                           "profit to stay the same? Reply with the number only.", sold * margin // (margin - cut))


def _portfolio(rng: random.Random, level: int) -> Question:
    names = ("shares", "bonds", "property", "gold")[:level + 2]
    held = [(n, rng.randint(5, 90) * 1000, rng.choice([r for r in range(-12, 19) if r])) for n in names]
    gain = sum(v * r // 100 for _, v, r in held)
    text = "A portfolio held at the start of the year: " + "; ".join(f"{v} dollars in {n}, which returned {r}%" for n, v, r in held) + ". "
    if level < 2:
        return Question(text + "What was the total gain in dollars, negative for a loss? Reply with the number only.", gain)
    start, fee = sum(v for _, v, _ in held), rng.choice((1, 2))
    return Question(text + f"A fee of {fee}% of the value at the start of the year was then taken. What was the portfolio "
                           "worth at the end, in dollars? Reply with the number only.", start + gain - start * fee // 100)


def _cash_forecast(rng: random.Random, level: int) -> Question:
    months, cash = (3, 4, 6)[level], rng.randint(40, 90) * 100
    sales, costs = [[rng.randint(low, high) * 100 for _ in range(months)] for low, high in ((10, 60), (15, 65))]
    late = level == 2
    owed = rng.randint(10, 60) * 100
    text = (f"A company starts with {cash} dollars in cash. Sales for months 1 to {months}: {', '.join(map(str, sales))}. "
            f"Costs, paid in the same month: {', '.join(map(str, costs))}. ")
    text += (f"Customers pay one month after the sale, and {owed} dollars from the month before month 1 is still to come in. "
             if late else "Customers pay in the month of the sale. ")
    paid, lowest = [owed, *sales] if late else sales, None
    for got, spent in zip(paid, costs):
        cash += got - spent
        lowest = cash if lowest is None else min(lowest, cash)
    return Question(text + "What is the lowest month-end cash balance, negative if overdrawn? Reply with the number only.", lowest)


def financial_analysis(rng: random.Random, level: int) -> Question:
    return rng.choice((_break_even, _portfolio, _cash_forecast))(rng, level)


MAKERS = {"mathematics": mathematics, "reasoning": reasoning, "coding": coding, "extraction": extraction,
          "structured_data": structured_data, "accounting": accounting,
          "financial_analysis": financial_analysis}


def question(family: str, tier: str, rng: random.Random) -> Question:
    return MAKERS[family](rng, LEVEL[tier])
