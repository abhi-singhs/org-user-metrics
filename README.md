# org-user-metrics

Generate a CSV mapping **every contributor → every repo → their last commit date** across an entire **GitHub Enterprise Cloud** enterprise.

For each repository in every organization that belongs to the enterprise, the script records one row per contributor with the date of that contributor's most recent commit on the repo's **default branch**.

## Output

A streaming CSV (`users_repos.csv` by default) with one row per `(org, repo, user)` triple:

| Column | Description |
| --- | --- |
| `org` | Organization login |
| `repo` | Repository name |
| `default_branch` | Default branch the last-commit lookup was scoped to |
| `user_login` | Contributor's GitHub login |
| `user_id` | Contributor's numeric GitHub user ID |
| `contributions` | Total commits attributed to the user (as reported by the contributors API) |
| `last_commit_date` | ISO-8601 author date of the user's most recent commit on the default branch |
| `last_commit_sha` | SHA of that commit |
| `last_commit_message_subject` | First line of that commit's message |

Rows are flushed as they are produced, so partial output is preserved if the run is interrupted.

## Requirements

- Python 3.9+
- `requests` (installed via `requirements.txt`)
- A GitHub PAT exported as `GITHUB_TOKEN` with the scopes:
  - `read:enterprise` — list organizations in the enterprise (GraphQL)
  - `read:org` — list each org's repositories
  - `repo` — read commits / contributors of private repos

Either a **classic PAT** or a **fine-grained PAT** with the equivalent permissions works. The token's user must be a member of the enterprise (or its orgs) with visibility into the repos you want to scan.

**Create a token:**

- Classic PAT (recommended for this script): <https://github.com/settings/tokens/new?scopes=repo,read:org,read:enterprise&description=org-user-metrics>
- Fine-grained PAT: <https://github.com/settings/personal-access-tokens/new>
- All your tokens: <https://github.com/settings/tokens>
- Docs: <https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens>

## Setup

**macOS / Linux (bash, zsh):**

```bash
cd org-user-metrics
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**Windows (PowerShell):**

```powershell
cd org-user-metrics
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

> If activation is blocked, run PowerShell once as your user with
> `Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned`.

**Windows (cmd.exe):**

```bat
cd org-user-metrics
python -m venv .venv
.\.venv\Scripts\activate.bat
pip install -r requirements.txt
```

## Usage

**macOS / Linux (bash, zsh):**

```bash
export GITHUB_TOKEN=ghp_xxx
python org_user_metrics.py --enterprise <enterprise-slug> -o users_repos.csv
```

**Windows (PowerShell):**

```powershell
$env:GITHUB_TOKEN = "ghp_xxx"
python org_user_metrics.py --enterprise <enterprise-slug> -o users_repos.csv
```

**Windows (cmd.exe):**

```bat
set GITHUB_TOKEN=ghp_xxx
python org_user_metrics.py --enterprise <enterprise-slug> -o users_repos.csv
```

The `<enterprise-slug>` is the value in the enterprise URL, e.g. `https://github.com/enterprises/acme-inc` → `acme-inc`.

### Common options

| Flag | Purpose |
| --- | --- |
| `--enterprise SLUG` | Enterprise slug. Required unless `--orgs` is given. |
| `--orgs org1,org2` | Skip enterprise discovery and use this comma-separated org list directly. Useful if your token lacks `read:enterprise` or you only care about a subset. |
| `--output, -o PATH` | Output CSV path (default: `users_repos.csv`). |
| `--include-archived` | Include archived repositories (skipped by default). |
| `--include-forks` | Include forked repositories (skipped by default). |
| `--max-contributors N` | Cap the number of contributors processed per repo (0 = no cap). |
| `--resume` | Skip `(org, repo)` pairs already present in the output CSV so you can continue an interrupted run. |
| `--api-url URL` | Override REST base (default: `https://api.github.com`). |
| `--graphql-url URL` | Override GraphQL endpoint. |
| `-v, --verbose` | Enable debug logging. |

### Examples

Scan an entire enterprise:

```bash
python org_user_metrics.py --enterprise acme-inc -o users_repos.csv
```

Scan just a few orgs (no `read:enterprise` needed):

```bash
python org_user_metrics.py --orgs acme-platform,acme-data -o users_repos.csv
```

Include archived repos and forks:

```bash
python org_user_metrics.py --enterprise acme-inc --include-archived --include-forks
```

Resume a previous run after Ctrl-C / rate-limit exhaustion:

```bash
python org_user_metrics.py --enterprise acme-inc -o users_repos.csv --resume
```

## How it works

1. **Discover orgs** in the enterprise via the GraphQL `enterprise(slug:).organizations` connection (paginated, 100 at a time).
2. **List repos** per org via `GET /orgs/{org}/repos` (paginated). Archived and forks are filtered out by default.
3. **List contributors** per repo via `GET /repos/{owner}/{repo}/contributors?anon=false`.
4. **Find each contributor's last commit** on the default branch via `GET /repos/{owner}/{repo}/commits?sha={default_branch}&author={login}&per_page=1`.
5. Emit one CSV row per contributor; flush after each repo.

## Rate limits

GitHub's authenticated REST quota is 5,000 requests/hour per token. Cost per repo is roughly:

```
1 (list contributors) + N (one "last commit" lookup per contributor)
```

For an enterprise with many repos and contributors, expect the script to consume the full hourly budget and pause. It handles this automatically:

- **Primary rate limit** (`X-RateLimit-Remaining: 0`): sleeps until `X-RateLimit-Reset`, then resumes.
- **Secondary rate limit** (`403`/`429` with `Retry-After`): honors the `Retry-After` header.
- **5xx errors**: retried with exponential backoff via `urllib3.Retry`.

If a run is interrupted mid-way, re-run with `--resume` to pick up where it left off — already-processed `(org, repo)` pairs are read from the existing CSV and skipped.

## Caveats

- Only the **default branch** is scanned. Commits that live exclusively on other branches are not counted. (This was a deliberate trade-off for speed.)
- A user's "last commit date" is the **author date** GitHub returns, not the committer date.
- The `contributors` API attributes commits to a GitHub login when it can resolve the commit's author email to a user; commits authored by unverified emails fall through as "anonymous" contributors and are skipped (`anon=false`).
- Empty repositories (no commits) and repos without a default branch are skipped.
- The script does not currently use concurrency. For very large enterprises you can run multiple instances in parallel with disjoint `--orgs` lists writing to different output files.

## Troubleshooting

- **`Enterprise '...' not found or token lacks read:enterprise scope.`** — Verify the slug (see the URL `github.com/enterprises/<slug>`) and that your PAT has `read:enterprise`. Alternatively, use `--orgs org1,org2` to bypass enterprise discovery.
- **Lots of `404` warnings on `/contributors` or `/commits`** — The token doesn't have visibility into those private repos. Either grant access or filter the orgs/repos.
- **Script seems stuck** — That's almost always rate-limit sleep. Run with `-v` to see the `sleeping Ns until reset` log lines.

## License

[MIT](LICENSE) © Abhi Singh
