# MR Guard for GitLab

[![Tests](https://github.com/Mikk228/analysis-MR-dependencies/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/Mikk228/analysis-MR-dependencies/actions/workflows/tests.yml)

[Contributing](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Security](SECURITY.md)

MR Guard checks whether a GitLab merge request (MR) depends on another open MR in the same project.
The `mr-dependency-check` job fails when it finds a dependency. Enable
[Pipelines must succeed](https://docs.gitlab.com/user/project/merge_requests/auto_merge/)
to prevent merging when the check fails. Reviewer approvals stay under GitLab's control.

For example, MR `!42` calls a function changed by `!17` and mentions `!23` in its description.
The CLI currently reports reasons in Russian.

```text
## !42 — BLOCKED
- !17 — calculate_total (billing/prices.py:12) ← orders/create.py:31
- !23 — ссылка в описании
```

The function definition is on line 12 of `billing/prices.py`. The caller is on line 31 of
`orders/create.py`. Resolve both dependencies, then run the check again on `!42`.

## Connect a GitLab project

### 1. Build the image

From the root of this repository, replace the example registry and tag with your own.
The build needs Docker with BuildKit and access to PyPI and the Tree-sitter grammar downloads.
The [Dockerfile](Dockerfile) downloads the grammars, then loads the parsers and runs the tests offline.

```sh
IMAGE=registry.example.com/team/mr-guard:v0.1.0
docker login registry.example.com
docker build -t "$IMAGE" .
docker run --rm --network none "$IMAGE" python -P -m core.ci --help
docker push "$IMAGE"
```

### 2. Add the CI template

Copy [the template](ci/mr-dependency-check.gitlab-ci.yml) to `ci/mr-dependency-check.gitlab-ci.yml`
in the project you want to protect. The project needs a `test` stage and a Runner that supports
`image`, can pull your image, and can reach the GitLab API.

Use the same image tag in the project's root `.gitlab-ci.yml`. Merge the following entries
with any existing `workflow`, `include`, and `variables` sections.

```yaml
workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
    - if: '$CI_PIPELINE_SOURCE == "push" && $CI_COMMIT_BRANCH && $CI_OPEN_MERGE_REQUESTS'
      when: never
    - when: always

include:
  - local: '/ci/mr-dependency-check.gitlab-ci.yml'

variables:
  MR_GUARD_IMAGE: registry.example.com/team/mr-guard:v0.1.0
```

GitLab requires a [merge request pipeline rule](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/)
in the root file. The second rule prevents duplicate push pipelines for branches with open MRs.
Check that your other required jobs still run in MR pipelines. Validate the combined configuration
with [CI Lint](https://docs.gitlab.com/ci/yaml/lint/).

### 3. Configure access

Add a masked `MR_GUARD_TOKEN` under **Settings → CI/CD → Variables**. For a private project,
start with a [project access token](https://docs.gitlab.com/user/project/settings/project_access_tokens/)
with the Reporter role and [read_api](https://docs.gitlab.com/api/repository_files/) scope.
On GitLab.com, project access tokens require Premium or Ultimate. An alternative is a token for a
dedicated account with read access limited to the required projects. Verify that it can read MRs,
diffs, and files by commit SHA, including the source project for MRs from forks.

**Use this template only with trusted branches and runners.** Contributors who can change CI
configuration may read job secrets or alter the shared cache. [Masking variables](https://docs.gitlab.com/ci/variables/)
alone cannot prevent this. For untrusted branches and forks, run the mandatory check in a separately
controlled environment with its own secrets and cache. Verify that the token is available to the MR
pipeline before enabling merge protection.

### 4. Run the first check

| Project state | First step |
| --- | --- |
| No open MRs | Open the first MR. The `mr-dependency-check` job builds the index automatically. |
| Existing open MRs | For a project-wide report, select **Build → Pipelines → New pipeline** on a branch containing the template. Set `MR_GUARD_AUDIT=1` to run `mr-dependency-audit` from oldest to newest. |

The initial audit is optional. Every check builds or refreshes the index of all open MRs.
An audit leaves existing pipeline statuses unchanged. Update older branches to include the template
and run an MR pipeline for each one.

### 5. Verify merge protection

1. Open MR A and add `def calculate_total(): return 42` in a new file named `prices.py`.
2. From the same base, open MR B. Add `from prices import calculate_total` and
   `total = calculate_total()` on separate lines in a new file named `order.py`.
3. Check that MR A passes and MR B identifies A as a dependency, with locations in both files.
4. Merge A, update B, and run a pipeline on B's latest commit. Its dependency on A should disappear.
5. Under **Settings → Merge requests → Merge checks**, enable **Pipelines must succeed**.
   Restrict direct pushes to the target branch. Repeat the blocking case to verify that GitLab prevents the merge.

## How the check works

1. The [CLI](core/ci.py) passes the project and MR number to the [analyzer](core/analyzer.py).
   For `!42`, the project-local IID is `42`. In CI, `check` compares the source SHA with the current MR head.
2. The [GitLab client](core/gitlab.py) and [synchronization code](core/sync.py) retrieve all open MRs,
   including drafts and MRs targeting other branches. New or changed revisions trigger downloads of
   diffs and supported files by SHA. Closed and merged MRs drop out of the index.
3. The [indexer](core/index.py) and [parser](core/Analitic/not_explicit_dependencies.py) identify
   changed functions, methods, and classes, added calls, imports and includes, and new or renamed files.
   The SQLite cache at `.mr-guard/analysis.sqlite3` stores names, paths, and line numbers.
   The CI workflow runs independently of the legacy `data/hyperkitty.sqlite3` export.
4. The [blocking algorithm](core/Analitic/mr_blocking.py) compares code references with definitions
   from earlier MRs. Blocked MRs can still provide definitions to later ones.
   [Explicit links](core/Analitic/explicit_dependencies.py) can point to older or newer MRs.
   Any mention of `!123` or the full URL of an open MR in this project can count, even in a comment
   within the description. Self-references and issue numbers such as `#123` are ignored.
5. The [guard](core/guard.py) combines the reasons. `check` reports one MR. `audit` lists all open MRs
   and fails if any of them are blocked.

## Results and retries

| Exit code | Meaning for `check` and `audit` | Next step |
| --- | --- | --- |
| `0` | No blocking dependencies | Review the other required tests. |
| `1` | At least one dependency | Review the report. Merge the prerequisite MR or remove the dependency, then run the check again. |
| `2` | Incomplete check | Check token access, diff limits, and the commit SHA. Start a new pipeline if the previous one is stale. |

Both `1` and `2` fail the job. A single inaccessible MR can prevent the entire project check from completing.
The template sets a one-week expiry for the human-readable `.mr-guard/report.md` and machine-readable
`.mr-guard/report.json`. GitLab displays `.mr-guard/junit.xml` in **Tests**.
Set `MR_GUARD_EXPLICIT` to `block` (default), `warn`, or `off` to control how description links
affect the verdict. Code checks stay active in all three modes.

Results reflect the state at check time. If an MR closes or its description changes without a push,
rerun `mr-dependency-check` manually. Closing an MR removes it from the index without bringing its
code into the target branch.

To retry failed checks after a push to the default branch, protect the branch and configure a separate
**protected, masked** `MR_GUARD_RETRY_TOKEN` with the Developer role and `api` scope.
The `mr-dependency-retrigger` job examines each open MR's current pipeline. If the pipeline belongs
to the project and has failed, the job [retries](https://docs.gitlab.com/api/jobs/) only a failed
`mr-dependency-check`. Successful checks stay unchanged. A retry job failure does not block the default branch pipeline.

## Run locally

Use Python 3.12 and the [CI dependencies](ci/requirements.txt). Tree-sitter may need internet access
to download grammars on first use.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r ci/requirements.txt
python -m unittest discover -s tests -b
```

Set `MR_GUARD_TOKEN` in your environment. For self-managed GitLab, set `GITLAB_API_URL` to your
API endpoint ending in `/api/v4`. The default is `https://gitlab.com/api/v4`.
If `MR_GUARD_TOKEN` is empty, the read commands fall back to `GITLAB_TOKEN`.
The CLI does not load [.env.example](.env.example) or `.env` automatically.

```sh
python main.py audit --project 123
python main.py check --project 123 --iid 42 --output .mr-guard
```

Replace `123` with the numeric project ID and `42` with the MR number. Each run overwrites the
previous reports in the output directory. Use separate `--output` paths to keep both reports.

## Email notifications

MR Guard sends an email when an open MR has been blocking other MRs and its age reaches the configured threshold (7 days by default). Notifications run during `audit` and are disabled by default. To enable them, configure the following environment variables:

- `MR_GUARD_NOTIFY_ENABLED=1` — enable email notifications.
- `MR_GUARD_MAX_DAYS=7` — minimum MR age in days.
- `MR_GUARD_NOTIFY_EMAIL` — fallback recipient if the author's public email is unavailable.
- `SMTP_USER` — sender's email address.
- `SMTP_PASSWORD` — SMTP password (use an app password for Gmail).
- `SMTP_HOST` — SMTP server (default: `smtp.gmail.com`).
- `SMTP_PORT` — SMTP SSL port (default: `465`).

Notifications are sent to the MR author's public email when available. Email delivery failures do not interrupt the audit. Each audit may send repeated notifications.

## Limitations and next steps

- Matching by name and path suffix can confuse unrelated methods or modules. MR Guard does not
  fully resolve types or aliases or detect copied code. Add an explicit link when an older MR depends on a newer one.
- Python uses the built-in AST. JavaScript, TypeScript, TSX, C/C++, Ruby, Go, Java, Rust, and PHP use
  Tree-sitter with varying coverage. Other file types contribute only new or renamed paths.
  Deleted files and removed definitions are skipped.
- Collect false positives during the pilot and add test cases for the project's languages.
  Current extraction tests cover Python and JavaScript.
- Refreshing successful checks after other MRs change would require a GitLab event handler.
  For large projects, measure API traffic and synchronization time before moving the index to a separate service.
