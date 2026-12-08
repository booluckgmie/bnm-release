"""Turn data/health.json into ONE GitHub issue, so a broken collector is noticed within hours.

The collector runs every 30 minutes, so failing the run would send an email every 30 minutes. Instead:
  - a source starts failing      -> open one issue (GitHub emails you once)
  - the set of problems changes  -> comment on that issue
  - everything works again       -> comment and close it

Run by the workflow after the data commit, with GH_TOKEN set:  python -m scraper.alert
Needs the `issues: write` permission. Only the standard library and the `gh` CLI (present on runners).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("BNM_DATA_DIR", ROOT / "data"))
TITLE = "Collector health: BNM data is not updating"


def body(health: dict) -> str:
    lines = ["The BNM collector has a source it cannot read. New BNM items may be missing from the site "
             "until this is fixed.", ""]
    for name, src in sorted(health["sources"].items()):
        if src.get("status") == "failed":
            since = f" (failing since {src['failing_since']})" if src.get("failing_since") else ""
            lines.append(f"- **{name}**: {src['problem']}{since}")
    lines += ["", f"Last time every source worked: {health.get('last_success_at') or 'unknown'}.",
              "", "Details: `data/health.json`. This issue closes by itself when the problem is gone."]
    return "\n".join(lines)


def gh(run, *args: str) -> str:
    out = run(["gh", *args], capture_output=True, text=True, check=True)
    return out.stdout


def main(run=subprocess.run, health_path: Path | None = None) -> int:
    path = health_path or DATA / "health.json"
    try:
        health = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"no health report to act on ({e})", file=sys.stderr)
        return 0
    open_issues = json.loads(gh(run, "issue", "list", "--state", "open", "--limit", "100",
                                "--json", "number,title,body") or "[]")
    mine = next((i for i in open_issues if i["title"] == TITLE), None)

    if health.get("ok"):
        if mine:
            gh(run, "issue", "close", str(mine["number"]), "--comment",
               f"Every source works again (last full success {health.get('last_success_at')}). Closing.")
            print(f"closed issue #{mine['number']}")
        return 0

    text = body(health)
    if mine is None:
        gh(run, "issue", "create", "--title", TITLE, "--body", text)
        print("opened a health issue")
    elif mine["body"].strip() != text.strip():
        gh(run, "issue", "comment", str(mine["number"]), "--body", "The problems changed:\n\n" + text)
        gh(run, "issue", "edit", str(mine["number"]), "--body", text)
        print(f"updated issue #{mine['number']}")
    else:
        print(f"issue #{mine['number']} is already up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
