#!/usr/bin/env python3
"""Create Agent Harness labels, milestones and issues in a GitHub repo using the gh CLI.

Usage:
    python3 create_github_issues.py --repo OWNER/REPO --dry-run   # preview
    python3 create_github_issues.py --repo OWNER/REPO             # create

Requires: gh CLI, authenticated (`gh auth login`) with write access to the repo.
Safe to re-run: created issues are recorded in created-issues.json and skipped next time.
Dependencies ("Depends on") are rendered as #issue links, since issues are created in dependency order.
"""
import argparse
import json
import os
import subprocess
import sys

STATE_FILE = "created-issues.json"


def gh(args, dry, input_text=None):
    if dry:
        print("DRY:", "gh", " ".join(a if " " not in a else repr(a) for a in args))
        return ""
    r = subprocess.run(["gh", *args], input=input_text, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return r.stdout.strip()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--repo", required=True, help="OWNER/REPO")
    p.add_argument("--data", default="agent-harness-issues.json")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    data = json.load(open(a.data))
    created = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}

    for name, (color, desc) in data["labels"].items():
        gh(["label", "create", name, "--repo", a.repo, "--color", color, "--description", desc, "--force"], a.dry_run)

    existing = set()
    if not a.dry_run:
        out = gh(["api", f"repos/{a.repo}/milestones?state=all&per_page=100", "--jq", ".[].title"], False)
        existing = set(out.splitlines())
    for title, desc in data["milestones"]:
        if title not in existing:
            gh(["api", f"repos/{a.repo}/milestones", "-f", f"title={title}", "-f", f"description={desc}"], a.dry_run)

    for x in data["issues"]:
        if x["id"] in created:
            print("skip", x["id"], "->", f"#{created[x['id']]}")
            continue
        body = x["body"]
        for d in x["depends_on"]:
            body = body.replace("{" + d + "}", f"#{created[d]}" if d in created else d)
        args = ["issue", "create", "--repo", a.repo, "--title", x["title"], "--milestone", x["milestone"], "--body-file", "-"]
        for l in x["labels"]:
            args += ["--label", l]
        url = gh(args, a.dry_run, input_text=body)
        if a.dry_run:
            created[x["id"]] = "?"
            continue
        created[x["id"]] = url.rstrip("/").rsplit("/", 1)[-1]
        json.dump(created, open(STATE_FILE, "w"), indent=2)
        print("created", x["id"], url)

    print(f"done: {len(data['issues'])} issues")


if __name__ == "__main__":
    sys.exit(main())
