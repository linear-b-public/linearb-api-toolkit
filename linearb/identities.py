"""
Identity-aware user matching (merged users / connected identities).

LinearB unifies several identities — LinearB logins ("platform users") and git /
PM / other integration accounts ("contributors") — under one user. GET
/api/v1/users returns them under `connected_users`:

    {
      "id": 3185669,                       # the unified user (== its primary's origin_id)
      "email": "alice@acme.com",           # the primary identity's email — may be null
      "connected_users": {
        "platform_users": [{"origin_id": ..., "email": ..., ...}],
        "contributors":   [{"origin_id": ..., "email": ..., "sensor_type_id": 1,
                            "sensor_name": "Github", ...}]
      }
    }

Matching a CSV email against only the top-level `email` misses people whose
address lives on a merged identity (or whose primary has no email at all), and
the sync then creates a duplicate user. Everything here matches against the
primary email AND every connected identity's email.

All functions are pure (no API calls) and operate on the raw API dicts.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

PLATFORM_USER = "platform_user"
CONTRIBUTOR   = "contributor"

# sensor_type_id is the integration *category*, not the vendor. Category names
# are accepted as priority tokens; a vendor ("github", "jira", "copilot") is
# matched against the identity's sensor_name instead.
SENSOR_TYPES = {
    1: "git",
    2: "pm",
    3: "hr",
    4: "collaboration",
    5: "cicd",
    6: "sso",
    7: "ai",
}
SENSOR_ALIASES = {name: type_id for type_id, name in SENSOR_TYPES.items()}


# ── Text helpers ──────────────────────────────────────────────────────────────

# Invisible characters that are copy/paste noise and never part of a name.
# Deliberately NOT all of Unicode category Cf: ZWNJ (U+200C) and ZWJ (U+200D)
# are meaningful in Persian, Hindi, Arabic and other scripts (and in emoji),
# and other Cf characters (Arabic number signs U+0600–0605, emoji tag
# characters) carry meaning too. Stripping those would silently rename people
# and teams, and break matching against existing team names.
INVISIBLE_CHARS = frozenset(
    "­"            # soft hyphen
    "؜"            # Arabic letter mark
    "​"            # zero-width space
    "‎‏"      # left-to-right / right-to-left mark
    "‪‫‬‭‮"   # bidi embeddings / overrides
    "⁠"            # word joiner
    "⁦⁧⁨⁩"         # bidi isolates
    "﻿"            # BOM / zero-width no-break space
)


def strip_invisible(s: Optional[str]) -> Optional[str]:
    """
    Remove invisible copy/paste noise (INVISIBLE_CHARS: zero-width space, BOM,
    bidi marks, soft hyphen, word joiner). None passes through.

    Exports copied out of web UIs carry these silently; a zero-width space in a
    team name makes team creation fail with HTTP 400. ZWNJ / ZWJ and other
    meaningful format characters are kept (see INVISIBLE_CHARS).
    """
    if s is None:
        return None
    return "".join(ch for ch in s if ch not in INVISIBLE_CHARS)


_WARNED_TEAM_NAMES: set = set()


def clean_team_name(name: Optional[str]) -> Optional[str]:
    """
    Team names LinearB can store: every Unicode format character (category Cf)
    removed, including ZWNJ / ZWJ.

    POST /api/v2/teams rejects such names per item with
    "Name contains invalid control or formatting characters" (the job still
    reports `completed`). Persian / Hindi / accented text itself is accepted,
    so only the format characters go. Person names are different: the users
    endpoint stores ZWNJ / ZWJ, so they are NOT cleaned this way (see
    strip_invisible).

    Each changed name is logged once per process so the change is never
    silent. None passes through.
    """
    if name is None:
        return None
    cleaned = "".join(ch for ch in name if unicodedata.category(ch) != "Cf")
    if cleaned != name and name not in _WARNED_TEAM_NAMES:
        _WARNED_TEAM_NAMES.add(name)
        removed = sorted({f"U+{ord(ch):04X}" for ch in name if unicodedata.category(ch) == "Cf"})
        logger.warning(f"  ⚠ Team name '{cleaned}' had invisible formatting characters "
                       f"{', '.join(removed)} removed — LinearB rejects them in team names")
    return cleaned


def norm_email(email: Optional[str]) -> str:
    """
    Matching key for an email: lowercase, trimmed, with every Unicode format
    character (category Cf) removed — none is valid in an email address, and
    this key is only compared, never written back to LinearB. '' for None/blank.
    """
    e = "".join(ch for ch in (email or "") if unicodedata.category(ch) != "Cf")
    return e.strip().lower()


def email_domain(email: Optional[str]) -> Optional[str]:
    e = norm_email(email)
    return e.rsplit("@", 1)[1] if "@" in e else None


def normalize_domains(domains: Iterable[str]) -> set[str]:
    """'@Acme.com ' → 'acme.com'. Blank entries are dropped."""
    return {d.strip().lower().lstrip("@") for d in domains if d and d.strip()}


# ── Identity accessors ────────────────────────────────────────────────────────

def identities(user: dict) -> list[dict]:
    """
    The user's connected identities, each a copy of the API record with a
    `_source` key added (PLATFORM_USER or CONTRIBUTOR).
    """
    cu = user.get("connected_users") or {}
    if not isinstance(cu, dict):
        return []
    out = [{**x, "_source": PLATFORM_USER} for x in cu.get("platform_users") or []]
    out += [{**x, "_source": CONTRIBUTOR} for x in cu.get("contributors") or []]
    return out


def user_emails(user: dict) -> set[str]:
    """Every lowercase email on the user: primary plus all connected identities."""
    emails = {norm_email(user.get("email"))}
    emails.update(norm_email(i.get("email")) for i in identities(user))
    emails.discard("")
    return emails


def has_linearb_login(user: dict) -> bool:
    """
    True when a LinearB login (platform user) is merged into this user.
    Without connected_users we can't tell, so assume True — never risk
    creating a duplicate login.
    """
    ids = identities(user)
    if not ids:
        return True
    return any(i["_source"] == PLATFORM_USER for i in ids)


def current_primary(user: dict) -> Optional[dict]:
    """The identity that is currently primary (origin_id == user id), if listed."""
    return next((i for i in identities(user) if i.get("origin_id") == user.get("id")), None)


def describe_source(identity: dict) -> str:
    """Short label for logs, e.g. 'linearb' or 'git (Github)'."""
    if identity.get("_source") == PLATFORM_USER:
        return "linearb"
    type_id = identity.get("sensor_type_id")
    category = SENSOR_TYPES.get(type_id, f"sensor {type_id}")
    name = identity.get("sensor_name")
    return f"{category} ({name})" if name else category


def matches_source(identity: dict, token: str) -> bool:
    """
    Whether an identity matches one priority token:
      "linearb"                         → a LinearB login (platform user)
      a category (git, pm, hr, collaboration, cicd, sso, ai) or a
      sensor_type_id number             → a contributor of that category
      anything else                     → a contributor whose sensor_name contains it
                                          (e.g. "github", "jira", "copilot")
    """
    token = token.strip().lower()
    if token == "linearb":
        return identity.get("_source") == PLATFORM_USER
    if identity.get("_source") == PLATFORM_USER:
        return False
    type_id = SENSOR_ALIASES.get(token, int(token) if token.isdigit() else None)
    if type_id is not None:
        return identity.get("sensor_type_id") == type_id
    return token in (identity.get("sensor_name") or "").lower()


def source_counts(users: Iterable[dict]) -> dict[str, int]:
    """{source label: number of users having at least one identity of it}."""
    counts: dict[str, int] = {}
    for user in users:
        for label in {describe_source(i) for i in identities(user)}:
            counts[label] = counts.get(label, 0) + 1
    return counts


# ── Resolution: desired (CSV) users → platform users ──────────────────────────

@dataclass
class Resolution:
    """
    Outcome of matching desired users against platform users.

    resolved   {email: (desired_row, platform_user)} — exactly one user matches
    unresolved {email: desired_row}                  — no user has this email
    split      {email: (desired_row, [users])}       — several users have it
                                                       (one person, multiple records:
                                                       merge them in the LinearB UI)
    invalid    [(platform_user, [emails])]           — one user matches several
                                                       desired emails (two people
                                                       merged together: unmerge in UI)
    invalid_emails  the desired emails tied up in `invalid` — never auto-created
    """
    resolved:   dict[str, tuple[dict, dict]]        = field(default_factory=dict)
    unresolved: dict[str, dict]                     = field(default_factory=dict)
    split:      dict[str, tuple[dict, list[dict]]]  = field(default_factory=dict)
    invalid:    list[tuple[dict, list[str]]]        = field(default_factory=list)

    @property
    def invalid_emails(self) -> set[str]:
        return {e for _, emails in self.invalid for e in emails}

    def counts(self) -> str:
        return (f"resolved {len(self.resolved)} | not found {len(self.unresolved)} | "
                f"split {len(self.split)} | invalid {len(self.invalid)}")


def collapse_desired(rows: Iterable[dict]) -> dict[str, dict]:
    """
    Collapse desired rows by lowercase email; the last row wins.

    One row per (person, team) is normal, so duplicates aren't an error — but a
    duplicate with a different name means bad input and is warned about.
    Rows without an email are dropped with a warning.
    """
    out: dict[str, dict] = {}
    conflicts: dict[str, set[str]] = {}
    missing = 0
    for row in rows:
        email = norm_email(row.get("email"))
        if not email:
            missing += 1
            continue
        prev = out.get(email)
        if prev is not None:
            a, b = (prev.get("name") or "").strip(), (row.get("name") or "").strip()
            if a and b and a != b:
                conflicts.setdefault(email, set()).update({a, b})
        out[email] = row
    if missing:
        logger.warning(f"  ⚠ {missing} row(s) with no email skipped")
    for email, names in sorted(conflicts.items()):
        logger.warning(f"  ⚠ {email} appears with different names {sorted(names)} — last row wins")
    return out


def resolve_users(desired: Iterable[dict], platform_users: Iterable[dict]) -> Resolution:
    """
    Match each desired user (dict with at least "email") to platform users by
    the primary email OR any connected identity's email (case-insensitive).
    """
    wanted = collapse_desired(desired)
    matches: dict[str, list[dict]] = {e: [] for e in wanted}
    res = Resolution()

    for user in platform_users:
        hit = sorted(user_emails(user) & wanted.keys())
        if len(hit) > 1:
            res.invalid.append((user, hit))
            continue
        for email in hit:
            matches[email].append(user)

    tied = res.invalid_emails
    for email, row in wanted.items():
        users = matches[email]
        if email in tied and not users:
            continue                    # reported under invalid, not as missing
        if not users:
            res.unresolved[email] = row
        elif len({u.get("id") for u in users}) > 1:
            res.split[email] = (row, users)
        else:
            res.resolved[email] = (row, users[0])
    return res


def email_index(platform_users: Iterable[dict]) -> dict[str, list[dict]]:
    """{email: [users having it as primary or connected identity]} (deduped by id)."""
    index: dict[str, list[dict]] = {}
    for user in platform_users:
        for email in user_emails(user):
            bucket = index.setdefault(email, [])
            if all(u.get("id") != user.get("id") for u in bucket):
                bucket.append(user)
    return index


def pick_split_user(email: str, users: list[dict]) -> Optional[dict]:
    """
    For a split email, the one user whose *primary* email is `email`, if exactly
    one — matching the pre-identity-aware behaviour. None when ambiguous.
    """
    primary = [u for u in users if norm_email(u.get("email")) == norm_email(email)]
    return primary[0] if len(primary) == 1 else None


# ── Primary identity planning ─────────────────────────────────────────────────

def plan_primary_by_email(user: dict, desired_email: Optional[str]) -> Optional[dict]:
    """
    The connected identity whose email is `desired_email` and should become the
    user's primary, or None when nothing needs to change (already primary, or
    no identity carries that email).
    """
    desired = norm_email(desired_email)
    if not user.get("id") or not desired or norm_email(user.get("email")) == desired:
        return None
    for ident in identities(user):
        if (ident.get("origin_id")
                and ident["origin_id"] != user["id"]
                and norm_email(ident.get("email")) == desired):
            return ident
    return None


def plan_primary_by_source(
    user: dict,
    priority: list[str],
    require_email: bool = True,
    domains: Optional[set[str]] = None,
) -> Optional[dict]:
    """
    The identity that should become the user's primary according to `priority`
    (most preferred source first), or None when nothing changes.

    Sources are tried in order. If the current primary is of that source it is
    kept. Otherwise an *eligible* identity of that source is chosen — one with
    an email (unless require_email=False) on one of `domains` (when given) —
    preferring the identity whose email equals the user's current email, then
    any with an email, then the lowest origin_id. A source with no eligible
    identity is skipped, so nobody is switched to an identity that would lose
    or worsen their email.
    """
    if not user.get("id"):
        return None
    current_email = norm_email(user.get("email"))

    def eligible(i: dict) -> bool:
        if require_email and not i.get("email"):
            return False
        if domains and email_domain(i.get("email")) not in domains:
            return False
        return True

    for token in priority:
        candidates = [i for i in identities(user) if i.get("origin_id") and matches_source(i, token)]
        if any(i["origin_id"] == user["id"] for i in candidates):
            return None
        candidates = [i for i in candidates if eligible(i)]
        if candidates:
            return min(candidates, key=lambda i: (
                norm_email(i.get("email")) != current_email,
                not i.get("email"),
                i["origin_id"],
            ))
    return None


# ── Unmerge planning (invalid users) ──────────────────────────────────────────

def primary_email(user: dict) -> str:
    """The user's primary email: top-level email, else the primary identity's."""
    email = norm_email(user.get("email"))
    if not email:
        cur = current_primary(user)
        email = norm_email(cur.get("email")) if cur else ""
    return email


def plan_unmerge(user: dict, matched_emails: Iterable[str]) -> tuple[Optional[str], list[dict]]:
    """
    For a user wrongly merged across several desired people (`matched_emails`,
    lowercase), decide who keeps the user and which identities to split out.

    The person whose email is the user's primary keeps it (the API can't unmerge
    the primary anyway). Every other identity whose email is one of the other
    desired emails is split out. Identities with no email, or an email not in
    the CSV, stay — their owner can't be told from the input.

    Returns (keeper_email, identities_to_unmerge); (None, []) when the primary's
    email isn't one of `matched_emails`, i.e. there's no safe keeper.
    """
    matched = {norm_email(e) for e in matched_emails}
    keeper = primary_email(user)
    if not keeper or keeper not in matched:
        return None, []
    others = matched - {keeper}
    out = [i for i in identities(user)
           if i.get("origin_id") and i["origin_id"] != user.get("id")
           and norm_email(i.get("email")) in others]
    return keeper, out


def unclear_unmerges(keeper: str, matched_emails: Iterable[str],
                     names: dict[str, Optional[str]]) -> set[str]:
    """
    The matched emails (other than `keeper`) that can't be shown to belong to
    a different person than the keeper, so must not be split out.

    A CSV can list one person under several addresses (work + personal, old +
    new). Those addresses being merged under one user is correct, and an
    unmerge can't be undone via the API, so an email is only split out when
    its CSV name is present and differs (case-insensitively) from the keeper's.
    `names` maps lowercase email → CSV name.
    """
    k = _name_key(names, keeper)
    return {e for e in (norm_email(m) for m in matched_emails)
            if e != keeper and (not k or not _name_key(names, e) or _name_key(names, e) == k)}


def one_person(matched_emails: Iterable[str], names: dict[str, Optional[str]]) -> bool:
    """
    True when the CSV gives no sign that `matched_emails` (all on one LinearB
    user) belong to different people: at most one distinct non-empty name
    among them (whitespace/case-insensitive). The merge is then correct and
    every one of those rows can be matched to that user.
    `names` maps lowercase email → CSV name.
    """
    keys = {_name_key(names, norm_email(e)) for e in matched_emails}
    return len(keys - {""}) <= 1


def _name_key(names: dict[str, Optional[str]], email: str) -> str:
    return " ".join((names.get(email) or "").split()).casefold()


# ── Membership pruning ────────────────────────────────────────────────────────

@dataclass
class Removal:
    """One membership to remove: user `user_id` from team `team_id`."""
    team_id:    int
    team_name:  str
    user_id:    int
    user_name:  Optional[str]
    user_email: Optional[str]


def has_allowed_email(user: dict, domains: set[str]) -> bool:
    """True when the primary email or any connected identity's email is on `domains`."""
    return any(email_domain(e) in domains for e in user_emails(user))


def plan_removals(
    users: Iterable[dict],
    domains: set[str],
    team_ids: Optional[set[int]] = None,
) -> list[Removal]:
    """
    Team memberships of users with no email on `domains`. `team_ids` limits
    the plan to those teams; None means all teams.
    """
    plan: list[Removal] = []
    for user in users:
        if not user.get("id") or not user.get("team_membership") or has_allowed_email(user, domains):
            continue
        for m in user["team_membership"]:
            if team_ids is not None and m.get("id") not in team_ids:
                continue
            plan.append(Removal(
                team_id=m["id"], team_name=m.get("name", "?"),
                user_id=user["id"], user_name=user.get("name"), user_email=user.get("email"),
            ))
    return plan
