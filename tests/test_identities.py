"""
tests/test_identities.py
━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Ease of use + Compliance
Pure-logic tests for linearb/identities.py — merged-identity matching,
primary-identity planning and membership pruning. No API calls.

Key invariants:
  - A CSV email matches a user by primary email OR any connected identity's email.
  - One email on several users = split; one user on several CSV emails = invalid.
    Invalid emails are never reported as "not found" (that would create duplicates).
  - Primary planning never switches to an identity without an email (by default)
    or outside the allowed domains, and never "changes" an already-primary identity.
  - Prune keeps a user when ANY identity's email is on an allowed domain.
"""

from linearb.identities import (
    CONTRIBUTOR, PLATFORM_USER,
    collapse_desired, current_primary, describe_source, email_index, has_allowed_email,
    has_linearb_login, identities, matches_source, normalize_domains, pick_split_user,
    one_person, plan_primary_by_email, plan_primary_by_source, plan_removals, plan_unmerge, primary_email,
    unclear_unmerges,
    resolve_users,
    clean_team_name, norm_email, source_counts, strip_invisible, user_emails,
)


def _ident(origin_id, email=None, sensor_type_id=1, sensor_name="Github"):
    return {"id": origin_id, "origin_id": origin_id, "email": email,
            "sensor_type_id": sensor_type_id, "sensor_name": sensor_name}


def _user(uid, email=None, logins=(), contributors=(), teams=(), name=None):
    return {
        "id": uid, "email": email, "name": name or f"user{uid}",
        "connected_users": {
            "platform_users": [{"id": o, "origin_id": o, "email": e} for o, e in logins],
            "contributors": list(contributors),
        },
        "team_membership": [{"id": t, "name": f"team{t}"} for t in teams],
    }


# ── helpers ───────────────────────────────────────────────────────────────────

class TestTextHelpers:

    def test_strip_invisible_removes_zero_width_and_bom(self):
        assert strip_invisible("﻿ali​ce@x.com‎") == "alice@x.com"

    def test_strip_invisible_keeps_zwnj_and_zwj(self):
        """ZWNJ/ZWJ are part of words in Persian, Hindi etc. — never stripped."""
        persian = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"   # می‌خواهم
        hindi = "\u0915\u094d\u200d\u0937"                               # क्‍ष
        assert strip_invisible(persian) == persian
        assert strip_invisible(hindi) == hindi
        assert strip_invisible("Team \u200dX\u200b") == "Team \u200dX"

    def test_strip_invisible_keeps_other_meaningful_format_chars(self):
        arabic_number = "\u0600\u0661\u0662"          # Arabic number sign + digits
        flag = "\U0001F3F4\U000E0067\U000E0062\U000E007F"   # tag-sequence emoji
        assert strip_invisible(arabic_number) == arabic_number
        assert strip_invisible(flag) == flag

    def test_strip_invisible_removes_bidi_and_soft_hyphen(self):
        assert strip_invisible("\u202bA\u00adB\u2066C\u2069\u2060\u061c") == "ABC"

    def test_clean_team_name_removes_every_format_char(self):
        """LinearB rejects any Cf char in team names, ZWNJ/ZWJ included."""
        assert clean_team_name("Team \u0645\u06cc\u200c\u062e") == "Team \u0645\u06cc\u062e"
        assert clean_team_name("\u0915\u094d\u200d\u0937\u200b") == "\u0915\u094d\u0937"
        assert clean_team_name("\u0600\u0661") == "\u0661"
        assert clean_team_name("Équipe") == "Équipe"            # letters untouched
        assert clean_team_name(None) is None

    def test_clean_team_name_warns_once_per_name(self, caplog):
        clean_team_name("Warn\u200cOnce")
        clean_team_name("Warn\u200cOnce")
        assert caplog.text.count("U+200C removed") == 1
        caplog.clear()
        assert clean_team_name("NoChange") == "NoChange"
        assert caplog.text == ""

    def test_norm_email_ignores_every_format_char(self):
        assert norm_email(" Ann\u200d@X.com\u200c ") == "ann@x.com"

    def test_strip_invisible_keeps_none_and_spaces(self):
        assert strip_invisible(None) is None
        assert strip_invisible(" Back end ") == " Back end "

    def test_normalize_domains(self):
        assert normalize_domains(["@Acme.com ", "", "  ", "b.io"]) == {"acme.com", "b.io"}


class TestIdentityAccessors:

    def test_identities_tags_source(self):
        u = _user(1, logins=[(1, "a@x.com")], contributors=[_ident(2, "a@gh.com")])
        assert [i["_source"] for i in identities(u)] == [PLATFORM_USER, CONTRIBUTOR]

    def test_identities_tolerates_missing_or_odd_shapes(self):
        assert identities({"id": 1}) == []
        assert identities({"id": 1, "connected_users": None}) == []
        assert identities({"id": 1, "connected_users": []}) == []

    def test_user_emails_includes_identities_lowercased(self):
        u = _user(1, email="A@X.com", contributors=[_ident(2, "Gh@X.com"), _ident(3, None)])
        assert user_emails(u) == {"a@x.com", "gh@x.com"}

    def test_user_emails_empty_when_no_email_anywhere(self):
        assert user_emails(_user(1, contributors=[_ident(2, None)])) == set()

    def test_has_linearb_login(self):
        assert has_linearb_login(_user(1, logins=[(1, "a@x.com")]))
        assert not has_linearb_login(_user(1, contributors=[_ident(1, "a@x.com")]))

    def test_has_linearb_login_assumes_true_without_identities(self):
        # Unknown → never risk creating a duplicate login
        assert has_linearb_login({"id": 1, "email": "a@x.com"})

    def test_current_primary(self):
        u = _user(5, contributors=[_ident(5, "p@x.com"), _ident(6, "o@x.com")])
        assert current_primary(u)["origin_id"] == 5
        assert current_primary(_user(9, contributors=[_ident(6)])) is None


class TestSources:

    def test_matches_linearb_only_platform_users(self):
        login = {**_ident(1), "_source": PLATFORM_USER}
        git = {**_ident(2), "_source": CONTRIBUTOR}
        assert matches_source(login, "linearb") and not matches_source(git, "linearb")

    def test_matches_category_name_and_number(self):
        jira = {**_ident(1, sensor_type_id=2, sensor_name="Jira"), "_source": CONTRIBUTOR}
        assert matches_source(jira, "pm") and matches_source(jira, "2")
        assert not matches_source(jira, "git")

    def test_matches_vendor_by_sensor_name(self):
        gh = {**_ident(1, sensor_name="Github - Keep"), "_source": CONTRIBUTOR}
        assert matches_source(gh, "GitHub") and not matches_source(gh, "gitlab")

    def test_category_never_matches_platform_user(self):
        login = {"origin_id": 1, "_source": PLATFORM_USER}
        assert not matches_source(login, "git")

    def test_describe_source(self):
        assert describe_source({"_source": PLATFORM_USER}) == "linearb"
        assert describe_source({"_source": CONTRIBUTOR, "sensor_type_id": 1,
                                "sensor_name": "Github"}) == "git (Github)"
        assert describe_source({"_source": CONTRIBUTOR, "sensor_type_id": 99}) == "sensor 99"

    def test_source_counts_counts_users_not_identities(self):
        u = _user(1, contributors=[_ident(2), _ident(3)])       # two GitHub identities
        assert source_counts([u]) == {"git (Github)": 1}


# ── resolution ────────────────────────────────────────────────────────────────

class TestCollapseDesired:

    def test_last_row_wins_and_case_insensitive(self):
        out = collapse_desired([{"email": "A@x.com", "name": "A"}, {"email": "a@x.com", "name": "A2"}])
        assert list(out) == ["a@x.com"] and out["a@x.com"]["name"] == "A2"

    def test_warns_on_conflicting_names_and_missing_email(self, caplog):
        collapse_desired([{"email": "a@x.com", "name": "A"}, {"email": "a@x.com", "name": "B"},
                          {"email": "", "name": "C"}])
        assert "different names" in caplog.text
        assert "1 row(s) with no email" in caplog.text


class TestResolveUsers:

    def test_primary_email_match(self):
        res = resolve_users([{"email": "a@x.com"}], [_user(1, email="a@x.com")])
        assert res.resolved["a@x.com"][1]["id"] == 1

    def test_connected_identity_email_match(self):
        """The bug this module fixes: email only on a merged git identity."""
        u = _user(1, email=None, contributors=[_ident(1, "a@x.com")])
        res = resolve_users([{"email": "A@X.com"}], [u])
        assert "a@x.com" in res.resolved and not res.unresolved

    def test_unresolved(self):
        res = resolve_users([{"email": "new@x.com"}], [_user(1, email="a@x.com")])
        assert list(res.unresolved) == ["new@x.com"]

    def test_split_across_two_users(self):
        users = [_user(1, email="a@x.com"), _user(2, contributors=[_ident(2, "a@x.com")])]
        res = resolve_users([{"email": "a@x.com"}], users)
        assert [u["id"] for u in res.split["a@x.com"][1]] == [1, 2]
        assert not res.resolved

    def test_invalid_user_matching_two_csv_emails(self):
        u = _user(1, email="a@x.com", contributors=[_ident(2, "b@x.com")])
        res = resolve_users([{"email": "a@x.com"}, {"email": "b@x.com"}], [u])
        assert res.invalid == [(u, ["a@x.com", "b@x.com"])]
        assert res.invalid_emails == {"a@x.com", "b@x.com"}
        # Not reported as missing — creating them would duplicate the person
        assert not res.unresolved and not res.resolved

    def test_counts_string(self):
        assert resolve_users([], []).counts() == "resolved 0 | not found 0 | split 0 | invalid 0"


class TestIndexAndSplitPick:

    def test_email_index_dedupes_same_user(self):
        u = _user(1, email="a@x.com", contributors=[_ident(1, "a@x.com")])
        assert [x["id"] for x in email_index([u])["a@x.com"]] == [1]

    def test_pick_split_user_prefers_single_primary_match(self):
        a, b = _user(1, email="a@x.com"), _user(2, contributors=[_ident(2, "a@x.com")])
        assert pick_split_user("A@x.com", [a, b])["id"] == 1

    def test_pick_split_user_ambiguous(self):
        a, b = _user(1, email="a@x.com"), _user(2, email="a@x.com")
        assert pick_split_user("a@x.com", [a, b]) is None


# ── primary planning ──────────────────────────────────────────────────────────

class TestPlanPrimaryByEmail:

    def test_picks_identity_with_matching_email(self):
        u = _user(1, email=None, contributors=[_ident(1, None), _ident(7, "a@x.com")])
        assert plan_primary_by_email(u, "A@x.com")["origin_id"] == 7

    def test_none_when_already_primary(self):
        u = _user(1, email="a@x.com", contributors=[_ident(7, "a@x.com")])
        assert plan_primary_by_email(u, "a@x.com") is None

    def test_none_when_no_identity_has_email(self):
        assert plan_primary_by_email(_user(1, contributors=[_ident(7, "b@x.com")]), "a@x.com") is None

    def test_never_picks_the_current_primary_record(self):
        u = _user(1, email="other@x.com", contributors=[_ident(1, "a@x.com")])
        assert plan_primary_by_email(u, "a@x.com") is None


class TestPlanPrimaryBySource:

    def _u(self):
        # Primary is a GitHub identity (origin 1); also has a LinearB login and Jira
        return _user(1, email="dev@users.noreply.github.com",
                     logins=[(5, "dev@acme.com")],
                     contributors=[_ident(1, "dev@users.noreply.github.com"),
                                   _ident(6, "dev@acme.com", 2, "Jira")])

    def test_switches_to_first_priority_source(self):
        assert plan_primary_by_source(self._u(), ["linearb", "git"])["origin_id"] == 5

    def test_keeps_current_when_it_is_the_top_source(self):
        assert plan_primary_by_source(self._u(), ["git", "linearb"]) is None

    def test_skips_source_without_eligible_identity(self):
        u = _user(1, contributors=[_ident(1, "x@acme.com")], logins=[(5, None)])
        # linearb login has no email → skipped; git is current → nothing changes
        assert plan_primary_by_source(u, ["linearb", "git"]) is None

    def test_allow_no_email(self):
        u = _user(1, contributors=[_ident(1, "x@acme.com")], logins=[(5, None)])
        assert plan_primary_by_source(u, ["linearb"], require_email=False)["origin_id"] == 5

    def test_domain_filter(self):
        assert plan_primary_by_source(self._u(), ["pm"], domains={"other.com"}) is None
        assert plan_primary_by_source(self._u(), ["pm"], domains={"acme.com"})["origin_id"] == 6

    def test_prefers_identity_matching_current_email_then_lowest_origin(self):
        u = _user(1, email="b@acme.com", contributors=[
            _ident(1, None, 2, "Jira"), _ident(9, "b@acme.com"), _ident(3, "c@acme.com")])
        assert plan_primary_by_source(u, ["git"])["origin_id"] == 9
        u["email"] = "z@acme.com"
        assert plan_primary_by_source(u, ["git"])["origin_id"] == 3

    def test_no_matching_source(self):
        assert plan_primary_by_source(self._u(), ["ai"]) is None


# ── unmerge planning ──────────────────────────────────────────────────────────

class TestPlanUnmerge:

    def test_primary_owner_keeps_others_split_out(self):
        u = _user(1, email="ann@x.com", contributors=[
            _ident(1, "ann@x.com"), _ident(2, "bob@x.com"), _ident(3, None), _ident(4, "bob@x.com")])
        keeper, out = plan_unmerge(u, ["ann@x.com", "bob@x.com"])
        assert keeper == "ann@x.com"
        assert [i["origin_id"] for i in out] == [2, 4]     # no-email identity 3 stays

    def test_never_splits_the_primary_record(self):
        u = _user(1, email="ann@x.com", contributors=[_ident(1, "bob@x.com"), _ident(2, "bob@x.com")])
        _, out = plan_unmerge(u, ["ann@x.com", "bob@x.com"])
        assert [i["origin_id"] for i in out] == [2]

    def test_no_keeper_when_primary_email_not_in_csv(self):
        u = _user(1, email="carl@x.com", contributors=[_ident(2, "ann@x.com"), _ident(3, "bob@x.com")])
        assert plan_unmerge(u, ["ann@x.com", "bob@x.com"]) == (None, [])

    def test_no_keeper_when_primary_has_no_email(self):
        u = _user(1, contributors=[_ident(1, None), _ident(2, "ann@x.com"), _ident(3, "bob@x.com")])
        assert plan_unmerge(u, ["ann@x.com", "bob@x.com"]) == (None, [])

    def test_primary_email_falls_back_to_primary_identity(self):
        u = _user(1, email=None, contributors=[_ident(1, "Ann@x.com"), _ident(2, "bob@x.com")])
        assert primary_email(u) == "ann@x.com"
        assert [i["origin_id"] for i in plan_unmerge(u, ["ann@x.com", "bob@x.com"])[1]] == [2]


# ── prune ─────────────────────────────────────────────────────────────────────

class TestPrune:

    def test_kept_when_any_identity_on_allowed_domain(self):
        u = _user(1, email="dev@users.noreply.github.com", contributors=[_ident(2, "dev@acme.com")])
        assert has_allowed_email(u, {"acme.com"})

    def test_plan_removals_for_outsiders_only(self):
        insider = _user(1, email="a@acme.com", teams=[10])
        bot = _user(2, email=None, teams=[10, 11])
        personal = _user(3, email="p@gmail.com", teams=[11])
        plan = plan_removals([insider, bot, personal], {"acme.com"})
        assert sorted((r.team_id, r.user_id) for r in plan) == [(10, 2), (11, 2), (11, 3)]

    def test_plan_removals_scoped_to_teams(self):
        bot = _user(2, email=None, teams=[10, 11])
        assert [(r.team_id, r.user_id) for r in plan_removals([bot], {"acme.com"}, {11})] == [(11, 2)]

    def test_users_without_memberships_ignored(self):
        assert plan_removals([_user(2, email=None)], {"acme.com"}) == []


def test_unclear_unmerges():
    names = {"a@x.com": "Ann  Lee", "b@x.com": "ANN LEE", "c@x.com": "Bob", "d@x.com": ""}
    assert unclear_unmerges("a@x.com", ["a@x.com", "b@x.com", "c@x.com", "d@x.com"], names) == {"b@x.com", "d@x.com"}
    # Keeper with no name: nothing can be shown to be a different person
    assert unclear_unmerges("d@x.com", ["d@x.com", "c@x.com"], names) == {"c@x.com"}


def test_one_person():
    names = {"a@x.com": "Ann  Lee", "b@x.com": "ANN LEE", "c@x.com": "Bob", "d@x.com": ""}
    assert one_person(["a@x.com", "b@x.com"], names)
    assert one_person(["a@x.com", "d@x.com"], names)          # blank name: no sign of a 2nd person
    assert one_person(["d@x.com", "e@x.com"], names)          # no names at all
    assert not one_person(["a@x.com", "c@x.com"], names)
    assert not one_person(["d@x.com", "a@x.com", "c@x.com"], names)
