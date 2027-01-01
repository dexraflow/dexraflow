"""Why a step did not finish: eleven classes, chosen by fixed rules from structured evidence.

No model is involved, and nothing here authorises a write. A class says what evidence it needs,
whether a correction can be proposed at all, and what a person has to do.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .model import ENROLL, FAILED, MESSAGE, NOT_EXECUTED, PLACE, REPORTED_SUCCESS, Execution, Step

TRANSIENT, RATE_LIMIT, AMBIGUOUS, AUTHENTICATION, PERMISSION, INVALID_INPUT = (
    "temporary_api_failure", "rate_limiting", "ambiguous_timeout", "authentication_failure", "permission_failure", "invalid_input")
INVALID_MAPPING, MISSING, DUPLICATE, CONCURRENT, UNSUPPORTED = (
    "invalid_property_mapping", "missing_downstream_operation", "duplicate_or_conflicting_records", "concurrent_modification", "unsupported")


@dataclass(frozen=True)
class FailureClass:
    name: str
    title: str
    evidence: str               # what has to be known before anything is proposed
    recoverable: bool           # a correction may be proposed once HubSpot shows the outcome is missing
    verify_first: bool          # wait and look again before concluding anything
    human: bool                 # a person has to step in, whatever HubSpot shows
    strategy: str
    defect: str = ""            # what to fix in the workflow itself, for good
    approval: bool = True       # always: every write needs a person's yes


CLASSES = {c.name: c for c in (
    FailureClass(TRANSIENT, "Temporary API failure", "the step's error, and HubSpot's current values", True, True, False,
                 "Look at HubSpot, then set only what is missing", "Turn on Retry On Fail for this node"),
    FailureClass(RATE_LIMIT, "Rate limiting", "an HTTP 429 in the step's error, and HubSpot's current values", True, False, False,
                 "Set only what is missing, at a bounded pace", "Turn on Retry On Fail with a longer wait, or send fewer requests at once"),
    FailureClass(AMBIGUOUS, "Timeout or lost answer", "HubSpot's current values, read after the settle time", True, True, False,
                 "Never repeat it. Read HubSpot after the settle time, and propose only what is proven missing",
                 "A retry on this node can repeat a write that worked. Make the step check before it writes"),
    FailureClass(AUTHENTICATION, "Expired or invalid credentials", "an HTTP 401 in the step's error, and HubSpot's current values", True, False, False,
                 "Set only what is missing, with Dexraflow's own key", "Renew the HubSpot credential in n8n. Until then every run fails"),
    FailureClass(PERMISSION, "Insufficient permissions", "an HTTP 403 in the step's error, and HubSpot's current values", True, False, False,
                 "Set only what is missing, with Dexraflow's own key", "Add the missing scope to the HubSpot credential in n8n"),
    FailureClass(INVALID_INPUT, "Invalid or missing input", "the authoritative value in the execution", False, False, True,
                 "None. Dexraflow does not guess a value", "Check what the earlier step produced, and handle the empty or invalid case"),
    FailureClass(INVALID_MAPPING, "Invalid property mapping", "the policy's mapping, the source value, and what the workflow wrote", True, False, False,
                 "Set the mapped property from the authoritative value", "Correct the property mapping in the n8n node"),
    FailureClass(MISSING, "Step did not take effect", "an ended execution, and HubSpot's current values", True, False, False,
                 "Set only what is missing", "Fix the step that stopped the workflow"),
    FailureClass(DUPLICATE, "Duplicate or conflicting records", "exactly one matching record", False, False, True,
                 "None. A person has to choose the record", "Look records up by a unique id"),
    FailureClass(CONCURRENT, "Changed by someone else", "the time each value was last changed", False, False, True,
                 "None. The newer change is kept"),
    FailureClass(UNSUPPORTED, "Unknown or unsupported", "evidence that Dexraflow cannot read or does not support", False, True, True,
                 "None. Look into it by hand"),
)}

NEVER_SENT = ("ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "EHOSTUNREACH")
CRASHED = "CRASHED"             # the tool stopped in the middle of the step
LOST = (CRASHED, "ECONNABORTED", "ETIMEDOUT", "ESOCKETTIMEDOUT", "ECONNRESET", "EPIPE")
_LOST_TEXT = re.compile(r"timed? ?out|socket hang up|connection (?:was )?(?:aborted|reset|closed)|aborted", re.I)
_NO_PROPERTY = re.compile(r"PROPERTY_DOESNT_EXIST|property .{0,80}does ?n.t exist|property .{0,80}does not exist", re.I)

# Slack answers HTTP 200 also when it refuses, and names the reason. With these it did not post.
# https://docs.slack.dev/reference/methods/chat.postMessage, checked 2026-12-29. Any other reason, such as
# internal_error ("some aspect of the operation" may have succeeded), leaves it open.
SLACK_REFUSED = {
    **dict.fromkeys(("invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"), AUTHENTICATION),
    **dict.fromkeys(("missing_scope", "not_in_channel", "channel_not_found", "restricted_action", "no_permission", "access_denied", "ekm_access_denied",
                     "not_allowed_token_type", "team_access_not_granted"), PERMISSION),
    **dict.fromkeys(("ratelimited", "rate_limited"), RATE_LIMIT),
    **dict.fromkeys(("is_archived", "no_text", "msg_too_long", "invalid_blocks", "invalid_blocks_format", "invalid_arguments"), INVALID_INPUT),
}
# What n8n 2.50.21's Slack node says: the bare word, or in its version 1 the whole answer. It drops the HTTP
# status, so a 429, 401 or 403 is only told by the sentence n8n uses for it. So does any node of n8n that is set to continue on fail.
_SLACK = re.compile(r'Slack error response: (?:"?|\{.*?"error":")([a-z_]+)"')
_SAYS_STATUS = {"The service is receiving too many requests from you": RATE_LIMIT, "Authorization failed - please check your credentials": AUTHENTICATION,
                 "Forbidden - perhaps check your credentials?": PERMISSION}
# lemlist: 409 since 2026-12-01, 400 with the same words before
_IN_CAMPAIGN = re.compile(r"already in the campaign|LEAD_ALREADY_IN_CAMPAIGN", re.I)
_TAKEN = re.compile(r"already in (?:other|another) campaign|LEAD_ALREADY_IN_OTHER|already belongs to another contact", re.I)
_SLACK_SCOPE = re.compile(r"Slack credential is missing required|Slack operation requires a user token", re.I)


def defect(cls: str, kind: str) -> str:
    """What to fix in the workflow, for the service this kind of step talks to."""
    if kind == MESSAGE and cls == INVALID_INPUT:
        return "Check the text the step sends, and that the channel is not archived"
    if kind == MESSAGE and cls == PERMISSION:
        return "Check that the Slack app n8n uses has the scope chat:write and is in the channel"
    if kind == ENROLL and cls == INVALID_INPUT:
        return "Check the campaign's id and the address and values the step sends"
    if kind == ENROLL and cls == PERMISSION:
        return "Check that the lemlist user whose key n8n uses may create contacts and companies"
    if kind == ENROLL and cls == DUPLICATE:
        return "Find out which campaign or contact has the address already, and let the step expect that"
    if kind == ENROLL and cls == AMBIGUOUS:
        return "A retry on this node is safe: lemlist refuses a lead that is in the campaign already"
    return CLASSES[cls].defect.replace("the HubSpot credential", f"the {PLACE[kind]} credential") if kind in PLACE else CLASSES[cls].defect


def added_lead(step: Step) -> bool:
    """n8n's record says that this step added the lead, or that lemlist had it in the campaign."""
    return step.state == REPORTED_SUCCESS or step.state == FAILED and bool(step.error and _IN_CAMPAIGN.search(step.error.message))


def answers(items: list[dict], nested: bool) -> list[dict]:
    """What the service said, for each item. `nested`: under `body`, where an HTTP Request node puts it with "Include Response Headers and Status"."""
    return [x["body"] if nested and isinstance(x.get("body"), dict) and not x.get("error") else x for x in items]


def lead_in(execution: Execution, campaign: str, email: str, nested: bool = False) -> bool:
    """Did any step of this execution hand on lemlist's own answer that this lead is in the campaign? Under
    whatever name, and also when another item of the step failed. The lead's id tells it from data that only
    names a campaign and an address. `nested`: also under `body`, see `answers`."""
    items = [x for s in execution.steps.values() for x in s.items]
    items += answers(items, True) if nested else []
    return any(str(x.get("_id", "")).startswith("lea_") and x.get("campaignId") == campaign and not x.get("error")
               and str(x.get("email", "")).strip().casefold() == email.strip().casefold() for x in items)


def may_have_added(step: Step) -> bool:
    """Not a clear yes, but no clear no either."""
    if step.state == NOT_EXECUTED:
        return False
    said = [str(x["error"].get("message", "") if isinstance(x["error"], dict) else x["error"]) for x in step.items if x.get("error")]
    return step.state != FAILED or classify_step(step, ENROLL)[1] or any(_IN_CAMPAIGN.search(x) or _LOST_TEXT.search(x) for x in said)


def _refusal(step: Step, kind: str) -> str | None:
    """Why the service did not do it, when that is certain. Only the policy says which of them a step talks to."""
    if step.state != FAILED or not step.error:
        return None
    said = step.error.message.strip()
    if kind not in PLACE:                   # n8n's own HubSpot node can leave out the number of a 429 too
        return RATE_LIMIT if step.error.http_status is None and said.startswith(next(iter(_SAYS_STATUS))) else None
    if kind == ENROLL and (_IN_CAMPAIGN.search(said) or _TAKEN.search(said)):
        return DUPLICATE
    if step.error.http_status is not None:
        return None
    status = next((cls for words, cls in _SAYS_STATUS.items() if said.startswith(words)), None)
    if kind == ENROLL:
        return status
    if _SLACK_SCOPE.search(said):
        return PERMISSION
    found = _SLACK.search(said)
    return status or SLACK_REFUSED.get(found[1] if found else said)         # an HTTP Request node hands on the bare word


def classify_step(step: Step, kind: str = "") -> tuple[str, bool]:
    """(class, ambiguous). Ambiguous: the write may have reached HubSpot, whatever n8n says.
    With Retry On Fail n8n keeps only the last try, so an earlier one may have worked. A sub-workflow
    or a script can have done its work before the part that failed."""
    refused = _refusal(step, kind)
    cls, ambiguous = (refused, False) if refused else _classify(step)
    return cls, ambiguous or (step.state == FAILED and (step.retried or step.opaque))


def _classify(step: Step) -> tuple[str, bool]:
    if step.state == NOT_EXECUTED:
        return MISSING, False
    if step.state == REPORTED_SUCCESS:
        return MISSING, True
    if step.state != FAILED or step.error is None:
        return AMBIGUOUS, True
    e = step.error
    if e.http_status == 401:
        return AUTHENTICATION, False
    if e.http_status == 403:
        return PERMISSION, False
    if e.http_status == 429:
        return RATE_LIMIT, False
    if e.http_status == 409:
        return DUPLICATE, False
    if e.http_status == 408 or (e.http_status is None and (e.code in LOST or _LOST_TEXT.search(e.message))):
        return AMBIGUOUS, True
    if e.http_status and e.http_status >= 500:
        return (AMBIGUOUS if e.http_status == 504 else TRANSIENT), True
    if e.code in NEVER_SENT:
        return TRANSIENT, False
    if e.http_status and 400 <= e.http_status < 500:
        return (INVALID_MAPPING if _NO_PROPERTY.search(e.message) else INVALID_INPUT), False
    return UNSUPPORTED, True
