#!/usr/bin/env python3

# Copyright 2024 Google LLC
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass, field
import argparse
import datetime
import github
import html
import json
import os
import re
import sys
import tabulate
import time
import gzip

PER_PAGE = 100

# GitHub occasionally answers a heavy GraphQL page with an empty body or a
# 502, so retry the page a few times before giving up on the whole run.
GRAPHQL_RETRIES = 5
GRAPHQL_RETRY_DELAY_S = 10

HTML_OUT = "public/index.html"
HTML_PRE = "index.html.pre"
HTML_POST = "index.html.post"

PR_JSON_OUT = "public/pr.json.gz"

MERGE_LIST_JSON_OUT = "public/merge_list.json"

CI_JSON_OUT = "public/ci.json"
CI_IGNORE = ["Code Coverage with codecov"]

UTC = datetime.timezone.utc

CI_RUN_NAME = "Run tests with twister"
CI_RUN_MAX_AGE_DAYS = 31

HOTFIX_LABEL = "Hotfix"
TRIVIAL_LABEL = "Trivial"
OVERRIDE_REQUIRED_LABEL = "Override Required"

REVIEW_WINDOW_BIZ_HOURS = 48
REVIEW_WINDOW_TRIVIAL_HOURS = 4


@dataclass
class PRData:
    pr_raw: dict
    pr: github.PullRequest
    assignee: str = field(default=None)
    approvers: set = field(default=None)
    time: bool = field(default=False)
    time_left: int = field(default=None)
    rebaseable: bool = field(default=False)
    approved: bool = field(default=False)
    ci_state: str = field(default=None)
    hotfix: bool = field(default=False)
    trivial: bool = field(default=False)
    override_required: bool = field(default=False)
    dnm: bool = field(default=False)
    ci_age_days: int = field(default=None)
    ci_run_recent: bool = field(default=False)
    dismissed: bool = field(default=False)
    missing_checks: list = field(default_factory=list)
    frozen: bool = field(default=False)
    debug: list = field(default=None)


def print_rate_limit(gh, org):
    response = gh.get_organization(org)
    for header, value in response.raw_headers.items():
        if header.startswith("x-ratelimit"):
            print(f"{header}: {value}")


def calc_biz_hours(ref, delta):
    biz_hours = 0

    for hours in range(int(delta.total_seconds() / 3600)):
        date = ref + datetime.timedelta(hours=hours+1)
        if date.weekday() < 5:
            biz_hours += 1

    return biz_hours


def set_ci_age_data(repo, data):
    pr = data.pr

    pr_age = datetime.datetime.now(UTC) - pr.created_at
    if pr_age < datetime.timedelta(days=CI_RUN_MAX_AGE_DAYS):
        print(f"ci age: skip {pr.number}")
        data.ci_run_recent = True
        return

    runs = repo.get_workflow_runs(head_sha=pr.head.sha)

    target_run = None
    for run in runs:
        if run.name == CI_RUN_NAME:
            target_run = run
            break

    if not target_run:
        return

    run_age = datetime.datetime.now(UTC) - run.run_started_at
    print(f"ci age: {pr.number}: {run_age} {run.html_url}")
    if run_age > datetime.timedelta(days=CI_RUN_MAX_AGE_DAYS):
        data.ci_age_days = run_age.days
        data.ci_run_recent = False
        return

    data.ci_run_recent = True


def get_required_checks(repo, branch, cache={}):
    """Return the status checks the branch rulesets require to merge."""
    if branch not in cache:
        required = set()
        page = 1
        while True:
            _, rules = repo.requester.requestJsonAndCheck(
                "GET", f"{repo.url}/rules/branches/{branch}",
                parameters={"per_page": PER_PAGE, "page": page})
            for rule in rules:
                if rule["type"] == "required_status_checks":
                    for check in rule["parameters"]["required_status_checks"]:
                        required.add(check["context"])
            if len(rules) < PER_PAGE:
                break
            page += 1
        print(f"required checks: {branch}: {sorted(required)}")
        cache[branch] = required
    return cache[branch]


def get_missing_checks(repo, pr):
    """Return the required checks that never reported on the PR head.

    The rollup only covers the checks that did report, so it reads SUCCESS
    when the required workflows never started; GitHub still refuses to
    merge until every required check has reported.
    """
    required = get_required_checks(repo, pr.base.ref)
    if not required:
        return []

    commit = repo.get_commit(pr.head.sha)
    reported = {run.name for run in commit.get_check_runs()}
    if not required <= reported:
        reported |= {status.context for status in commit.get_statuses()}

    return sorted(required - reported)


def evaluate_criteria(repo, number, data):
    print(f"process: {number}")

    pr = data.pr
    pr_raw = data.pr_raw
    author = pr.user.login
    labels = [l.name for l in pr.labels]
    assignees = [a.login for a in pr.assignees]
    rebaseable = pr.rebaseable
    hotfix = HOTFIX_LABEL in labels
    trivial = TRIVIAL_LABEL in labels
    override_required = OVERRIDE_REQUIRED_LABEL in labels

    for label in labels:
        if "DNM" in label:
            data.dnm = True
            break

    if rebaseable is None:
        print(f"re-fetch: {number}")
        pr = repo.get_pull(number)
        rebaseable = pr.rebaseable
        # Keep the stored PR in sync so everything downstream, including
        # the HTML and JSON output, reports the re-fetched state.
        data.pr = pr

    approvers = set()
    reviews = {}
    for review in data.pr.get_reviews():
        reviews[review.id] = review
        if review.user:
            if review.state == 'APPROVED':
                approvers.add(review.user.login)
            elif review.state in ['DISMISSED', 'CHANGES_REQUESTED']:
                approvers.discard(review.user.login)

    assignee_approved = False

    if (hotfix or
        not assignees or
        author in assignees):
        assignee_approved = True

    for approver in approvers:
        if approver in assignees:
            assignee_approved = True

    dismissed = False

    reference_time = pr.created_at
    for event in data.pr.get_issue_events():
        if event.event == 'ready_for_review':
            reference_time = event.created_at
        elif event.event == 'review_dismissed':
            dismissed_review = event.dismissed_review
            review = reviews[dismissed_review['review_id']]

            # Do not trigger for approval dismissal via push.
            if ('dismissal_commit_id' not in dismissed_review and
                dismissed_review['state'] == 'changes_requested' and
                event.actor.login != review.user.login and
                review.user.login not in approvers):
                dismissed = True

    now = datetime.datetime.now(UTC)

    delta = now - reference_time.astimezone(UTC)
    delta_hours = int(delta.total_seconds() / 3600)
    delta_biz_hours = calc_biz_hours(reference_time.astimezone(UTC), delta)

    if hotfix:
        time_left = 0
    elif trivial:
        time_left = REVIEW_WINDOW_TRIVIAL_HOURS - delta_hours
    else:
        time_left = REVIEW_WINDOW_BIZ_HOURS - delta_biz_hours

    set_ci_age_data(repo, data)

    # Everything but a hotfix is filtered out unless it is approved and
    # green, but a hotfix is listed whatever its state, so keep the raw
    # review and CI verdicts around for the gate icons to report.
    rollup = pr_raw.get("statusCheckRollup")

    data.assignee = assignee_approved
    data.approvers = approvers
    data.time = time_left <= 0
    data.time_left = time_left
    data.rebaseable = rebaseable
    data.approved = pr_raw.get("reviewDecision") == "APPROVED"
    data.ci_state = rollup["state"] if rollup else None
    data.hotfix = hotfix
    data.trivial = trivial
    data.override_required = override_required
    data.dismissed = dismissed

    data.debug = [number, author, assignees, approvers, delta_hours,
                  delta_biz_hours, time_left, rebaseable, hotfix, trivial,
                  override_required, data.ci_run_recent, dismissed,
                  data.approved, data.ci_state]


def ci_gate(data):
    """Turn the CI rollup into a merge gate.

    The override required label means a release engineer is expected to
    merge past a failing or stuck required check, so it satisfies the
    gate the same way a green run does.
    """
    if data.override_required:
        return "pass"
    if data.missing_checks:
        return "wait"
    if data.ci_state == "SUCCESS":
        return "pass"
    if data.ci_state in ("FAILURE", "ERROR"):
        return "fail"
    if data.ci_state in ("PENDING", "EXPECTED"):
        return "wait"
    return "unknown"


def merge_status(data):
    ci = ci_gate(data)

    if (data.rebaseable is False or not data.assignee or not data.approved or
        ci == "fail"):
        return "blocked"
    if not data.time or ci == "wait":
        return "waiting"
    if data.rebaseable is None or ci == "unknown":
        return "unknown"
    return "ready"


GATE_ICONS = {
    ("conflict", "pass"): "git-merge",
    ("conflict", "fail"): "git-merge-conflict",
    ("conflict", "unknown"): "circle-question-mark",
    ("ci", "pass"): "circle-check",
    ("ci", "fail"): "circle-x",
    ("ci", "wait"): "refresh-cw",
    ("ci", "unknown"): "circle-question-mark",
    ("approval", "pass"): "user-round-check",
    ("approval", "fail"): "user-round-x",
    ("review", "pass"): "clock-check",
    ("review", "wait"): "clock-3",
}


def gate_icon(gate, state, title, text=""):
    label = html.escape(title, quote=True)
    visible_text = (f'<span class="gate-num">{html.escape(str(text))}</span>'
                    if text else "")
    icon = GATE_ICONS[(gate, state)]
    return (f'<span class="gate-icon gate-{gate} gate-{state}" '
            f'role="img" aria-label="{label}" title="{label}">'
            f'<i data-lucide="{icon}" aria-hidden="true"></i>'
            f'{visible_text}</span>')


def gh_user(login):
    escaped = html.escape(login)
    attr = html.escape(login, quote=True)
    return (f'<a href="https://github.com/{escaped}" '
            f'target="_blank" title="{attr}">{escaped}</a>')


def table_entry(number, data):
    pr = data.pr
    status = merge_status(data)
    url = html.escape(pr.html_url, quote=True)
    title = html.escape(pr.title)
    author = gh_user(pr.user.login)
    assignees = ', '.join(gh_user(a.login)
                          for a in sorted(pr.assignees,
                                          key=lambda user: user.login))
    approvers = ', '.join(gh_user(login) for login in sorted(data.approvers))

    base = html.escape(pr.base.ref)
    base_attr = html.escape(pr.base.ref, quote=True)
    milestone = html.escape(pr.milestone.title) if pr.milestone else ""

    if data.rebaseable is None:
        conflict = gate_icon(
            "conflict", "unknown",
            "Mergeability has not been reported by GitHub yet")
        conflict_search = "mergeability checking unknown"
    elif data.rebaseable:
        conflict = gate_icon("conflict", "pass", "No merge conflicts")
        conflict_search = "conflict-free no merge conflicts"
    else:
        conflict = gate_icon(
            "conflict", "fail", "Has merge conflicts: needs a rebase")
        conflict_search = "merge conflict rebase needed"

    ci = ci_gate(data)
    if ci == "pass" and data.override_required:
        ci_status = gate_icon(
            "ci", "pass",
            "A release engineer will override the required checks")
        ci_search = "ci override required"
    elif ci == "pass":
        ci_status = gate_icon("ci", "pass", "CI is passing")
        ci_search = "ci passing green"
    elif ci == "fail":
        ci_status = gate_icon("ci", "fail", "CI is failing")
        ci_search = "ci failing red"
    elif data.missing_checks:
        ci_status = gate_icon(
            "ci", "wait",
            "Required checks have not run: " + ", ".join(data.missing_checks))
        ci_search = "ci required checks missing not run"
    elif ci == "wait":
        ci_status = gate_icon("ci", "wait", "CI is still running")
        ci_search = "ci running pending"
    else:
        ci_status = gate_icon("ci", "unknown", "CI has not reported yet")
        ci_search = "ci unknown no checks"

    if not data.approved:
        approval = gate_icon(
            "approval", "fail", "Not approved by reviewers yet")
        approval_search = "approval missing not approved"
    elif data.assignee:
        approval = gate_icon(
            "approval", "pass",
            "Approved by an assignee, or no assignee approval required")
        approval_search = "assignee approval passed approved"
    else:
        approval = gate_icon(
            "approval", "fail", "No approval from an assignee yet")
        approval_search = "assignee approval missing"

    if data.time:
        review_time = gate_icon(
            "review", "pass", "The minimum review window has elapsed")
        review_search = "review time elapsed"
    else:
        remaining = f"{data.time_left}h"
        review_time = gate_icon(
            "review", "wait", f"Review time remaining: {remaining}",
            remaining)
        review_search = f"review time waiting {remaining}"

    gate_search = html.escape(
        f"{status} {conflict_search} {ci_search} {approval_search} "
        f"{review_search}",
        quote=True)
    readiness = (f'<td class="gate" data-search="{gate_search}">'
                 f'<span class="gate-icons">{conflict}{ci_status}{approval}'
                 f'{review_time}</span></td>')

    tags = []
    if data.hotfix:
        tags.append("<span class='tag tag-hotfix'>hotfix</span>")
    if data.trivial:
        tags.append("<span class='tag tag-trivial'>trivial</span>")
    if data.override_required:
        tags.append('<span class="tag tag-override">override required</span>')
    if not data.ci_run_recent:
        age = f"{data.ci_age_days}d" if data.ci_age_days else "stale"
        tags.append(f'<span class="tag tag-oldci">ci {age}</span>')
    if data.dismissed:
        tags.append('<span class="tag tag-dismissed">review dismissed</span>')
    if data.dnm:
        tags.append('<span class="tag tag-dnm">dnm</span>')
    if data.frozen:
        tags.append('<span class="tag tag-frozen">held by freeze</span>')
    tags_text = ' '.join(tags)

    # Rows held by the feature freeze are hidden client side by default,
    # but stay in the table so the normal list can be shown on request.
    frozen_attr = ' data-frozen="true"' if data.frozen else ""

    return f"""
        <tr data-status="{status}" data-base="{base_attr}"{frozen_attr}>
            <td class="num"><a href="{url}">{number}</a></td>
            <td class="title"><a href="{url}">{title}</a> {tags_text}</td>
            <td class="author">{author}</td>
            <td class="people"><span class="handles">{assignees}</span></td>
            <td class="people"><span class="handles">{approvers}</span></td>
            <td>{base}</td>
            <td>{milestone}</td>
            {readiness}
        </tr>
        """


def json_entry(number, data):
    pr = data.pr

    return {
        "number": number,
        "url": pr.html_url,
        "title": pr.title,
        "status": merge_status(data),
        "author": pr.user.login,
        "assignees": sorted(a.login for a in pr.assignees),
        "approvers": sorted(data.approvers),
        "base": pr.base.ref,
        "head": {
            "ref": pr.head.ref,
            "sha": pr.head.sha,
            "repo": pr.head.repo.full_name if pr.head.repo else None,
        },
        "milestone": pr.milestone.title if pr.milestone else None,
        "labels": sorted(l.name for l in pr.labels),
        "created_at": pr.created_at.astimezone(UTC).isoformat(),
        "updated_at": (pr.updated_at.astimezone(UTC).isoformat()
                       if pr.updated_at else None),
        "draft": pr.draft,
        "commits": pr.commits,
        "changed_files": pr.changed_files,
        "additions": pr.additions,
        "deletions": pr.deletions,
        "gates": {
            "conflict": ("unknown" if data.rebaseable is None
                         else "pass" if data.rebaseable else "fail"),
            "ci": ci_gate(data),
            "approval": "pass" if data.approved and data.assignee else "fail",
            "review_time": "pass" if data.time else "wait",
        },
        "rebaseable": data.rebaseable,
        "mergeable_state": pr.mergeable_state,
        "approved": data.approved,
        "ci_state": data.ci_state,
        "missing_required_checks": data.missing_checks,
        "assignee_approved": data.assignee,
        "review_window_elapsed": data.time,
        "time_left_hours": data.time_left,
        "hotfix": data.hotfix,
        "trivial": data.trivial,
        "override_required": data.override_required,
        "dnm": data.dnm,
        "dismissed": data.dismissed,
        "ci_run_recent": data.ci_run_recent,
        "ci_age_days": data.ci_age_days,
        "frozen": data.frozen,
    }


def detect_feature_freeze_tag(repo):
    latest_version = (0, 0, 0)
    tags = []
    for tag in repo.get_tags():
        match = re.match(r"^v([0-9]+)\.([0-9]+)\.([0-9]+)", tag.name)
        if not match:
            continue

        tag_version = tuple(map(int, match.groups()))
        if tag_version[2] != 0:
            continue

        tags.append(tag.name)

        if tag_version > latest_version:
            latest_version = tag_version

    latest_tag = "v%d.%d.%d" % latest_version
    if latest_tag in tags:
        return False, latest_tag

    return True, latest_tag


def run_twister_not_found(runs):
    for run in runs:
        if run.name == "Run tests with twister":
            return False
    return True


def run_twister_canceled(runs):
    for run in runs:
        if run.name == "Run tests with twister" and run.conclusion == "cancelled":
            return True
    return False


CI_ICONS = {
    "ci-pass": "check",
    "ci-fail": "x",
    "ci-cancelled": "ban",
    "ci-running": "refresh-cw",
}


def ci_badge(css, url, text):
    icon = CI_ICONS[css]
    return (f'<a class="ci-badge {css}" href="{html.escape(url, quote=True)}">'
            f'<i data-lucide="{icon}" aria-hidden="true"></i>'
            f'{html.escape(text)}</a>')


def get_ci_status(repo):
    commit = repo.get_branch('main').commit
    runs = repo.get_workflow_runs(branch="main", event="push", head_sha=commit.sha)

    if run_twister_canceled(runs):
        print(f"twister run canceled on {commit.sha}")
        search_commit = commit
        for i in range(10):
            search_commit = search_commit.parents[0]
            print(f"try {search_commit.sha}")
            search_runs = repo.get_workflow_runs(branch="main", event="push", head_sha=search_commit.sha)

            if run_twister_not_found(search_runs) or run_twister_canceled(search_runs):
                continue

            print(f"using commit {search_commit.sha}")
            runs = search_runs
            break

    status = []
    runs_data = []
    for run in runs:
        html_url = run.html_url
        name = run.name

        if name in CI_IGNORE:
            continue

        if run.status == "completed":
            if run.conclusion == "success":
                status.append(ci_badge("ci-pass", html_url, name))
                runs_data.append({"name": name, "status": "pass"})
            elif run.conclusion == "failure":
                status.append(ci_badge("ci-fail", html_url, name))
                runs_data.append({"name": name, "status": "fail"})
            elif run.conclusion == "cancelled":
                status.append(ci_badge("ci-cancelled", html_url, name))
                runs_data.append({"name": name, "status": "cancelled"})
            else:
                print(f"ignoring conclusion: {run.conclusion}")
        elif run.status in ["in_progress", "queued", "waiting", "pending"]:
            delta = datetime.datetime.now(UTC) - run.run_started_at.astimezone(UTC)
            delta_mins = int(delta.total_seconds() / 60)
            jobs = list(run.jobs())
            total = len(jobs)
            completed = sum(1 for j in jobs if j.status == "completed")
            status.append(ci_badge(
                "ci-running", html_url,
                f"{name} {completed}/{total} · {delta_mins}m"))
            runs_data.append({"name": name, "status": "running"})
        else:
            print(f"ignoring status: {run.status}")

    with open(CI_JSON_OUT, "w") as f:
        json.dump({"runs": runs_data}, f, indent=4)

    if not status:
        return '<span class="muted">no data</span>'
    else:
        return ' '.join(sorted(status))


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("-o", "--org", default="zephyrproject-rtos",
                        help="Target Github organisation")
    parser.add_argument("-r", "--repo", default="zephyr",
                        help="Target Github repository")
    parser.add_argument("--self", default=None, help="Self repository path")

    return parser.parse_args(argv)


QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 50, states: OPEN, after: $cursor) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        isDraft
        milestone {
          title
        }
        labels(first: 30) {
          nodes {
            name
          }
        }
        reviewDecision
        statusCheckRollup {
          state
        }
      }
    }
  }
}
"""

def graphql_pull_requests(gh, variables):
    for attempt in range(1, GRAPHQL_RETRIES + 1):
        try:
            _, resp = gh.requester.graphql_query(QUERY, variables)
            return resp["data"]["repository"]["pullRequests"]
        # PyGithub raises TypeError when GitHub returns an empty body.
        except (github.GithubException, TypeError, KeyError) as e:
            if attempt == GRAPHQL_RETRIES:
                raise
            delay = GRAPHQL_RETRY_DELAY_S * attempt
            print(f"query failed ({e!r}), retry {attempt}/{GRAPHQL_RETRIES - 1} "
                  f"in {delay}s")
            time.sleep(delay)


def get_prs(gh, org, repo):
    variables = {
            "owner": org,
            "name": repo,
            "cursor": None,
    }

    all_prs = []
    has_next_page = True

    while has_next_page:
        prs = graphql_pull_requests(gh, variables)

        all_prs.extend(prs["nodes"])
        has_next_page = prs["pageInfo"]["hasNextPage"]
        variables["cursor"] = prs["pageInfo"]["endCursor"]

        print(f"query: {len(all_prs)} PRs")

    return all_prs


def is_hotfix(pr):
    for label in pr["labels"]["nodes"]:
        if label["name"] == HOTFIX_LABEL:
            return True
    return False


def we_dont_care(pr):
    try:
        if pr["isDraft"]:
            return True

        hotfix = False
        override_required = False
        for label in pr["labels"]["nodes"]:
            if "DNM" in label["name"]:
                return True
            if label["name"] == HOTFIX_LABEL:
                hotfix = True
            if label["name"] == OVERRIDE_REQUIRED_LABEL:
                override_required = True

        # A hotfix unbreaks main, so it stays on the list however
        # unmergeable it is; the gate icons report what it still needs.
        if hotfix:
            return False

        if pr['reviewDecision'] != "APPROVED":
            return True

        status_check_rollup = pr["statusCheckRollup"]
        ci_state = status_check_rollup["state"] if status_check_rollup else None
        if ci_state != "SUCCESS" and not override_required:
            return True
    except Exception as e:
        print(f"data error, skipping: {e}, {pr}")
        return True

    return False

def main(argv):
    args = parse_args(argv)

    auth = github.Auth.Token(os.environ.get('GITHUB_TOKEN', None))
    gh = github.Github(auth=auth, per_page=PER_PAGE)

    print_rate_limit(gh, args.org)

    pr_data = {}

    repo = gh.get_repo(f"{args.org}/{args.repo}")
    freeze_mode, latest_tag = detect_feature_freeze_tag(repo)
    print(f"Latest tag: {latest_tag}, freeze mode: {freeze_mode}")

    ci_status = get_ci_status(repo)
    print(f"CI status: {ci_status}")

    all_prs = get_prs(gh, args.org, args.repo)

    with gzip.open(PR_JSON_OUT, "wt") as f:
        json.dump(all_prs, f, indent=4)

    for pr_raw in all_prs:
        if we_dont_care(pr_raw):
            continue

        number = pr_raw["number"]
        milestone = pr_raw["milestone"]

        frozen = bool(freeze_mode and milestone and
                      milestone["title"] > latest_tag and
                      not is_hotfix(pr_raw))
        if frozen:
            print(f"frozen: {number} milestone={milestone['title']} > {latest_tag}")

        print(f"fetch: {number}")
        pr = repo.get_pull(number)

        if not (pr.base.ref == "main" or
                (pr.base.ref.startswith("v") and pr.base.ref.endswith("-branch"))):
            print(f"ignoring: {number} ref={pr.base.ref}")
            continue

        # Like any other PR that is not green, one whose required checks
        # never ran is only listed when it is a hotfix or will be overridden.
        missing_checks = get_missing_checks(repo, pr)
        if missing_checks:
            print(f"missing required checks: {number}: {missing_checks}")
            labels = [label["name"] for label in pr_raw["labels"]["nodes"]]
            if (HOTFIX_LABEL not in labels and
                    OVERRIDE_REQUIRED_LABEL not in labels):
                continue

        pr_data[number] = PRData(pr_raw=pr_raw, pr=pr, frozen=frozen,
                                 missing_checks=missing_checks)

    for number, data in pr_data.items():
        evaluate_criteria(repo, number, data)

    with open(HTML_PRE) as f:
        html_out = f.read()
        timestamp = datetime.datetime.now(UTC).isoformat()

    debug_headers = ["number", "author", "assignees", "approvers",
                     "delta_hours", "delta_biz_hours", "time_left", "Mergeable",
                     "Hotfix", "Trivial", "Override Required", "Recent CI",
                     "Dismissed", "Approved", "CI State"]
    debug_data = []
    for _, data in pr_data.items():
        debug_data.append(data.debug)
    print(tabulate.tabulate(debug_data, headers=debug_headers))

    status_order = {"ready": 0, "waiting": 1, "unknown": 2, "blocked": 3}

    def sort_key(item):
        number, data = item
        status = merge_status(data)
        wait = data.time_left if status == "waiting" else 0
        return (status_order[status], wait, -number)

    json_data = []
    for number, data in sorted(pr_data.items(), key=sort_key):
        html_out += table_entry(number, data)
        json_data.append(json_entry(number, data))

    with open(MERGE_LIST_JSON_OUT, "w") as f:
        json.dump({
            "updated": timestamp,
            "freeze_mode": freeze_mode,
            "latest_tag": latest_tag,
            "review_window_biz_hours": REVIEW_WINDOW_BIZ_HOURS,
            "review_window_trivial_hours": REVIEW_WINDOW_TRIVIAL_HOURS,
            "count": len(json_data),
            "pull_requests": json_data,
        }, f, indent=4)

    with open(HTML_POST) as f:
        html_out += f.read()

    html_out = html_out.replace("{{UPDATE_TIMESTAMP}}", timestamp)
    html_out = html_out.replace("{{CI_STATUS}}", ci_status)
    html_out = html_out.replace("{{REVIEW_WINDOW_BIZ_HOURS}}",
                                str(REVIEW_WINDOW_BIZ_HOURS))
    html_out = html_out.replace("{{REVIEW_WINDOW_TRIVIAL_HOURS}}",
                                str(REVIEW_WINDOW_TRIVIAL_HOURS))

    if freeze_mode:
        phase_text = "Feature freeze"
        phase_detail = f"next release: {latest_tag}"
        phase_hint = ("Only bug fixes and release-blocking changes are "
                      "merged until the release is tagged")
    else:
        phase_text = "Integration"
        phase_detail = f"latest release: {latest_tag}"
        phase_hint = "New features and fixes are merged normally"
    html_out = html_out.replace("{{RELEASE_PHASE}}", phase_text)
    html_out = html_out.replace("{{RELEASE_PHASE_DETAIL}}", phase_detail)
    html_out = html_out.replace("{{RELEASE_PHASE_HINT}}", phase_hint)

    if args.self:
        html_out = html_out.replace("{{REPOSITORY_PATH}}", args.self)

    with open(HTML_OUT, "w") as f:
        f.write(html_out)

    print_rate_limit(gh, args.org)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
