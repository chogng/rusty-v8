"""Select manual runs that can supply staged pairs for fresh consumer checks."""

import json
import os
import re
import subprocess
from functools import cache
from urllib.parse import urlencode

WORKFLOW = ".github/workflows/rusty-v8-release.yml"
# Only consumer and orchestration edits may cross the source-build boundary.
MODIFIED = {
    WORKFLOW,
    "README.md",
    "probe/src/lib.rs",
    "probe/src/array_sort_regression.js",
    "build/v8/smoke.py",
    "build/v8/test_smoke.py",
    "build/v8/test_release.py",
}


@cache
def compatible(sha: str) -> bool:
    if not re.fullmatch("[0-9a-f]{40}", sha):
        return False
    if subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, "HEAD"], check=False
    ).returncode:
        return False
    changes = subprocess.check_output(
        ["git", "diff", "--no-renames", "--name-status", sha, "HEAD"], text=True
    )
    for change in changes.splitlines():
        status, path = change.split("\t", 1)
        if status == "D" and path == ".github/workflows/v8-source.yml":
            continue
        if status in {"A", "M"} and path == "build/v8/reuse.py":
            continue
        if status != "M" or path not in MODIFIED:
            return False
    return True


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", path]))


def sources(repo, branch, sha, current, names):
    base = f"repos/{repo}/actions"
    filters = {"branch": branch} if branch else {"head_sha": sha}
    query = urlencode(dict(event="workflow_dispatch", per_page=20, **filters))
    runs = api(f"{base}/workflows/rusty-v8-release.yml/runs?{query}")
    found = {}
    for run in runs["workflow_runs"]:
        run_id = str(run["id"])
        if (
            run_id == current
            or run["status"] != "completed"
            or run["event"] != "workflow_dispatch"
            or run["path"] != WORKFLOW
            or (run["head_repository"] or {}).get("full_name") != repo
        ):
            continue
        if run["head_sha"] != sha and not (
            branch and run["head_branch"] == branch and compatible(run["head_sha"])
        ):
            continue
        artifacts = api(f"{base}/runs/{run_id}/artifacts?per_page=100")
        for artifact in artifacts["artifacts"]:
            name = artifact["name"]
            if not artifact["expired"] and name in names:
                found.setdefault(name, run_id)
        if len(found) == len(names):
            break
    return found


if __name__ == "__main__":
    env = os.environ
    if "SOURCE_SHA" in env:
        if not compatible(env["SOURCE_SHA"]):
            raise SystemExit("Staged run is not a compatible ancestor")
    else:
        names = {
            f"rusty-v8-{env['VERSION']}-{item['target']}"
            for item in json.loads(env["MATRIX"])["include"]
            if not env["PROBE"] or item["target"] == env["PROBE"]
        }
        print(
            json.dumps(
                sources(
                    env["GITHUB_REPOSITORY"],
                    env["GITHUB_REF_NAME"]
                    if env["GITHUB_REF_TYPE"] == "branch"
                    else "",
                    env["GITHUB_SHA"],
                    env["GITHUB_RUN_ID"],
                    names,
                )
            )
        )
