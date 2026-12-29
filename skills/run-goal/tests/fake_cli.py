"""Stand-in for `gh` and `paseo`. State lives in one JSON file; Git work is real."""
import json
from pathlib import Path
import re
import subprocess
import tempfile


class Refused(Exception):
    pass


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True).stdout.strip()


def option(args, name, default=None):
    return args[args.index(name) + 1] if name in args else default


def options(args, name):
    return [args[index + 1] for index, value in enumerate(args) if value == name]


def reply(world, agent, prompt):
    """Act as the agent for one prompt: do its Git work and return its final text."""
    marker = re.search(r"\[goalctl ([\w-]+)/(\w+)/([a-z]+)-(\d+)/(\d+)\]", prompt)
    _, key, role, count, nudge = marker.groups()
    act = world["script"].get(f"{key}/{role}-{count}/{nudge}", world["script"].get(f"{key}/{role}-{count}", {}))
    if act.get("text") is not None:
        return act["text"]
    cwd = agent["cwd"]
    head = git("rev-parse", "HEAD", cwd=cwd)
    if act.get("leftover"):
        (Path(cwd) / "leftover.txt").write_text("x")
    if role == "plan":
        value = {"summary": f"PLAN-SECRET-{key}", "files": world["files"].get(key, [f"{key.lower()}.txt"]),
                 "steps": ["edit"], "verify": ["true"], "decisions": [], "contradictions": []}
    elif role == "critique":
        value = {"missing_decisions": [], "weak_criteria": [], "contradictions": []}
    elif role == "impl":
        if not act.get("noop"):
            name = act.get("file", world["files"].get(key, [f"{key.lower()}.txt"])[0])
            (Path(cwd) / name).parent.mkdir(parents=True, exist_ok=True)
            if act.get("delete"):
                git("rm", "-q", act["delete"], cwd=cwd)
            if not act.get("delete") or act.get("content") is not None:
                mode = "w" if act.get("overwrite") else "a"
                with open(Path(cwd) / name, mode, encoding="utf-8") as stream:
                    stream.write(act.get("content", f"{key} {role}-{count}\n"))
                if not act.get("dirty"):
                    git("add", name, cwd=cwd)
            if not act.get("dirty"):
                git("commit", "-qm", f"{key} {count}", cwd=cwd)
        end = git("rev-parse", "HEAD", cwd=cwd)
        span = act.get("short_sha")
        value = {"status": "done", "cwd": cwd, "start_sha": head[:span] if span else head,
                 "head_sha": end[:span] if span else end,
                 "summary": "IMPL-SECRET", "tests": ["true: ok"], "real_check": "ran it", "decisions": [],
                 "question": None}
    else:
        brief = next(text for text in reversed(agent["prompts"]) if "## Acceptance criteria" in text)
        section = brief.split("## Acceptance criteria", 1)[1].split("## Decisions", 1)[0]
        ids = re.findall(r"^- ((?:AC|RISK|GOAL)-\w+)$", section, re.MULTILINE)
        span = act.get("short_sha")
        value = {"sha": head[:span] if span else head, "verdict": "PASS",
                 "criteria": [{"id": ident, "status": "pass", "evidence": "ran"} for ident in ids],
                 "blocking": [], "nonblocking": [], "decisions": []}
    value.update(act.get("value", {}))
    for entry in value.get("criteria", []):
        entry.setdefault("evidence", "ran")
    return "done\n" + json.dumps(value)


def deliver(world, agent, prompt):
    agent["items"].append({"type": "user_message", "text": prompt})
    if world.get("hold"):
        agent["status"] = "running"
        return
    agent["items"].append({"type": "assistant_message", "text": reply(world, agent, prompt)})


def paseo(world, args):
    command = args[0]
    if command == "run":
        agent = {"id": f"agent-{len(world['agents']) + 1}", "cwd": world.get("wrong_cwd") or option(args, "--cwd"),
                 "labels": dict(item.split("=", 1) for item in options(args, "--label")),
                 "env": dict(item.split("=", 1) for item in options(args, "--env")),
                 "caller": world["env"].get("PASEO_AGENT_ID"), "status": "idle", "archived": False, "items": [],
                 "provider": option(args, "--provider"), "model": option(args, "--model"),
                 "mode": option(args, "--mode"), "thinking": option(args, "--thinking"), "args": args,
                 "prompts": [args[-1]], "workspaceId": "w1"}
        world["agents"].append(agent)
        if not world.get("wrong_cwd"):
            deliver(world, agent, args[-1])
        return {"agentId": agent["id"], "cwd": agent["cwd"]}
    if command == "ls":
        labels = dict(item.split("=", 1) for item in options(args, "--label"))
        return [agent for agent in world["agents"] if labels.items() <= agent["labels"].items()
                and ("-a" in args or not agent["archived"])]
    if command == "workspace":
        return {}
    ident = args[1]
    if command == "send" and ident == "lead":
        if world.get("lead_down"):
            raise Refused("lead is gone")
        if world["env"].get("PASEO_AGENT_ID") != "lead" or option(args, "--behavior") != "queue":
            raise Refused("lead messages must be queued")
        world["lead"].append(option(args, "--prompt"))
        return {}
    agent = next(item for item in world["agents"] if item["id"] == ident)
    if command == "send":
        if agent["archived"]:
            raise Refused("archived")
        agent["prompts"].append(option(args, "--prompt"))
        deliver(world, agent, option(args, "--prompt"))
    elif command == "archive":
        agent["archived"] = True
    elif command == "inspect":
        return {"Status": agent["status"], "Archived": agent["archived"],
                "PendingPermissions": world.get("permissions", [])}
    elif command == "logs":
        return {"items": agent["items"]}
    return {}


def pr_json(world, pr):
    head = git("rev-parse", f"refs/heads/{pr['branch']}", cwd=world["remote"]) if pr["state"] == "OPEN" else pr["head"]
    head = pr.get("force_head") or head
    key = re.search(r"goalctl:[\w-]+:(\w+)", pr["body"])[1]
    checks = world["checks"].get(f"{key}@{pr['views']}") or world["checks"].get(key) or world["checks"]["*"]
    return {"number": pr["number"], "state": pr["state"], "headRefOid": head, "baseRefName": "main",
            "body": pr["body"], "mergeable": mergeable(world, head) if pr["state"] == "OPEN" else "UNKNOWN",
            "mergeCommit": {"oid": pr["merge"]} if pr.get("merge") else None, "statusCheckRollup": checks}


def mergeable(world, head):
    result = subprocess.run(["git", "merge-tree", "--write-tree", "main", head], cwd=world["remote"],
                            capture_output=True)
    return "CONFLICTING" if result.returncode else "MERGEABLE"


def gh(world, args):
    world["calls"].append(" ".join(args[:2]))
    kind = args[:2]
    if kind == ["issue", "list"]:
        return world["issues"]
    if kind == ["issue", "view"]:
        return next(item for item in world["issues"] if item["number"] == int(args[2]))
    if kind == ["issue", "create"]:
        number = len(world["issues"]) + 1
        world["issues"].append({"number": number, "body": world["stdin"], "state": "OPEN",
                                "title": option(args, "--title")})
        return f"https://github.com/o/r/issues/{number}"
    if kind == ["pr", "list"]:
        return [pr_json(world, pr) for pr in world["prs"] if pr["branch"] == option(args, "--head")]
    if kind == ["pr", "create"]:
        number = 100 + len(world["prs"])
        world["prs"].append({"number": number, "branch": option(args, "--head"), "state": "OPEN", "views": 0,
                             "body": world["stdin"]})
        return f"https://github.com/o/r/pull/{number}"
    if args[0] == "pr":
        pr = next(item for item in world["prs"] if item["number"] == int(args[2]))
        if args[1] == "view":
            pr["views"] += 1
            return pr_json(world, pr)
        head = git("rev-parse", f"refs/heads/{pr['branch']}", cwd=world["remote"])
        if option(args, "--match-head-commit") != head:
            raise Refused("head mismatch")
        with tempfile.TemporaryDirectory() as folder:
            git("clone", "-q", world["remote"], folder, cwd="/")
            git("merge", "-q", "--no-ff", "-m", f"Merge PR {pr['number']}", f"origin/{pr['branch']}", cwd=folder)
            git("push", "-q", "origin", "main", cwd=folder)
            pr.update(state="MERGED", head=head, merge=git("rev-parse", "HEAD", cwd=folder))
        world["merged"].append(pr["number"])
        return ""
    if args[0] == "run":
        return "FAILED-LOG-TAIL"
    if args[0] == "api":
        if "deployments" in args[1]:
            return world["deployments"]
        if "actions/runs" in args[1]:
            event = "push" if any(pr.get("merge") and pr["merge"] in args[1] for pr in world["prs"]) else "pull_request"
            return {"workflow_runs": [{"workflow_id": flow, "event": event} for flow in world["flows"][event]]}
        if "check-suites" in args[1]:
            return {"check_suites": [{"app": {"slug": slug}, "latest_check_runs_count": count,
                                      "status": world.get("suite_status", "completed")}
                                     for slug, count in world["suites"]]}
        if "check-runs" in args[1]:
            return {"check_runs": [{"name": name, "status": "completed" if value else "in_progress",
                                    "conclusion": value} for name, value in world["base_checks"]]}
        return {"statuses": []}
    raise Refused(f"unexpected gh {args}")


def call(path, name, args, stdin, env):
    """(exit code, stdout, stderr) of one fake command."""
    world = json.loads(Path(path).read_text())
    if f"{name} {args[0]}" in world.get("fail", []):
        return 1, "", "network down"
    if name == "paseo":
        args = [item for item in args if item != "--json"]
    world.update(stdin=stdin, env=dict(env))
    try:
        result = {"gh": gh, "paseo": paseo}[name](world, args)
    except Refused as exc:
        return 1, "", str(exc)
    del world["stdin"], world["env"]
    Path(path).write_text(json.dumps(world))
    return 0, result if isinstance(result, str) else json.dumps(result), ""
