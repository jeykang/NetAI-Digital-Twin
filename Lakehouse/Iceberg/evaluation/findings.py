#!/usr/bin/env python3
"""What the input check finds (check_inputs.py): one answer to every question, with the numbers behind it.

A question is never only whether the data fit as they should. It asks the same again for the mistakes that are
easily made, because a fit means little when a mistake would fit as well: from a drive straight to the east nobody can
tell whether its velocities are in the vehicle's frame or in the world's. So there are four answers:

  passed          it fits, and the usual mistakes would not
  failed          it does not fit. The text names the mistake that would explain it, if one does
  not measured    this material cannot tell, and the text says why. That is no pass
  does not apply  there is nothing to ask, by the sheet
"""
from __future__ import annotations

from typing import Collection, Dict, List, Optional, Sequence

PASSED, FAILED, NOT_MEASURED, NOT_APPLICABLE = "passed", "failed", "not measured", "does not apply"

PROMISED = "as promised"        # the first reading of every question, the others are mistakes
FITS = 0.8                      # what is promised has to explain this share of the cases
APART = 0.2                     # and a mistake has to explain so much less, or the cases cannot tell the two apart
FEW = 5                         # fewer cases say nothing


def finding(check: str, answer: str, text: str, mistake: Optional[str] = None) -> dict:
    return {"check": check, "answer": answer, "text": text, "mistake": mistake}


def settle(check: str, claim: str, cases: str, clips: Dict[str, Optional[dict]], some: bool = False, sure: bool = True) -> dict:
    """The answer to one question. `clips` has {reading: an array that says of every case whether this reading explains
    it} of every clip, or None where there was nothing to measure. `claim` and `cases` are for the text: "<the velocity
    fits the way driven> in 98% of 240 <half seconds>", and a reading completes "it would if ...".

    some   only some of what is in the arrays are cases, and nobody knows which: a track says something about the frame
           of the boxes if it stands still. Those count that what is promised explains, or the best of the mistakes
    sure   False where the data may be too rough for what is promised. Then only a mistake that fits is a failure"""
    there = {clip: e for clip, e in clips.items() if e and len(e[PROMISED])}
    readings = [r for r in next(iter(there.values()), {PROMISED: None}) if r != PROMISED]
    if some and there and readings:
        best = max(readings, key=lambda r: sum(int(e[r].sum()) for e in there.values()))
        there = {clip: {r: e[r][e[PROMISED] | e[best]] for r in e} for clip, e in there.items()}
        there = {clip: e for clip, e in there.items() if len(e[PROMISED])}
    n = sum(len(e[PROMISED]) for e in there.values())
    if n < FEW:
        return finding(check, NOT_MEASURED, f"only {n} {cases} in {len(clips)} clips")
    fits, *shares = (sum(int(e[r].sum()) for e in there.values()) / n for r in (PROMISED, *readings))
    share = dict(zip(readings, shares))
    wrong = [clip for clip, e in there.items() if len(e[PROMISED]) >= FEW and e[PROMISED].mean() < FITS]
    text = f"{claim} in {fits:.0%} of {n} {cases}"
    mistake = max(share, key=share.get, default=None)
    if fits < FITS or len(wrong) > max(1.0, len(there) / 10):
        if mistake and share[mistake] >= max(FITS, fits + APART):
            return finding(check, FAILED, f"{text}. It would in {share[mistake]:.0%} if {mistake}", mistake)
        if not sure:
            return finding(check, NOT_MEASURED, f"{text}, and none of the usual mistakes would explain more: too rough to tell")
        where = f". Wrong in {len(wrong)} of {len(there)} clips, such as {', '.join(wrong[:3])}" if 0 < len(wrong) < len(there) else (
            ". None of the usual mistakes explains it")
        return finding(check, FAILED, text + where)
    if mistake and share[mistake] > fits - APART:
        return finding(check, NOT_MEASURED, f"{text}, but it would in {share[mistake]:.0%} as well if {mistake}")
    return finding(check, PASSED, text + (f". Not in {wrong[0]}" if wrong else ""))


def covers(waiver: str, check: str) -> bool:
    """Whether a waiver of a sheet is about this question. "input" is about all questions that begin with this word."""
    return check == waiver or check.startswith(waiver + " ")


def in_order(findings: List[dict], after: Dict[str, Sequence[str]], waived: Collection[str] = ()) -> List[dict]:
    """The findings, without failures that only follow from another one: a cloud cannot lie in boxes that are in the
    wrong place. `after` names the questions that have to be settled before one, by the first word of each. Of two that
    need each other, the one that can name the mistake stands. What is `waived` fails for good, so nothing waits for it:
    it would hide every failure to come."""
    failing: Dict[str, dict] = {}
    for f in findings:
        if f["answer"] == FAILED and not any(covers(waiver, f["check"]) for waiver in waived):
            failing.setdefault(f["check"].split()[0], f)
    place = {name: (f["mistake"] is None, k) for k, (name, f) in enumerate(failing.items())}

    def cause(name: str) -> Optional[str]:
        for before in after.get(name, ()):
            if before in failing and not (name in after.get(before, ()) and place[name] < place[before]):
                return cause(before) or failing[before]["check"]
        return None

    out = []
    for f in findings:
        first = cause(f["check"].split()[0]) if f["answer"] == FAILED else None
        out.append(finding(f["check"], NOT_MEASURED, f"only once {first} is right") if first else f)
    return out


def failed(findings: List[dict]) -> List[dict]:
    return [f for f in findings if f["answer"] == FAILED]


def lines(findings: List[dict]) -> str:
    wide = max((len(f["check"]) for f in findings), default=0)
    return "\n".join(f"  {f['answer']:14}  {f['check']:{wide}}  {f['text']}" for f in findings)
