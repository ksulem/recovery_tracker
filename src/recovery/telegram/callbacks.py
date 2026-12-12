"""Inline-button payloads. Telegram limits callback data to 64 bytes and the
packer uses ":" as separator, so values are short codes (times as "0930")."""

from aiogram.filters.callback_data import CallbackData


class StartCb(CallbackData, prefix="st"):
    kind: str  # morning | evening | ad_hoc
    op: str  # go | later | resume | restart


class AnswerCb(CallbackData, prefix="qa"):
    c: str  # first 8 hex chars of the check-in id — rejects buttons of old check-ins
    q: str  # question id
    op: str  # set | skip | tog | done | fin
    v: str = ""


class SetupCb(CallbackData, prefix="su"):
    field: str  # tz | morning | evening | sday | stime | quiet
    v: str


class SettingsCb(CallbackData, prefix="sm"):
    item: str  # tz | morning | evening | session | quiet | rem | trans


def encode_time(hhmm: str) -> str:
    return hhmm.replace(":", "")


def short_id(checkin_id: object) -> str:
    return str(checkin_id).replace("-", "")[:8]


class NoteCb(CallbackData, prefix="nt"):
    op: str  # disc (to the session list) | park (to parked thoughts)
    m: str  # message id, hex


class SessionCb(CallbackData, prefix="ss"):
    # close | all | keep | skipnote; held — "Сессия прошла" under briefs sent
    # before the button carried its day (the day is then the message's date)
    op: str


class SessionDayCb(CallbackData, prefix="sd"):
    # held        — "Сессия прошла" under a brief; d is the day the brief was made on
    # show        — the mark of the session on d, with the two buttons below
    # move | undo — another date for the mark / remove it
    op: str
    d: str  # ISO date


class DeleteCb(CallbackData, prefix="del"):
    op: str  # yes | no


class BatteryCb(CallbackData, prefix="bt"):
    op: str  # toggle | reserve | setreserve | color | setcolor | back
    v: str = ""


class ThoughtCb(CallbackData, prefix="th"):
    # take | other | walk — the pre-walk offer
    # prev                — "что с ней?" about an earlier walk's thought, then the offer
    # review | act        — reviewing open thoughts one at a time (/later)
    # open | one          — one thought picked by number in /later; its card
    #                       (also the buttons under the walk thought)
    # ssn | keep          — the one-time "move it to the session?" offer
    op: str
    t: str = ""  # thought id, hex
    a: str = ""  # for "act" / "one" / "prev": done | later | session | drop


class FeatureCb(CallbackData, prefix="ft"):
    f: str  # feature set name, or "back"


class CycleCb(CallbackData, prefix="cy"):
    # today | yesterday | other | undo — the first day; on — turn the feature on
    # end | endother | notyet    — the last day ("end" and "notyet" carry the day
    #                              the button was about, so a late tap means that day)
    op: str
    d: str = ""  # for "undo", "end", "notyet": a day, ISO


class PinCb(CallbackData, prefix="pin"):
    c: str  # check-in id, hex: add its "что занимает мысли" note to the session list
