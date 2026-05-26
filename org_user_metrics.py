#!/usr/bin/env python3
"""
org-user-metrics
================

For a GitHub Enterprise Cloud enterprise, enumerate every organization,
every repository, every contributor, and the date of each contributor's
most recent commit on that repository's default branch.

Output is a CSV with the columns:

    org, repo, default_branch, user_login, user_id, contributions,
    last_commit_date, last_commit_sha, last_commit_message_subject

Authentication
--------------
Set ``GITHUB_TOKEN`` in the environment. The token needs at least:

    - ``read:enterprise``        (list orgs in the enterprise via GraphQL)
    - ``read:org``               (list repos for each org)
    - ``repo``                   (read private repo commits / contributors)

A classic PAT or a fine-grained PAT with the equivalent scopes works.

Usage
-----
    export GITHUB_TOKEN=ghp_xxx
    python org_user_metrics.py --enterprise <enterprise-slug> \\
        --output users_repos.csv

Optional:
    --orgs org1,org2         Restrict to these orgs (skip enterprise discovery)
    --include-archived       Include archived repos (default: skip)
    --include-forks          Include forks (default: skip)
    --max-contributors N     Cap contributors per repo (default: no cap)
    --api-url URL            Override REST base (default: https://api.github.com)
    --graphql-url URL        Override GraphQL endpoint
    --resume                 Skip (org,repo) pairs already present in output CSV
    -v / --verbose           Verbose logging

The script streams rows to the CSV as they are produced, so partial output
is preserved even if it is interrupted. Re-run with ``--resume`` to pick up
where you left off.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Iterable, Iterator, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


DEFAULT_API_URL = "https://api.github.com"
DEFAULT_GRAPHQL_URL = "https://api.github.com/graphql"
USER_AGENT = "org-user-metrics/1.0"

log = logging.getLogger("org-user-metrics")


# ---------------------------------------------------------------------------
# HTTP session + rate-limit handling
# ---------------------------------------------------------------------------

def make_session(token: str) -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
    )
    retry = Retry(
        total=5,
        backoff_factor=1.0,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST"]),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def _sleep_for_rate_limit(resp: requests.Response) -> bool:
    """If response indicates rate-limit, sleep and return True."""
    if resp.status_code not in (403, 429):
        return False

    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        delay = int(retry_after) + 1
        log.warning("Secondary rate limit; sleeping %ss (Retry-After).", delay)
        time.sleep(delay)
        return True

    remaining = resp.headers.get("X-RateLimit-Remaining")
    reset = resp.headers.get("X-RateLimit-Reset")
    if remaining == "0" and reset:
        delay = max(int(reset) - int(time.time()), 0) + 2
        log.warning("Primary rate limit; sleeping %ss until reset.", delay)
        time.sleep(delay)
        return True

    return False


def request(session: requests.Session, method: str, url: str, **kw) -> requests.Response:
    """GET/POST with retry on rate-limit responses."""
    for attempt in range(6):
        resp = session.request(method, url, timeout=60, **kw)
        if _sleep_for_rate_limit(resp):
            continue
        return resp
    return resp  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# REST pagination
# ---------------------------------------------------------------------------

def paginate(session: requests.Session, url: str, params: Optional[dict] = None) -> Iterator[dict]:
    params = dict(params or {})
    params.setdefault("per_page", 100)
    next_url: Optional[str] = url
    next_params: Optional[dict] = params
    while next_url:
        resp = request(session, "GET", next_url, params=next_params)
        if resp.status_code == 204:  # e.g. empty contributors list
            return
        if resp.status_code == 404:
            log.debug("404 on %s — skipping.", next_url)
            return
        if resp.status_code == 409:  # empty repo
            log.debug("409 on %s — empty repo, skipping.", next_url)
            return
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            for item in data:
                yield item
        else:
            yield data
            return
        link = resp.links.get("next", {}).get("url")
        next_url = link
        next_params = None  # next URL already encodes params


# ---------------------------------------------------------------------------
# Enterprise / org / repo discovery
# ---------------------------------------------------------------------------

ENTERPRISE_ORGS_QUERY = """
query($slug: String!, $cursor: String) {
  enterprise(slug: $slug) {
    organizations(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { login }
    }
  }
}
"""


def list_enterprise_orgs(session: requests.Session, graphql_url: str, slug: str) -> list[str]:
    cursor: Optional[str] = None
    orgs: list[str] = []
    while True:
        resp = request(
            session,
            "POST",
            graphql_url,
            json={"query": ENTERPRISE_ORGS_QUERY, "variables": {"slug": slug, "cursor": cursor}},
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errors"):
            raise RuntimeError(f"GraphQL error listing enterprise orgs: {payload['errors']}")
        ent = payload["data"]["enterprise"]
        if ent is None:
            raise RuntimeError(
                f"Enterprise '{slug}' not found or token lacks read:enterprise scope."
            )
        page = ent["organizations"]
        orgs.extend(node["login"] for node in page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    return orgs


@dataclass
class Repo:
    org: str
    name: str
    default_branch: str
    archived: bool
    fork: bool


def list_org_repos(session: requests.Session, api_url: str, org: str) -> Iterator[Repo]:
    url = f"{api_url}/orgs/{org}/repos"
    for item in paginate(session, url, {"type": "all", "sort": "full_name"}):
        yield Repo(
            org=org,
            name=item["name"],
            default_branch=item.get("default_branch") or "",
            archived=bool(item.get("archived")),
            fork=bool(item.get("fork")),
        )


# ---------------------------------------------------------------------------
# Contributors + last commit lookup
# ---------------------------------------------------------------------------

@dataclass
class Contributor:
    login: str
    user_id: Optional[int]
    contributions: int


def list_contributors(
    session: requests.Session, api_url: str, org: str, repo: str
) -> Iterator[Contributor]:
    url = f"{api_url}/repos/{org}/{repo}/contributors"
    for item in paginate(session, url, {"anon": "false"}):
        login = item.get("login")
        if not login:
            continue
        yield Contributor(
            login=login,
            user_id=item.get("id"),
            contributions=int(item.get("contributions", 0)),
        )


@dataclass
class LastCommit:
    date: str
    sha: str
    subject: str


def get_last_commit(
    session: requests.Session,
    api_url: str,
    org: str,
    repo: str,
    default_branch: str,
    author: str,
) -> Optional[LastCommit]:
    url = f"{api_url}/repos/{org}/{repo}/commits"
    params = {"sha": default_branch, "author": author, "per_page": 1}
    resp = request(session, "GET", url, params=params)
    if resp.status_code in (404, 409):
        return None
    resp.raise_for_status()
    data = resp.json()
    if not data:
        return None
    c = data[0]
    commit = c.get("commit") or {}
    author_info = commit.get("author") or {}
    message = (commit.get("message") or "").splitlines()[0] if commit.get("message") else ""
    return LastCommit(
        date=author_info.get("date") or "",
        sha=c.get("sha") or "",
        subject=message,
    )


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

CSV_FIELDS = [
    "org",
    "repo",
    "default_branch",
    "user_login",
    "user_id",
    "contributions",
    "last_commit_date",
    "last_commit_sha",
    "last_commit_message_subject",
]


def load_processed_pairs(path: str) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    if not os.path.exists(path):
        return pairs
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            pairs.add((row["org"], row["repo"]))
    return pairs


def run(args: argparse.Namespace) -> int:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        log.error("GITHUB_TOKEN environment variable is not set.")
        return 2

    session = make_session(token)

    if args.orgs:
        orgs = [o.strip() for o in args.orgs.split(",") if o.strip()]
        log.info("Using %d orgs from --orgs.", len(orgs))
    else:
        if not args.enterprise:
            log.error("Either --enterprise or --orgs must be provided.")
            return 2
        log.info("Discovering organizations in enterprise '%s'...", args.enterprise)
        orgs = list_enterprise_orgs(session, args.graphql_url, args.enterprise)
        log.info("Found %d organizations.", len(orgs))

    processed: set[tuple[str, str]] = set()
    write_header = True
    mode = "w"
    if args.resume and os.path.exists(args.output):
        processed = load_processed_pairs(args.output)
        log.info("Resume mode: %d (org,repo) pairs already in %s.", len(processed), args.output)
        write_header = False
        mode = "a"

    out_f = open(args.output, mode, newline="", encoding="utf-8")
    writer = csv.DictWriter(out_f, fieldnames=CSV_FIELDS)
    if write_header:
        writer.writeheader()
        out_f.flush()

    total_rows = 0
    total_repos = 0
    try:
        for org in orgs:
            log.info("[org] %s", org)
            try:
                repos = list(list_org_repos(session, args.api_url, org))
            except requests.HTTPError as e:
                log.warning("Skipping org %s: %s", org, e)
                continue
            log.info("[org] %s: %d repos", org, len(repos))

            for repo in repos:
                if repo.archived and not args.include_archived:
                    log.debug("skip archived %s/%s", org, repo.name)
                    continue
                if repo.fork and not args.include_forks:
                    log.debug("skip fork %s/%s", org, repo.name)
                    continue
                if not repo.default_branch:
                    log.debug("skip empty %s/%s (no default branch)", org, repo.name)
                    continue
                if (org, repo.name) in processed:
                    log.debug("resume-skip %s/%s", org, repo.name)
                    continue

                total_repos += 1
                log.info("[repo] %s/%s (default: %s)", org, repo.name, repo.default_branch)

                try:
                    contributors = list(list_contributors(session, args.api_url, org, repo.name))
                except requests.HTTPError as e:
                    log.warning("contributors failed for %s/%s: %s", org, repo.name, e)
                    contributors = []

                if args.max_contributors:
                    contributors = contributors[: args.max_contributors]

                if not contributors:
                    # still record the repo with empty contributor info so resume works cleanly
                    writer.writerow(
                        {
                            "org": org,
                            "repo": repo.name,
                            "default_branch": repo.default_branch,
                            "user_login": "",
                            "user_id": "",
                            "contributions": "",
                            "last_commit_date": "",
                            "last_commit_sha": "",
                            "last_commit_message_subject": "",
                        }
                    )
                    out_f.flush()
                    continue

                for c in contributors:
                    last = None
                    try:
                        last = get_last_commit(
                            session,
                            args.api_url,
                            org,
                            repo.name,
                            repo.default_branch,
                            c.login,
                        )
                    except requests.HTTPError as e:
                        log.warning(
                            "last-commit failed %s/%s author=%s: %s",
                            org,
                            repo.name,
                            c.login,
                            e,
                        )

                    writer.writerow(
                        {
                            "org": org,
                            "repo": repo.name,
                            "default_branch": repo.default_branch,
                            "user_login": c.login,
                            "user_id": c.user_id if c.user_id is not None else "",
                            "contributions": c.contributions,
                            "last_commit_date": last.date if last else "",
                            "last_commit_sha": last.sha if last else "",
                            "last_commit_message_subject": last.subject if last else "",
                        }
                    )
                    total_rows += 1

                out_f.flush()

    finally:
        out_f.close()

    log.info("Done. Repos scanned: %d. Rows written: %d. Output: %s",
             total_repos, total_rows, args.output)
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Export (org, repo, user, last commit date) for a GitHub Enterprise Cloud enterprise.",
    )
    p.add_argument("--enterprise", help="Enterprise slug (e.g. 'acme-inc'). Required unless --orgs is given.")
    p.add_argument("--orgs", help="Comma-separated org logins (skip enterprise discovery).")
    p.add_argument("--output", "-o", default="users_repos.csv", help="Output CSV path.")
    p.add_argument("--include-archived", action="store_true", help="Include archived repos.")
    p.add_argument("--include-forks", action="store_true", help="Include forked repos.")
    p.add_argument("--max-contributors", type=int, default=0,
                   help="Cap contributors per repo (0 = no cap).")
    p.add_argument("--api-url", default=DEFAULT_API_URL)
    p.add_argument("--graphql-url", default=DEFAULT_GRAPHQL_URL)
    p.add_argument("--resume", action="store_true",
                   help="Skip (org,repo) pairs already present in output CSV.")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
