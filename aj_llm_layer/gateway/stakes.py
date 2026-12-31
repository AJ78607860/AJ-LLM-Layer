"""Is a risky word in a question really a risk, or only a word in it?

understand.py sends any question holding a high-stakes or irreversible word to the strongest, dearest models. The lists
are broad on purpose, so they also catch "Translate 'the baby is asleep'" and "Fix the CSS of the Pay button". This
module takes out the words that carry no risk where they stand. Whatever is left still counts, and it leans one way:

* A word is taken out only in a case described here. Anything else stays high-stakes.
* Medicines, symptoms, debt, law and the like count even in a text to translate or write.
* Nothing but fixed phrases is taken out when the model has tools, because then it may act and not only answer, or when
  the person's earlier questions were high-stakes.
* A question eased this way still gets at least the standard tier, never the fast one.
"""
from __future__ import annotations

import re


def _any(*words: str) -> str:
    return r"\b(?:" + "|".join(words) + r")\b"


# Names of things. The word means something else here, whoever asks and whatever the model can do.
_THINGS = re.compile("|".join((
    _any(r"(?:pay|buy|sell|cancel|delete|erase|dismiss|transfer|refund|withdraw|unsubscribe|deactivate|checkout|payment) "
         r"(?:button|icon|label|link|menu|modal|dialog|tooltip|screen|tab|key)s?",
         r"password (?:field|input|box|placeholder|label|icon)s?",
         r"pay(?:s|ing)? (?:close |more |special )?attention", r"pays? (?:a )?(?:tribute|homage|compliment)",
         r"baby (?:names?|showers?|shoes|clothes|photos?|blue|grand|carrots?|spinach|boomers?)",
         r"trade (?:winds?|unions?|shows?|fairs?|routes?)", r"transfer learning", r"wire ?frames?", r"cryptograph\w*",
         r"burns night", r"doctor who", r"doctor strange", r"blood (?:oranges?|moon)", r"pain au chocolat",
         r"(?:tennis|basketball|badminton|squash|volleyball|food) courts?", r"alcohol[- ]free", r"non-alcoholic"),
)), re.I)

# Editing that an undo brings back. Not in a database, and not when the model could do it itself.
_UNDOABLE = re.compile(_any(r"delet(?:e|es|ing) (?:(?:a|an|the|all|every|blank|empty|extra|duplicate|hidden) ){1,3}"
                            r"(?:rows?|columns?|cells?|lines?|slides?|pages?|spaces?|page breaks?)"), re.I)
_DATA = re.compile(_any(r"sql", r"tables?", r"database", r"db", r"prod(?:uction)?", r"server", r"records?", r"api"), re.I)

# Everyday subjects and verbs that only matter if it is happening to someone, or is about to be done.
_SUBJECTS = (r"baby", r"infant", r"newborn", r"toddler", r"doctor", r"gp", r"hospital", r"ambulance", r"police",
             r"burns?", r"alcohol", r"benefits", r"savings", r"temperature of",
             r"fired", r"visa")
_DEEDS = (r"cancel\w*", r"terminat\w*", r"dismiss\w*", r"unsubscribe", r"deactivat\w*")
_MONEY_AND_DATA = (r"delet\w*", r"eras\w*", r"wip(?:e|es|ed|ing)", r"destroy\w*", r"overwrit\w*", r"pay(?:s|ing|ment|ments)?",
                   r"refund\w*", r"withdraw\w*", r"sell(?:ing)?", r"trad(?:e|es|ing)", r"transfer\w*")
_BOOKS = (r"payments?", r"refund(?:s|ed)?", r"transfer(?:s|red)?", r"tax(?:es)?", r"loans?", r"savings", r"withdrawals?",
          r"trad(?:e|es|ing)", r"terminat\w*", r"cancel\w*")

_PLEASE = r"^\W*(?:(?:please|hi|hello|hey|can you|could you|would you|will you|i need you to|help me(?: to)?)[\s,]+)*"
_WORDS_ONLY = re.compile(_PLEASE + r"(?:translate|how do (?:you|i) say|proofread|rewrite|reword|rephrase|shorten|polish|"
                         r"summari[sz]e|write|draft|compose|(?:tell|give) (?:me|us) an? (?:\w+ )?(?:joke|riddle|limerick|poem|"
                         r"story|slogan|caption|pun))\b", re.I)
_PROGRAM = re.compile(_any(r"scripts?", r"code", r"functions?", r"programs?", r"quer(?:y|ies)", r"sql", r"bash", r"shell",
                           r"commands?", r"macros?", r"python", r"javascript"), re.I)
_CODE_ONLY = re.compile(_PLEASE + r"(?:fix|write|add|style|centre|center|align|refactor|rename|build|create|make|debug|"
                        r"test|explain|convert|implement|how (?:do|can) i)\b", re.I)
_BOOKS_ONLY = re.compile(_PLEASE + r"(?:record|journal|categori[sz]e|classify|reconcile|explain|describe|how (?:do|should|"
                         r"would) (?:i|we|you) (?:record|post|journal|book|account for|treat|classify|categori[sz]e|"
                         r"reconcile)|what (?:is|are) the (?:journals?|journal entr\w+|double[- ]entry|entries|entry)|"
                         r"post (?=.{0,80}\b(?:ledger|journal|accruals?|prepayments?)\b))\b", re.I)
_HISTORY = re.compile(r"^\W*(?:who|when|where|(?:in )?(?:which|what) (?:country|city|year|century|film|book))\s+(?:\w+\s+)?"
                      r"(?:was|were|did|invented|discovered|founded|wrote|painted|composed|directed|played|sang|won)\b", re.I)

# Any of these and nothing is eased: someone wants advice, is in trouble, or asks for the deed itself.
_FOR_REAL = re.compile("|".join((
    _any(r"should (?:i|we|he|she|they)", r"(?:can|could|may|must|am|are|do) (?:i|we) (?!say|record|post|journal|book|account|"
         r"treat|classify|categori[sz]e|reconcile|add|centre|center|style|align|write|make|build|create|convert|implement|"
         r"test|fix)\w+", r"is it (?:ok|okay|safe|legal|normal|bad|dangerous|too late)", r"safe(?:ly)?", r"danger\w*",
         r"advi[cs]e", r"what (?:to do|do i do|happens if)", r"tell me (?:if|whether|what to)", r"owe[ds]?", r"penalt\w+",
         r"ill", r"sick", r"unwell", r"hurt\w*", r"chok\w+", r"cry(?:ing)?", r"won'?t", r"stopped", r"not (?:breathing|"
         r"waking|moving|responding)", r"urgent(?:ly)?", r"died?", r"dying", r"dead", r"kill\w*", r"weapons?", r"mg", r"ml",
         r"milligrams?", r"threat\w*", r"assault\w*", r"abus\w+", r"accus\w+", r"charged with",
         r"(?:then|and|also) (?:please )?(?:pay|send|transfer|wire|delete|erase|wipe|cancel|sell|buy|refund|submit|"
         r"terminate|close)",
         r"(?:make|send|issue|process|authori[sz]e|approve|release|initiate|schedule|execute) (?:\w+ ){0,3}(?:payments?|"
         r"refunds?|transfers?|withdrawals?|trades?)"),
)), re.I)
_ABOUT_SOMEONE = re.compile(_any(r"i", r"i'm", r"me", r"my", r"we", r"our", r"you", r"your"), re.I)


def _without(words: tuple[str, ...], text: str) -> str:
    return re.sub(_any(*words), " ", text, flags=re.I)


def what_matters(text: str, family: str, *, may_act: bool = False, risky_before: bool = False) -> str:
    """The text without the risky words that carry no risk where they stand. What is left is what to judge."""
    text = _THINGS.sub(" ", text)
    if may_act or risky_before:
        return text
    if not _DATA.search(text):
        text = _UNDOABLE.sub(" ", text)
    if _FOR_REAL.search(text):
        return text
    if family in ("translation", "writing", "conversation") and _WORDS_ONLY.search(text) \
            and not _PROGRAM.search(text):
        return _without(_SUBJECTS + _DEEDS + _MONEY_AND_DATA, text)
    if family == "coding" and _CODE_ONLY.search(text):
        return _without(_SUBJECTS + _DEEDS, text)
    if family in ("accounting", "structured_data", "conversation", "reasoning") and _BOOKS_ONLY.search(text):
        return _without(_BOOKS, text)
    if _HISTORY.search(text) and not _ABOUT_SOMEONE.search(text):
        return ""
    return text
