#!/usr/bin/env python3
"""Deterministic runner for one approved goal contract.

A model writes the contract, the plans, the code and the reviews. This script owns
everything else: state, waiting, worktrees, GitHub writes, gates and merges. Every
remote write looks for its own earlier result first, so a restart repeats nothing.
Stdlib only, Python 3.10+. Requires git, gh and paseo.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import fnmatch
from graphlib import CycleError, TopologicalSorter
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve()
BRIEFS = HERE.parents[1] / "references" / "briefs"
TASKCTL = HERE.parents[2] / "execute-tasks" / "scripts" / "taskctl.py"
spec = importlib.util.spec_from_file_location("taskctl", TASKCTL)
taskctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(taskctl)

POLL_SECONDS = 15
MAX_PARALLEL = 3
REPAIRS_BEFORE_REPLAN = 2
MAX_NUDGES = 2
MAX_SYNCS = 5
TURN_ALERT_SECONDS = 1800
NO_CHECKS_GRACE = 90
CRITIQUE_WAIT = 240
ROLES = {"plan": "planner", "impl": "worker", "review": "reviewer", "critique": "planner", "goal": "reviewer"}
PROFILE_ROLES = ("planner", "worker", "reviewer")
PROFILE_FIELDS = ("provider", "model", "modeId", "thinkingOptionId")
PROFILE_ALIASES = {"provider": "provider", "model": "model", "mode": "modeId", "modeId": "modeId",
                   "thinking": "thinkingOptionId", "effort": "thinkingOptionId",
                   "thinkingOptionId": "thinkingOptionId"}
READONLY_MODES = {"plan", "read-only", "readonly", "read_only"}
CLEAR_VALUES = {"", "-", "unset"}
CRITICAL = {"product_behavior", "data_loss", "security", "privacy_legal", "cost", "compatibility", "rollout",
            "contract_change"}
ACTIVE = {"setup", "plan", "implement", "publish", "ci", "review", "merge", "verify"}
TERMINAL = {"merged", "stopped"}
CI_FAIL = {"FAILURE", "ERROR"}
CI_INFRA = {"CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "STALE"}
CI_OK = {"SUCCESS", "NEUTRAL", "SKIPPED"}
PERMISSIONS = {"issues", "push", "pr", "merge", "deploy"}
CALLER_ENV = ("PASEO_AGENT_ID", "PASEO_WORKSPACE_ID", "PASEO_AGENT_CWD")
DEFAULT_POLICY = {"merge_deploys": "unknown", "evidence": "", "required_checks": [], "merge_method": "merge",
                  "known_apps": ["github-actions"], "known_statuses": [], "settle_seconds": 90}
CI_PATH = re.compile(r"(^|/)(\.github/(workflows|actions)/|\.circleci/|\.buildkite/"
                     r"|(\.gitlab-ci\.ya?ml|Jenkinsfile|azure-pipelines\.ya?ml)$)")
DATA_PATH = re.compile(r"(^|/)((migrations?|migrate|alembic)/|schema\.(prisma|sql|rb)$)")
TEST_PATH = re.compile(r"(^|/)((tests?|__tests__|specs?|e2e)/|test_[^/]*$|[^/]*([._-](test|spec)|Tests?)\.\w+$)")
TEST_OFF = re.compile(r"\b(skip|skipIf|skipUnless|skipif|xfail|xit|xtest|xdescribe|Skip|SkipNow|Disabled|Ignore)\b"
                      r"|\.(only|todo)\b")
GUARDED_WORDS = {"auth", "authentication", "authorization", "oauth", "login", "password", "permission", "permissions",
                 "rbac", "jwt", "crypto", "secret", "secrets", "payment", "payments", "billing", "checkout", "invoice",
                 "invoices"}


class GoalError(Exception):
    """A contract, state or identity problem that needs a person."""


class Transient(Exception):
    """An external command failed; the next tick tries again."""


# ---------------------------------------------------------------- helpers

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return "sha256:" + hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=1, ensure_ascii=False)
    os.replace(temporary, path)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clip(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def same_sha(reported, expected):
    return (isinstance(reported, str) and isinstance(expected, str)
            and bool(re.fullmatch(r"[0-9a-f]{7,40}", reported.lower()))
            and expected.lower().startswith(reported.lower()))


def run(args, cwd=None, stdin=None, env=None, check=True):
    result = subprocess.run([str(item) for item in args], cwd=cwd, input=stdin, text=True,
                            capture_output=True, env=env)
    if check and result.returncode:
        raise Transient(f"{' '.join(map(str, args[:4]))}: {clip(result.stderr or result.stdout, 400)}")
    return result


def out(args, **kwargs):
    return run(args, **kwargs).stdout.strip()


def parse_json(text, source):
    starts = [index for index in (text.find("{"), text.find("[")) if index >= 0]
    if not starts:
        raise Transient(f"{source}: no JSON in output")
    try:
        return json.JSONDecoder().raw_decode(text[min(starts):])[0]
    except ValueError as exc:
        raise Transient(f"{source}: invalid JSON: {exc}")


def last_object(text, required):
    """The last JSON object in a reply that has every required key."""
    decoder, found, index = json.JSONDecoder(), None, text.find("{")
    while index >= 0:
        try:
            value, length = decoder.raw_decode(text[index:])
        except ValueError:
            index = text.find("{", index + 1)
            continue
        if isinstance(value, dict) and required <= set(value):
            found = value
        index = text.find("{", index + length)
    return found


@contextmanager
def lock(path, probe=False):
    """The runner's exclusive lock. A probe only tests it and never excludes another probe."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as handle:
        for attempt in range(1 if probe else 10):
            try:
                fcntl.flock(handle, (fcntl.LOCK_SH if probe else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                break
            except OSError:
                if not probe:
                    time.sleep(0.2)
        else:
            raise GoalError("another runner holds this goal")
        yield


# ---------------------------------------------------------------- contract

def need(condition, message):
    if not condition:
        raise GoalError(message)


def text_list(value):
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def validate_acceptance(criteria, name):
    need(isinstance(criteria, list) and criteria, f"{name}.acceptance: at least one")
    ids = []
    for entry in criteria:
        need(isinstance(entry, dict) and set(entry) == {"id", "given", "when", "then", "check"}
             and all(isinstance(value, str) and value.strip() for value in entry.values()),
             f"{name}.acceptance: id, given, when, then, check")
        ids.append(entry["id"])
    need(len(ids) == len(set(ids)), f"{name}.acceptance: duplicate ids")
    need(not [ident for ident in ids if ident.startswith("RISK-")], f"{name}.acceptance: RISK- ids are reserved")


def validate_contract(contract):
    need(isinstance(contract, dict), "contract must be an object")
    allowed = {"goal", "title", "outcome", "repo", "base", "decisions", "evidence", "open_questions",
               "permissions", "issues", "policy", "acceptance"}
    need(set(contract) <= allowed, f"unknown contract fields: {sorted(set(contract) - allowed)}")
    need(re.fullmatch(r"[a-z0-9][a-z0-9-]{2,60}", str(contract.get("goal", ""))), "goal: lowercase kebab-case id")
    need(re.fullmatch(r"[\w.-]+/[\w.-]+", str(contract.get("repo", ""))), "repo: owner/name")
    for field in ("title", "outcome", "base"):
        need(isinstance(contract.get(field), str) and contract[field].strip(), f"{field}: required text")
    need(contract.get("open_questions") == [], "open_questions must be [] before approval")
    need(text_list(contract.get("evidence")), "evidence: list of text")
    for item in contract.get("decisions") or []:
        need(isinstance(item, dict) and all(str(item.get(key, "")).strip() for key in
                                            ("id", "question", "answer", "source")),
             "each decision needs id, question, answer and source")
    grants = contract.get("permissions")
    need(isinstance(grants, dict) and set(grants) == PERMISSIONS
         and all(isinstance(value, bool) for value in grants.values()),
         f"permissions: booleans for {sorted(PERMISSIONS)}")
    need(not grants["deploy"], "permissions.deploy must be false; deployment is approved after the report")
    need(grants["issues"] and grants["push"] and grants["pr"], "permissions issues, push and pr are required")
    issues = contract.get("issues")
    need(isinstance(issues, list) and issues, "issues: at least one")
    keys = [item.get("key") for item in issues if isinstance(item, dict)]
    need(len(keys) == len(issues) == len(set(keys))
         and all(re.fullmatch(r"[A-Z][A-Z0-9]{0,7}", str(key)) for key in keys), "issue keys: unique, like A or B2")
    for item in issues:
        key = item["key"]
        extra = set(item) - {"key", "title", "summary", "number", "acceptance", "out_of_scope", "depends_on", "touches"}
        need(not extra, f"{key}: unknown fields {sorted(extra)}")
        for field in ("title", "summary"):
            need(isinstance(item.get(field), str) and item[field].strip(), f"{key}.{field}: required text")
        need(item.get("number") is None or (isinstance(item["number"], int) and item["number"] > 0),
             f"{key}.number: existing issue number or null")
        need(text_list(item.get("touches")) and item["touches"], f"{key}.touches: path patterns are required")
        need(isinstance(item.get("out_of_scope", []), list), f"{key}.out_of_scope: list")
        need(isinstance(item.get("depends_on", []), list) and set(item.get("depends_on", [])) <= set(keys) - {key},
             f"{key}.depends_on: other issue keys")
        validate_acceptance(item.get("acceptance"), key)
    if len(issues) > 1:
        validate_acceptance(contract.get("acceptance"), "goal")
    else:
        need(not contract.get("acceptance"), "goal.acceptance is only for two or more issues; with one issue put these "
             "criteria in the issue, where the review checks them before the merge")
    try:
        tuple(TopologicalSorter({item["key"]: item.get("depends_on", []) for item in issues}).static_order())
    except CycleError as exc:
        raise GoalError(f"dependency cycle: {' -> '.join(exc.args[1])}")
    numbers = [item["number"] for item in issues if item.get("number")]
    need(len(numbers) == len(set(numbers)), "an existing issue number is used twice")
    return contract


def validate_policy(policy):
    need(set(policy) == set(DEFAULT_POLICY), "policy fields are incomplete")
    need(policy["merge_deploys"] in ("yes", "no", "unknown"), "merge_deploys: yes, no or unknown")
    need(policy["merge_deploys"] != "no" or policy["evidence"].strip(), "merge_deploys=no needs evidence")
    need(policy["merge_method"] in ("merge", "squash", "rebase"), "merge_method: merge, squash or rebase")
    return policy


def acceptance_text(issue):
    """One rendering for the GitHub issue, the plan, the implementation and the review."""
    return "\n".join(f"- {item['id']}\n  - Given: {item['given']}\n  - When: {item['when']}\n"
                     f"  - Then: {item['then']}\n  - Check: {item['check']}" for item in issue["acceptance"])


def covered(pattern, path):
    """Strict match of one changed path, unlike the scheduler's overlap, which may report a false one."""
    pattern = pattern.removeprefix("shared:").strip()
    folder = pattern.removesuffix("**")
    return path == pattern or (folder.endswith("/") and path.startswith(folder)) \
        or fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(path, pattern.replace("**/", ""))


def sensitive(path):
    """The pattern of the CI or data path that this file is, or None."""
    if CI_PATH.search(path):
        return CI_PATH
    return DATA_PATH if DATA_PATH.search(path) and not TEST_PATH.search(path) and not path.endswith(".md") else None


def undeclared(touches, paths):
    """CI and data paths that the approved contract does not name. A broad pattern such as ** does not name them."""
    return [path for path in paths if (kind := sensitive(path)) and not any(
        kind.search(pattern.removeprefix("shared:").strip()) and covered(pattern, path) for pattern in touches)]


def guarded(path):
    words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", path)
    return not path.endswith(".md") and not TEST_PATH.search(path) and bool({w.lower() for w in words} & GUARDED_WORDS)


def risk_text(risks):
    def listing(paths):
        more = f" and {len(paths) - 40} more" if len(paths) > 40 else ""
        return ", ".join(f"`{path}`" for path in paths[:40]) + more
    return "\n".join(f"- {ident}\n  - Requirement: {entry['text']}\n  - Paths: {listing(entry['paths'])}"
                     for ident, entry in risks.items()) or "- none"


def check_result(checks, required=()):
    """('wait'|'pass'|'fail'|'infra', [(name, url)]) for (name, value, url) entries."""
    results = {}
    for name, value, _ in checks:
        results.setdefault(name, set()).add(value)
    failed = sorted({(name, url) for name, value, url in checks if value in CI_FAIL})
    if failed:
        return "fail", failed
    infra = sorted(name for name, values in results.items() if values & CI_INFRA)
    if infra:
        return "infra", [(name, "") for name in infra]
    missing = {name for name in required if results.get(name) != {"SUCCESS"}}
    pending = {name for name, values in results.items() if not values <= CI_OK}
    if missing or pending:
        return "wait", [(name, "") for name in sorted(missing | pending)]
    return "pass", []


def ci_text(policy):
    return ", ".join(f"`{name}`" for name in policy["required_checks"]) or "none"


def bullets(items):
    return "\n".join(f"- {item}" for item in items) or "- none"


def decisions_text(contract, answers=()):
    lines = [f"{item['id']}: {item['question']} -> {item['answer']}" for item in contract["decisions"]]
    lines += [f"{item['id']} (answered by the user during the run): {item['text']} -> {item['answer']}"
              for item in answers]
    return bullets(lines)


def render_brief(name, **values):
    text = (BRIEFS / f"{name}.md").read_text(encoding="utf-8")
    fields = set(re.findall(r"\{\{(\w+)\}\}", text))
    need(fields <= set(values), f"brief {name} lacks {sorted(fields - set(values))}")
    return re.sub(r"\{\{(\w+)\}\}", lambda match: str(values[match[1]]), text)


# ---------------------------------------------------------------- repository and stored state

class Store:
    def __init__(self, cwd=None):
        listing = out(["git", "worktree", "list", "--porcelain"], cwd=cwd)
        self.root = Path(listing.splitlines()[0].split(" ", 1)[1]).resolve()
        common = out(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
        self.base = Path(common).resolve() / "agent-workflow"

    def dir(self, goal):
        need(re.fullmatch(r"[a-z0-9][a-z0-9-]{2,60}", goal), f"invalid goal id: {goal!r}")
        return self.base / "goals" / goal

    def goals(self):
        folder = self.base / "goals"
        return sorted(path.name for path in folder.iterdir() if (path / "state.json").exists()) \
            if folder.is_dir() else []

    def load(self, goal):
        folder = self.dir(goal)
        need((folder / "state.json").exists(), f"no approved goal {goal}; known: {', '.join(self.goals()) or 'none'}")
        return read_json(folder / "contract.json"), read_json(folder / "state.json")

    def policy(self):
        path = self.base / "goal-policy.json"
        return {**DEFAULT_POLICY, **(read_json(path) if path.exists() else {})}

    def event(self, goal, **fields):
        path = self.dir(goal) / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": now(), **fields}, ensure_ascii=False) + "\n")


def normalize_profile(raw, label):
    need(isinstance(raw, dict), f"profile {label!r} must be an object")
    fields = {}
    for key in PROFILE_FIELDS:
        value = raw.get(key)
        need(value is None or isinstance(value, str), f"profile {label!r}.{key} must be text or null")
        fields[key] = (value or "").strip() or None
    need(fields["provider"], f"profile {label!r} needs provider")
    return fields


def read_paseo_profiles():
    path = Path(os.environ.get("PASEO_HOME") or Path.home() / ".paseo") / "config.json"
    try:
        entries = read_json(path)["daemon"]["agentProfiles"]
        need(isinstance(entries, list), "daemon.agentProfiles must be a list")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise GoalError(f"cannot read agent profiles from {path}: {exc}")
    by_name = {}
    for item in entries:
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
            by_name.setdefault(item["name"].strip(), []).append(item)
    return by_name


def pick_paseo_profile(by_name, name):
    matches = by_name.get(name, [])
    if len(matches) != 1:
        hint = f" (available: {', '.join(sorted(by_name))}; map with `profiles <goal> --role ...`)" if by_name else ""
        raise GoalError(f"Paseo agent profile {name!r}: expected one, found {len(matches)}{hint}")
    return normalize_profile(matches[0], name)


def available_profiles(by_name):
    found = {}
    for name, matches in sorted(by_name.items()):
        if len(matches) == 1:
            try:
                found[name] = normalize_profile(matches[0], name)
            except GoalError:
                pass
    return found


def load_profiles(role_map=None, by_name=None):
    by_name = read_paseo_profiles() if by_name is None else by_name
    role_map = role_map or {}
    return {role: pick_paseo_profile(by_name, role_map.get(role, role)) for role in PROFILE_ROLES}


def inspect_default_profiles(by_name):
    resolved, missing = {}, []
    for role in PROFILE_ROLES:
        matches = by_name.get(role, [])
        if len(matches) == 1:
            resolved[role] = normalize_profile(matches[0], role)
        elif not matches:
            resolved[role] = None
            missing.append(role)
        else:
            raise GoalError(f"Paseo agent profile {role!r}: expected one, found {len(matches)}")
    return resolved, missing


def format_profile(profile):
    head = f"{profile['provider']}/{profile['model']}" if profile.get("model") else profile["provider"]
    extras = [profile[key] for key in ("thinkingOptionId", "modeId") if profile.get(key)]
    return f"{head} ({', '.join(extras)})" if extras else head


def profile_warnings(profiles):
    warnings = []
    for role in ("worker", "reviewer"):
        entry = profiles.get(role)
        if not entry:
            continue
        mode = (entry.get("modeId") or "").lower()
        if mode in READONLY_MODES:
            detail = "editing files and committing" if role == "worker" else "running checks or adding temporary files"
            warnings.append(f"{role} uses mode {entry['modeId']!r}, which may block {detail}.")
    return warnings


def expand_targets(target):
    if target == "all":
        return list(PROFILE_ROLES)
    need(target in PROFILE_ROLES, f"unknown role {target!r}; choose from {', '.join(PROFILE_ROLES)}, all")
    return [target]


def parse_role_maps(items):
    mapped = {}
    for entry in items or ():
        need("=" in entry, f"--role needs ROLE=PROFILE, got {entry!r}")
        target, name = (part.strip() for part in entry.split("=", 1))
        need(name, f"--role {target} needs a Paseo profile name")
        for role in expand_targets(target):
            mapped[role] = name
    return mapped


def parse_field_sets(items):
    changes = []
    for entry in items or ():
        need("=" in entry and "." in entry.split("=", 1)[0], f"--set needs ROLE.FIELD=VALUE, got {entry!r}")
        left, value = entry.split("=", 1)
        target, field = (part.strip() for part in left.rsplit(".", 1))
        canonical_field = PROFILE_ALIASES.get(field)
        need(canonical_field, f"unknown profile field {field!r}; choose from provider, model, mode, effort")
        raw = value.strip()
        resolved_value = None if raw.lower() in CLEAR_VALUES else raw
        for role in expand_targets(target):
            changes.append((role, canonical_field, resolved_value))
    return changes


def pending_profiles(folder, state):
    """Effective profiles for an approved goal, including any queued inbox update not yet consumed by the runner."""
    profiles = {role: normalize_profile(state["profiles"][role], role) for role in PROFILE_ROLES}
    inbox = folder / "inbox"
    if inbox.is_dir():
        for path in sorted(inbox.glob("*.json")):
            try:
                entry = read_json(path)
            except (OSError, ValueError):
                continue
            if entry.get("type") == "profiles" and isinstance(entry.get("profiles"), dict):
                profiles = {role: normalize_profile(entry["profiles"][role], role) for role in PROFILE_ROLES}
    return profiles


def goal_profiles(store, goal, by_name=None):
    """Resolved profiles for a drafted or approved goal (or Paseo defaults if no overrides exist yet)."""
    folder = store.dir(goal)
    if (folder / "state.json").exists():
        return pending_profiles(folder, read_json(folder / "state.json"))
    saved = folder / "profiles.json"
    if saved.exists():
        data = read_json(saved)
        return {role: normalize_profile(data[role], role) for role in PROFILE_ROLES}
    return load_profiles(by_name=by_name)


def new_check_state(previous=None):
    """Turn numbers continue, because a repeated number would adopt the earlier session and its old reply."""
    return {"turn": None, "counts": (previous or {}).get("counts", {}), "sha": None, "result": None, "criteria": {}, "findings": [], "errors": 0,
            "retry_at": None}


def new_issue_state():
    return {"phase": "waiting", "number": None, "worktree": None, "branch": None, "pr": None, "sha": None,
            "impl": None, "impl_profile": None, "turn": None, "counts": {}, "plan": None, "mode": "implement",
            "repairs": 0, "replans": 0, "consults": 0, "syncs": 0, "findings": [], "notes": [], "criteria": {},
            "reviewed_sha": None, "passed_sha": None, "merge_approved": None, "tripwire": None,
            "decisions": [], "nonblocking": [], "report": None, "pushed_at": None, "merge_sha": None,
            "merged_at": None, "base_ci": None, "errors": 0, "retry_at": None, "reason": None}


# ---------------------------------------------------------------- Paseo

def paseo_env(sender=None):
    env = {key: value for key, value in os.environ.items() if key not in CALLER_ENV}
    if sender:
        env["PASEO_AGENT_ID"] = sender
    return env


def worker_env(folder):
    """No GitHub login, push target, SSH or Railway token for agents; only the runner publishes."""
    empty = folder / "no-gh"
    empty.mkdir(parents=True, exist_ok=True)
    return {"GH_CONFIG_DIR": str(empty), "GH_TOKEN": "", "GITHUB_TOKEN": "", "RAILWAY_TOKEN": "disabled",
            "GIT_SSH_COMMAND": "false", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "remote.origin.pushurl",
            "GIT_CONFIG_VALUE_0": "/nonexistent/push-disabled"}


def paseo_json(*args, sender=None):
    return parse_json(out(["paseo", *args, "--json"], env=paseo_env(sender)), f"paseo {args[0]}")


def agent_find(labels):
    args = ["ls", "-g", "-a"]
    for key, value in labels.items():
        args += ["--label", f"{key}={value}"]
    listing = paseo_json(*args)
    return listing[0]["id"] if listing else None


def agent_start(profile, cwd, title, labels, env, prompt):
    args = ["run", "--no-wait", "--new-workspace", "local", "--cwd", str(cwd), "--provider", profile["provider"]]
    for flag, key in (("--model", "model"), ("--mode", "modeId"), ("--thinking", "thinkingOptionId")):
        if profile.get(key):
            args += [flag, profile[key]]
    args += ["--title", title]
    for key, value in labels.items():
        args += ["--label", f"{key}={value}"]
    for key, value in env.items():
        args += ["--env", f"{key}={value}"]
    started = paseo_json(*args, prompt)
    if Path(started["cwd"]).resolve() != Path(cwd).resolve():
        run(["paseo", "archive", started["agentId"], "--force"], env=paseo_env(), check=False)
        raise GoalError(f"Paseo started {title} in {started['cwd']} instead of {cwd}")
    return started["agentId"]


def agent_log(agent):
    return paseo_json("logs", agent).get("items", [])


def message_text(item):
    if item.get("type") == "user_message":
        return item.get("text") or ""
    return (item.get("agentMessage") or {}).get("text") or ""


def agent_reply(items, marker):
    """(turn was delivered, assistant text after it)."""
    position = next((index for index in range(len(items) - 1, -1, -1) if marker in message_text(items[index])), None)
    if position is None:
        return False, None
    return True, "".join(item.get("text") or "" for item in items[position:]
                         if item.get("type") == "assistant_message")


REPLY = {
    "plan": {"summary": str, "files": list, "steps": list, "verify": list, "decisions": list, "contradictions": list},
    "impl": {"status": str, "cwd": str, "start_sha": str, "head_sha": str, "summary": str, "tests": list,
             "real_check": str, "decisions": list, "question": (dict, type(None))},
    "review": {"sha": str, "verdict": str, "criteria": list, "blocking": list, "nonblocking": list,
               "decisions": list},
}
REPLY["goal"] = REPLY["review"]
REPLY["critique"] = {"missing_decisions": list, "weak_criteria": list, "contradictions": list}


def reply_problem(role, value):
    if value is None:
        return f"no JSON object with keys {sorted(REPLY[role])}"
    for key, kind in REPLY[role].items():
        if not isinstance(value[key], kind):
            return f"{key} has the wrong type"
    for item in value.get("decisions", []) + ([value["question"]] if value.get("question") else []):
        if not isinstance(item, dict) or not str(item.get("question", "")).strip() or not item.get("category"):
            return "each decision needs category and question"
        # Only a blocked worker reports its environment; it is not a decision about the product.
        if item["category"] not in CRITICAL | {"normal"} | ({"environment"} if item is value.get("question") else set()):
            return f"unknown decision category {item['category']!r}"
        if role == "plan" and item["category"] in CRITICAL:
            options = item.get("options")
            if not isinstance(options, list) or len(options) < 2 or not all(isinstance(o, str) and o.strip() for o in options):
                return "each user decision in a plan needs at least two concrete options"
            if not str(item.get("recommendation") or "").strip():
                return "each user decision in a plan needs a recommendation"
    if role == "impl" and value["status"] not in ("done", "blocked"):
        return "status must be done or blocked"
    if role == "impl" and value["status"] == "blocked" and not value["question"]:
        return "blocked needs a question"
    if role in ("review", "goal"):
        if value["verdict"] not in ("PASS", "FAIL"):
            return "verdict must be PASS or FAIL"
        if any(not isinstance(item, dict) or item.get("status") not in ("pass", "fail", "unverified", "environment")
               for item in value["criteria"]):
            return "each criterion needs id and status pass, fail, unverified or environment"
        if any(item["status"] == "pass" and not str(item.get("evidence") or "").strip() for item in value["criteria"]):
            return "each criterion with status pass needs evidence: the command and the result you observed"
        if any(item["status"] == "environment" and not str(item.get("evidence") or "").strip()
               for item in value["criteria"]):
            return "each criterion with status environment needs evidence: what is missing and the error"
        if any(not isinstance(item, dict) or not str(item.get("scenario", "")).strip() for item in value["blocking"]):
            return "each blocking finding needs a scenario"
        if value["verdict"] == "FAIL" and not value["blocking"] \
                and all(item["status"] == "pass" for item in value["criteria"]):
            return "FAIL needs a blocking finding or a criterion that does not pass"
    return None


# ---------------------------------------------------------------- runner

class Runner:
    def __init__(self, store, goal):
        self.store, self.goal, self.folder = store, goal, store.dir(goal)
        self.contract, self.state = store.load(goal)
        self.specs = {item["key"]: item for item in self.contract["issues"]}
        self.moved = False

    # -- storage and messages

    def save(self):
        write_json(self.folder / "state.json", self.state)

    def event(self, kind, issue=None, **fields):
        self.store.event(self.goal, kind=kind, issue=issue, **fields)

    def move(self, key, phase, **fields):
        item = self.state["issues"][key]
        self.event("phase", key, frm=item["phase"], to=phase)
        item.update(phase=phase, errors=0, **fields)
        self.moved = True
        self.save()

    def notify(self, ident, text):
        if ident in self.state["notified"]:
            return
        self.state["outbox"].append({"id": ident, "text": clip(text, 600)})
        self.state["notified"].append(ident)
        self.event("notify", id=ident)
        self.save()

    def flush(self):
        lead = self.state.get("lead")
        while lead and self.state["outbox"]:
            message = self.state["outbox"][0]
            prompt = (f"[goalctl] {self.goal}: {message['text']}\nThis is a runner event, not a user message. "
                      f"Follow the run-goal skill's event section; read details with `goalctl.py status {self.goal}`.")
            # Queued delivery needs an agent sender; a person's send would interrupt a running turn.
            if run(["paseo", "send", lead, "--no-wait", "--behavior", "queue", "--prompt", prompt],
                   env=paseo_env(lead), check=False).returncode:
                return
            self.state["outbox"].pop(0)
            self.save()

    def ask(self, key, kind, text, resume, category="normal", options=(), recommendation="", grant=None):
        ident = f"Q{len(self.state['questions']) + 1}"
        self.state["questions"].append({"id": ident, "issue": key, "kind": kind, "category": category, "text": text,
                                        "options": list(options), "recommendation": recommendation,
                                        "resume": resume, "grant": grant, "answer": None})
        self.event("question", key, id=ident, category=category)
        if key and self.state["issues"][key]["phase"] != "question":
            self.move(key, "question", reason=clip(text, 300))
        self.notify(ident, f"{ident}{f' on {key}' if key else ''} needs the user ({kind}, {category}): {text}")

    def stop(self, key, reason):
        self.move(key, "stopped", reason=clip(reason, 400))
        self.notify(f"stop-{key}-{len(self.state['notified'])}", f"{key} stopped: {reason}")

    # -- inbox: answers and amendments written by other processes

    def inbox(self):
        for path in sorted((self.folder / "inbox").glob("*.json")):
            value = read_json(path)
            try:
                kind = value["type"]
                if kind == "answer":
                    self.apply_answer(value)
                elif kind == "profiles":
                    self.apply_profiles(value["profiles"])
                else:
                    self.apply_amendment(value["contract"])
            except GoalError as exc:
                label = "profile update" if value.get("type") == "profiles" else "contract amendment"
                self.notify(f"rejected-{path.stem}", f"a {label} was rejected: {exc}")
            self.save()
            path.unlink()

    def apply_profiles(self, raw_profiles):
        need(isinstance(raw_profiles, dict) and set(raw_profiles) == set(PROFILE_ROLES),
             f"profiles must define {sorted(PROFILE_ROLES)}")
        updated = {role: normalize_profile(raw_profiles[role], role) for role in PROFILE_ROLES}
        previous = self.state["profiles"]
        changed = [role for role in PROFILE_ROLES if updated[role] != previous.get(role)]
        if not changed:
            return
        self.state["profiles"] = updated
        if "worker" in changed:
            for item in self.state["issues"].values():
                turn = item.get("turn")
                if turn and turn["role"] == "impl" and turn["sent"]:
                    turn.setdefault("profile", previous.get("worker"))
                else:
                    if turn and turn["role"] == "impl":
                        item["turn"] = None
                    item["impl"] = None
                    item["impl_profile"] = None
        for item in self.state["issues"].values():
            if item["phase"] not in TERMINAL | {"question"}:
                item["errors"], item["retry_at"] = 0, None
        check = self.state.get("check")
        if check and not check.get("result"):
            check["errors"], check["retry_at"] = 0, None
        self.event("profiles", changed=changed, profiles={role: format_profile(updated[role]) for role in changed})
        self.moved = True

    def apply_answer(self, value):
        question = next((item for item in self.state["questions"] if item["id"] == value["id"]), None)
        if question is None or question["answer"] is not None:
            return
        question["answer"] = value["text"]
        self.event("answer", question["issue"], id=value["id"])
        key = question["issue"]
        if key is None:
            if value["allow"]:
                still = [entry for entry in self.state["questions"] if entry["issue"] is None and not entry["answer"]]
                self.state["halted"] = clip(still[0]["text"], 300) if still else None
                return
            for other, item in self.state["issues"].items():
                if item["phase"] not in TERMINAL | {"verify"}:
                    self.drop_agent(item)
                    self.stop(other, f"declined: {question['text']}")
            return
        if self.state["issues"][key]["phase"] != "question":
            return
        if question["kind"] == "gate" and not value["allow"]:
            self.stop(key, f"declined: {question['text']}")
            return
        item = self.state["issues"][key]
        if question["grant"] == "merge":
            item["merge_approved"] = item["sha"]
        if question["kind"] == "decision":
            item["notes"].append(f"User answer to {question['id']} ({question['text']}): {value['text']}")
        if any(entry["issue"] == key and entry["answer"] is None for entry in self.state["questions"]):
            return
        item["turn"] = None
        self.move(key, question["resume"], reason=None)

    def drop_agent(self, item):
        """End a running turn so that a later turn never becomes a second writer."""
        turn = item["turn"]
        if turn and turn["agent"]:
            run(["paseo", "archive", turn["agent"], "--force"], env=paseo_env())
            if item.get("impl") == turn["agent"]:
                item["impl"] = None
                item["impl_profile"] = None
        item["turn"] = None

    def apply_amendment(self, contract):
        removed = set(self.state["issues"]) - {item["key"] for item in contract["issues"]}
        need(all(self.state["issues"][key]["phase"] in ("waiting", "stopped") for key in removed),
             "only issues that have not started can be removed")
        for spec_item in contract["issues"]:
            item = self.state["issues"].get(spec_item["key"])
            need(not item or item["phase"] not in ("merged", "verify")
                 or canonical(self.specs[spec_item["key"]]) == canonical(spec_item),
                 f"{spec_item['key']} is merged; its contract cannot change")
        for spec_item in contract["issues"]:
            key = spec_item["key"]
            item = self.state["issues"].get(key)
            old = self.specs.get(key)
            if item is None:
                self.state["issues"][key] = new_issue_state()
            elif item["phase"] in ("merged", "verify"):
                continue
            elif canonical(old) != canonical(spec_item) or item["phase"] == "stopped":
                self.drop_agent(item)
                self.event("phase", key, frm=item["phase"], to="waiting")
                item.update(phase="waiting", plan=None, mode="implement", repairs=0, replans=0, consults=0, syncs=0,
                            findings=[], criteria={}, reviewed_sha=None, passed_sha=None,
                            merge_approved=None, reason=None, errors=0, retry_at=None,
                            notes=["The user approved an amended contract for this issue."])
                for question in self.state["questions"]:
                    if question["issue"] == key and question["answer"] is None:
                        question["answer"] = "superseded by an approved contract amendment"
        for key in removed:
            del self.state["issues"][key]
        if self.state.get("check"):
            self.drop_agent(self.state["check"])
            self.state["check"] = new_check_state(self.state["check"])
        self.state["notified"] = [ident for ident in self.state["notified"] if not ident.startswith("done-")]
        self.contract = contract
        self.specs = {item["key"]: item for item in contract["issues"]}
        self.state["contract_digest"] = digest(contract)
        write_json(self.folder / "contract.json", contract)
        self.event("amended", digest=self.state["contract_digest"])

    # -- loop

    def tick(self):
        self.inbox()
        if digest(read_json(self.folder / "contract.json")) != self.state["contract_digest"]:
            raise GoalError("contract.json no longer matches the approved digest")
        for key in self.state["issues"]:
            item = self.state["issues"][key]
            if item.get("retry_at") and time.time() < item["retry_at"]:
                continue
            phase = item["phase"]
            if phase in TERMINAL or phase == "question":
                continue
            try:
                getattr(self, f"on_{phase}")(key, item, self.specs[key])
                item["errors"], item["retry_at"] = 0, None
            except GoalError as exc:
                self.ask(key, "gate", f"{exc}. Allow a retry of {phase} after fixing it?", phase)
            except Exception as exc:  # external or unexpected: keep state, back off, tell the lead once
                item["errors"] += 1
                item["retry_at"] = time.time() + min(300, POLL_SECONDS * 2 ** min(item["errors"], 5))
                self.event("error", key, phase=phase, error=clip(f"{type(exc).__name__}: {exc}", 400))
                if item["errors"] == 8:
                    self.notify(f"error-{key}-{phase}-{item['sha']}", f"{key} keeps failing in {phase}: {exc}")
            self.save()
        self.block_dependents()
        self.flush()
        return self.in_flight()

    def block_dependents(self):
        for key, item in self.state["issues"].items():
            if item["phase"] == "waiting":
                failed = [dep for dep in self.specs[key].get("depends_on", [])
                          if self.state["issues"][dep]["phase"] == "stopped"]
                if failed:
                    self.stop(key, f"prerequisite {', '.join(failed)} stopped")

    def in_flight(self):
        phases = {item["phase"] for item in self.state["issues"].values()}
        if phases <= TERMINAL:
            progress = self.goal_check()
            if progress != "done":
                self.state["phase"] = "running"
                self.save()
                return progress == "running"
            if self.state["phase"] != "done":
                self.state["phase"] = "done"
                counts = [item["phase"] for item in self.state["issues"].values()]
                result = self.state["check"]["result"]
                self.notify(f"done-{self.state['contract_digest'][-8:]}",
                            f"finished: {counts.count('merged')} merged, {counts.count('stopped')} stopped, "
                            f"goal check: {result}. Report to the user; "
                            + ("deployment needs their approval." if result in ("pass", "not needed")
                               else "the goal is not proven, so do not offer deployment."))
                self.flush()
            return False
        self.state["phase"] = "running"
        return self.progressing(phases)

    def progressing(self, phases):
        """Unfinished issues can move on without an answer."""
        if phases & ACTIVE and not (self.state["halted"] and phases & ACTIVE <= {"merge"}):
            return True
        return any(self.startable(key) for key, item in self.state["issues"].items() if item["phase"] == "waiting")

    def has_work(self):
        """A runner would do something now. Reads only, so `status` can ask while no runner is alive."""
        if list((self.folder / "inbox").glob("*.json")):
            return True
        phases = {item["phase"] for item in self.state["issues"].values()}
        if not phases <= TERMINAL:
            return self.progressing(phases)
        return self.state["phase"] != "done" and not (self.state["halted"] and any(
            entry["issue"] is None and entry["answer"] is None for entry in self.state["questions"]))

    def goal_check(self):
        """Judge the combined result on the final base. 'running', 'paused' until an answer, or 'done'."""
        check = self.state["check"] = self.state.get("check") or new_check_state()
        stopped = [key for key, item in self.state["issues"].items() if item["phase"] == "stopped"]
        if check["result"]:
            return "done"
        if not self.contract.get("acceptance"):
            check["result"] = "not needed"
        elif stopped:
            check["result"] = f"not run: {', '.join(stopped)} stopped"
        elif self.state["halted"]:
            if any(entry["issue"] is None and entry["answer"] is None for entry in self.state["questions"]):
                return "paused"
            check["result"] = "not run: declined by the user"
        elif check["retry_at"] and time.time() < check["retry_at"]:
            return "running"
        else:
            try:
                self.run_goal_check(check)
                check["errors"], check["retry_at"] = 0, None
            except GoalError as exc:
                check.update(result="unverified", findings=[str(exc)])
            except Exception as exc:
                check["errors"] += 1
                check["retry_at"] = time.time() + min(300, POLL_SECONDS * 2 ** min(check["errors"], 5))
                self.event("error", "goal", error=clip(f"{type(exc).__name__}: {exc}", 400))
                if check["errors"] == 8:
                    self.notify(f"error-goal-{check['sha']}", f"the goal check keeps failing: {exc}")
        if not check["result"]:
            return "running"
        check["turn"] = None
        if check["sha"]:
            run(["git", "worktree", "remove", "--force", self.checkout(f"goal-{self.goal}", check["sha"])],
                cwd=self.store.root, check=False)
        self.event("goal_check", sha=check["sha"], result=check["result"])
        self.save()
        return "done"

    def run_goal_check(self, check):
        base = self.contract["base"]
        merged = {key: item for key, item in self.state["issues"].items() if item["phase"] == "merged"}
        if not check["sha"]:
            run(["git", "fetch", "-q", "origin", base], cwd=self.store.root)
            sha = out(["git", "rev-parse", self.base_ref()], cwd=self.store.root)
            for item in merged.values():
                run(["git", "merge-base", "--is-ancestor", item["merge_sha"], sha], cwd=self.store.root)
            check["sha"] = sha
            self.save()
        path = self.checkout(f"goal-{self.goal}", check["sha"])
        answers = [entry for entry in self.state["questions"] if entry["kind"] == "decision" and entry["answer"]]
        tested = any(item["merge_sha"] == check["sha"] and (item.get("base_ci") or "").startswith("pass")
                     for item in merged.values())
        reply = self.turn("goal", "goal", render_brief(
            "goal", repo=self.contract["repo"], cwd=path, base=self.base_ref(), sha=check["sha"],
            outcome=self.contract["outcome"], acceptance=acceptance_text(self.contract),
            decisions=decisions_text(self.contract, answers), ci=ci_text(self.contract["policy"]) if tested else "none",
            merged=bullets(f"PR #{item['pr']}: {self.specs[key]['title']}" for key, item in merged.items())), path)
        if reply is None:
            return
        need(same_sha(reply["sha"], check["sha"]), f"the goal check covered {reply['sha']}, not {check['sha']}")
        got = {entry.get("id"): entry["status"] for entry in reply["criteria"]}
        check["criteria"] = {entry["id"]: got.get(entry["id"], "unverified") for entry in self.contract["acceptance"]}
        check["findings"] = [f"{entry.get('path', '')}:{entry.get('line', '')} {entry['scenario']}"
                             for entry in reply["blocking"]]
        check["findings"] += [f"{entry['id']} is {entry['status']}: {entry.get('evidence', '')}"
                              for entry in reply["criteria"] if entry["status"] != "pass" and entry.get("id")]
        statuses = set(check["criteria"].values())
        check.update(result="pass" if reply["verdict"] == "PASS" and statuses == {"pass"}
                     and not check["findings"] else
                     "fail" if reply["blocking"] or "fail" in statuses else "unverified")

    def checkout(self, name, sha):
        """A throwaway detached worktree."""
        path = self.store.root / ".worktrees" / f"{name}-{sha[:12]}"
        if not path.exists():
            run(["git", "worktree", "prune"], cwd=self.store.root)
            run(["git", "worktree", "add", "-q", "--detach", path, sha], cwd=self.store.root)
        return path

    # -- scheduling

    def touches(self, key):
        plan = self.state["issues"][key]["plan"]
        return sorted({*self.specs[key]["touches"], *(plan["files"] if plan else [])})

    def overlapping(self, key, phases):
        return [other for other, item in self.state["issues"].items()
                if other != key and item["phase"] in phases and any(
                    taskctl.touch_overlaps(left, right) for left in self.touches(key) for right in self.touches(other))]

    def busy(self, item):
        """Holds a worktree with work in it, including while it waits for the user."""
        return item["phase"] in ACTIVE or (item["phase"] == "question" and item["worktree"])

    def startable(self, key):
        issues = self.state["issues"]
        return not self.state["halted"] and all(issues[dep]["phase"] == "merged" for dep in self.specs[key].get("depends_on", [])) \
            and sum(item["phase"] in ACTIVE for item in issues.values()) < MAX_PARALLEL \
            and not [other for other in self.overlapping(key, ACTIVE | {"question"}) if self.busy(issues[other])]

    def on_waiting(self, key, item, issue):
        if self.startable(key):
            self.move(key, "setup")

    # -- setup

    def marker(self, key):
        return f"<!-- goalctl:{self.goal}:{key} -->"

    def gh(self, *args, stdin=None):
        return out(["gh", *args], cwd=self.store.root, stdin=stdin)

    def gh_json(self, *args):
        return parse_json(self.gh(*args), f"gh {args[0]}")

    def issue_body(self, key, issue):
        deps = [f"#{self.state['issues'][dep]['number']}" for dep in issue.get("depends_on", [])]
        return (f"## Summary\n{issue['summary']}\n\n## Goal\n{self.contract['outcome']}\n\n"
                f"## Acceptance Criteria\n{acceptance_text(issue)}\n\n"
                f"## Decisions\n{decisions_text(self.contract)}\n\n"
                f"## Out of Scope\n{bullets(issue.get('out_of_scope', []))}\n\n"
                f"## Dependencies\n- Depends on: {', '.join(deps) or 'none'}\n\n{self.marker(key)}\n")

    def on_setup(self, key, item, issue):
        repo = self.contract["repo"]
        if not item["number"]:
            if issue.get("number"):
                found = self.gh_json("issue", "view", issue["number"], "--repo", repo, "--json", "number,state")
                need(found["state"] == "OPEN", f"issue #{issue['number']} is not open")
                item["number"] = found["number"]
            else:
                listing = self.gh_json("issue", "list", "--repo", repo, "--state", "all", "--limit", "500",
                                       "--json", "number,body")
                match = [entry["number"] for entry in listing if self.marker(key) in (entry["body"] or "")]
                if match:
                    item["number"] = min(match)
                else:
                    url = self.gh("issue", "create", "--repo", repo, "--title", issue["title"], "--body-file", "-",
                                  stdin=self.issue_body(key, issue))
                    item["number"] = int(url.rstrip("/").rsplit("/", 1)[1])
            self.event("issue", key, number=item["number"])
            self.save()
        entry = self.task("workspace", "get", "--issue", item["number"], "--base", self.contract["base"])
        self.task("workspace", "claim", "--issue", item["number"], "--owner", f"goal:{self.goal}")
        self.task("workspace", "state", "--issue", item["number"], "--set", "running")
        item.update(worktree=entry["worktree"], branch=entry["branch"])
        self.fresh_start(key, item)
        self.move(key, "plan")

    def task(self, *args):
        result = run(["python3", TASKCTL, *args], cwd=self.store.root, check=False)
        need(result.returncode == 0, clip(result.stderr, 300))
        return json.loads(result.stdout)

    def git(self, item, *args, check=True):
        return out(["git", *args], cwd=item["worktree"], check=check)

    def head(self, item):
        return self.git(item, "rev-parse", "HEAD")

    def base_ref(self):
        return f"origin/{self.contract['base']}"

    def fetch(self, item):
        self.git(item, "fetch", "-q", "origin", self.contract["base"])

    def merge_base(self, item, head="HEAD"):
        return self.git(item, "merge-base", self.base_ref(), head)

    def changed(self, item, left, right):
        """{path: (status, removed lines)}. A rename counts as a deletion and an addition."""
        span = f"{left}..{right}"
        status = self.git(item, "diff", "--no-renames", "--name-status", "-z", span).split("\0")
        counts = self.git(item, "diff", "--no-renames", "--numstat", "-z", span).split("\0")
        removed = {path: count for _, count, path in (line.split("\t", 2) for line in counts if line)}
        return {path: (kind, removed.get(path, "0")) for kind, path in zip(status[::2], status[1::2])}

    def risks(self, item, issue, base, sha):
        """Checks the reviewer must pass because of what the diff touches, whatever the agents reported."""
        files = self.changed(item, base, sha)
        tests = [path for path in files if TEST_PATH.search(path)]
        weakened = [path for path in tests if files[path][0] != "A" and files[path][1] != "0"]
        for path in tests:
            if path not in weakened and any(
                    line.startswith("+") and TEST_OFF.search(line) for line in
                    self.git(item, "diff", "--no-renames", "-U0", f"{base}..{sha}", "--",
                             f":(literal){path}").splitlines()):
                weakened.append(path)
        found = {
            "RISK-CI": ([path for path in files if sensitive(path) is CI_PATH],
                        "No check is removed, skipped or made easier to pass, and no new deployment or secret use is "
                        "added, unless a decision says so."),
            "RISK-DATA": ([path for path in files if sensitive(path) is DATA_PATH],
                          "Existing data survives the change, it works with the code that runs before and after it, "
                          "and there is a way back. Run it on existing rows when that is possible here."),
            "RISK-GUARD": ([path for path in files if guarded(path)],
                           "Access control, secrets and payment behavior change only as the criteria and decisions "
                           "say. Test a refused case."),
            "RISK-TESTS": (sorted(weakened),
                           "No test was deleted, skipped or weakened to make this change pass. Each lost assertion "
                           "is replaced or is wrong under the criteria."),
            "RISK-SCOPE": ([path for path in files if not any(covered(touch, path) for touch in issue["touches"])],
                           "The contract did not expect these paths. Each change is needed for a criterion."),
        }
        return {ident: {"paths": paths, "text": text} for ident, (paths, text) in found.items() if paths}

    def fresh_start(self, key, item):
        """An issue without commits always starts from the latest base."""
        self.fetch(item)
        need(not self.git(item, "status", "--porcelain"), f"{key} worktree has uncommitted changes")
        if self.head(item) == self.merge_base(item):
            self.git(item, "merge", "-q", "--ff-only", self.base_ref())
        item["sha"] = self.head(item)

    # -- agent turns

    def turn(self, key, role, prompt, cwd, agent=None):
        """Start or poll one agent turn. Returns its validated reply, or None while it runs."""
        item = self.state["check"] if key == "goal" else self.state["issues"][key]
        turn = item["turn"]
        if not turn or turn["role"] != role:
            count = item["counts"].get(role, 0) + 1
            item["counts"][role] = count
            turn = item["turn"] = {"role": role, "name": f"{role}-{count}", "agent": agent, "nudges": 0,
                                   "at": time.time(), "sent": False}
            self.save()
        marker = f"[goalctl {self.goal}/{key}/{turn['name']}/{turn['nudges']}]"
        labels = {"goal": self.goal, "goal-issue": key, "goal-turn": turn["name"]}
        profile = self.state["profiles"][ROLES[role]]
        if not turn["sent"]:
            text = f"{marker}\n{prompt}"
            need(len(text.encode()) < 120000, "the brief is too large for one prompt")
            if turn["agent"] and paseo_json("inspect", turn["agent"]).get("Archived"):
                turn["agent"] = None
            if turn["agent"] is None:
                turn["agent"] = agent_find(labels) or agent_start(
                    profile, cwd, f"{key} #{item.get('number') or '-'} {turn['name']}", labels,
                    worker_env(self.folder), text)
                turn["profile"] = dict(profile)
            elif not agent_reply(agent_log(turn["agent"]), marker)[0]:
                out(["paseo", "send", turn["agent"], "--no-wait", "--prompt", text], env=paseo_env())
                turn.setdefault("profile", dict(item.get("impl_profile") or profile))
            turn["sent"] = True
            self.event("turn", key, turn=turn["name"], agent=turn["agent"],
                       profile=format_profile(turn.get("profile") or profile))
            self.save()
            return None
        info = paseo_json("inspect", turn["agent"])
        if info.get("PendingPermissions"):
            self.notify(f"permit-{key}-{turn['name']}-{turn['nudges']}",
                        f"{key} {turn['name']} (agent {turn['agent']}) waits for a permission decision in Paseo.")
            return None
        if info["Status"] not in ("idle", "error", "closed"):
            if time.time() - turn["at"] > TURN_ALERT_SECONDS:
                self.notify(f"slow-{key}-{turn['name']}",
                            f"{key} {turn['name']} has run for over {TURN_ALERT_SECONDS // 60} minutes.")
            return None
        delivered, text = agent_reply(agent_log(turn["agent"]), marker)
        if not delivered and time.time() - turn["at"] < 120:
            return None
        value = last_object(text or "", set(REPLY[role]))
        problem = reply_problem(role, value)
        if problem is None:
            self.event("reply", key, turn=turn["name"], seconds=int(time.time() - turn["at"]))
            write_json(self.folder / "replies" / f"{key}-{turn['name']}.json", value)
            return value
        if turn["nudges"] >= MAX_NUDGES:
            item["turn"] = None
            raise GoalError(f"{turn['name']} gave no usable result ({info['Status']}: {problem})")
        turn["nudges"] += 1
        nudge = f"[goalctl {self.goal}/{key}/{turn['name']}/{turn['nudges']}]"
        out(["paseo", "send", turn["agent"], "--no-wait", "--prompt",
             f"{nudge}\nYour result was not usable: {problem}. Finish the assigned work if it is incomplete, then "
             "reply with exactly one JSON object in the format from the brief."], env=paseo_env())
        turn["at"] = time.time()
        self.event("nudge", key, turn=turn["name"], problem=problem)
        self.save()
        return None

    def decisions(self, key, item, reply, resume):
        """Log ordinary decisions; stop the issue for critical ones. True when it must wait."""
        critical = [entry for entry in reply["decisions"] if entry["category"] in CRITICAL]
        if not critical:
            item["decisions"] += [entry for entry in reply["decisions"] if entry["category"] == "normal"]
            return False
        for entry in critical:
            reason = str(entry.get("reason") or "").strip()
            text = f"{entry['question']} (Why: {reason})" if reason else entry["question"]
            self.ask(key, "decision", text, resume, entry["category"],
                     [str(option) for option in entry.get("options", [])],
                     str(entry.get("recommendation") or ""))
        return True

    def context(self, key, item, issue):
        answers = [{"id": entry["id"], "text": entry["text"], "answer": entry["answer"]}
                   for entry in self.state["questions"]
                   if entry["issue"] == key and entry["kind"] == "decision" and entry["answer"]]
        return {"repo": self.contract["repo"], "key": key, "number": item["number"], "title": issue["title"],
                "summary": issue["summary"], "outcome": self.contract["outcome"], "cwd": item["worktree"],
                "branch": item["branch"], "sha": item["sha"], "base": self.base_ref(),
                "acceptance": acceptance_text(issue), "decisions": decisions_text(self.contract, answers),
                "out_of_scope": bullets(issue.get("out_of_scope", [])),
                "evidence": bullets(self.contract["evidence"]), "notes": bullets(item["notes"]),
                "ci": ci_text(self.contract["policy"])}

    # -- plan

    def on_plan(self, key, item, issue):
        if not item["turn"]:
            self.fresh_start(key, item)
        reply = self.turn(key, "plan", render_brief("plan", **self.context(key, item, issue),
                                                    findings=self.findings_text(item["findings"])), item["worktree"])
        if reply is None:
            return
        need(self.head(item) == item["sha"] and not self.git(item, "status", "--porcelain"),
             "the planner changed the worktree")
        if reply["contradictions"]:
            self.ask(key, "decision", "The plan contradicts the contract: " + "; ".join(map(str, reply["contradictions"])),
                     "plan", "contract_change")
            return
        if self.decisions(key, item, reply, "plan"):
            return
        item.update(plan=reply, turn=None, mode="implement")
        others = [other for other in self.overlapping(key, (ACTIVE | {"question"}) - {"setup", "plan"})
                  if self.busy(self.state["issues"][other])]
        if others and self.head(item) == self.merge_base(item):
            # Same files as running work: wait and plan again from the merged base.
            self.event("held", key, behind=others)
            self.move(key, "waiting")
            return
        self.move(key, "implement")

    def findings_text(self, findings):
        return bullets(f"{entry['id']}: {entry['text']}" for entry in findings)

    # -- implement and repair

    def on_implement(self, key, item, issue):
        plan = item["plan"]
        values = {**self.context(key, item, issue), "findings": self.findings_text(item["findings"]),
                  "plan": json.dumps({name: plan[name] for name in ("summary", "files", "steps", "verify")},
                                     indent=1, ensure_ascii=False)}
        worker = item["impl"] if item.get("impl_profile") in (None, self.state["profiles"]["worker"]) else None
        brief = "repair" if item["mode"] == "repair" and worker else "implement"
        reply = self.turn(key, "impl", render_brief(brief, **values), item["worktree"], worker)
        if reply is None:
            return
        item["impl"] = item["turn"]["agent"]
        item["impl_profile"] = item["turn"].get("profile") or dict(self.state["profiles"]["worker"])
        head = self.head(item)
        wrong = None
        if Path(reply["cwd"]).resolve() != Path(item["worktree"]).resolve():
            wrong = f"worked in {reply['cwd']}"
        elif not same_sha(reply["start_sha"], item["sha"]):
            wrong = f"started at {reply['start_sha']}, assigned {item['sha']}"
        elif self.git(item, "rev-parse", "--abbrev-ref", "HEAD") != item["branch"]:
            wrong = "left the assigned branch"
        if wrong:
            raise GoalError(f"implementation {wrong}")
        if reply["status"] == "blocked":
            question = reply["question"]
            item.update(turn=None, sha=head)
            if question["category"] == "environment":
                raise GoalError(f"The worker cannot go on in its environment, not because of the code: "
                                f"{question['question']}")
            if question["category"] in CRITICAL:
                self.decisions(key, item, {"decisions": [question]}, "implement")
            elif item["consults"] < 2:
                item["consults"] += 1
                item["notes"].append(f"The implementer is blocked and asks the planner: {question['question']}")
                self.move(key, "plan")
            else:
                self.ask(key, "decision", question["question"], "implement", "normal", question.get("options", []))
            return
        need(same_sha(reply["head_sha"], head), f"reported {reply['head_sha']}, worktree is at {head}")
        need(not self.git(item, "status", "--porcelain"), "implementation left uncommitted changes")
        # Commits from before a pause count, so compare with the base and not with the start of this turn.
        need(head != self.merge_base(item) or item["pr"], "implementation made no commit")
        if self.decisions(key, item, reply, "implement"):
            item["sha"] = head
            return
        item.update(sha=head, report={name: reply[name] for name in ("summary", "tests", "real_check")},
                    findings=[], turn=None, notes=[])
        self.move(key, "publish")

    def repair(self, key, item, findings, counted=True):
        item["findings"] = findings
        if not counted or (item["replans"] == 0 and item["repairs"] < REPAIRS_BEFORE_REPLAN):
            item["repairs"] += counted
            item["mode"] = "repair"
            self.move(key, "implement", turn=None)
        elif item["replans"] == 0:
            item.update(replans=1, criteria={}, reviewed_sha=None, passed_sha=None)
            item["notes"].append("Earlier repairs failed. Find the shared cause and replace the approach if needed.")
            self.move(key, "plan", turn=None)
        else:
            self.stop(key, "still failing after two repairs and one new plan: "
                      + "; ".join(entry["text"] for entry in findings))

    # -- publish and CI

    def on_publish(self, key, item, issue):
        repo, branch = self.contract["repo"], item["branch"]
        self.git(item, "push", "-q", "-u", "origin", f"HEAD:refs/heads/{branch}")
        found = self.gh_json("pr", "list", "--repo", repo, "--head", branch, "--state", "all",
                             "--json", "number,state,baseRefName,body")
        mine = [entry for entry in found if self.marker(key) in (entry["body"] or "") and entry["state"] != "CLOSED"]
        need(mine or not [entry for entry in found if entry["state"] == "OPEN"],
             f"another open PR already uses branch {branch}")
        if mine:
            need(mine[0]["baseRefName"] == self.contract["base"], f"PR #{mine[0]['number']} has another base")
            item["pr"] = mine[0]["number"]
        else:
            report = item["report"]
            body = (f"## Summary\n{report['summary']}\n\nCloses #{item['number']}\n\n"
                    f"## Acceptance Criteria\n{acceptance_text(issue)}\n\n"
                    f"## Verification\n{bullets(report['tests'])}\n- Real behavior: {report['real_check']}\n\n"
                    f"{self.marker(key)}\n")
            url = self.gh("pr", "create", "--repo", repo, "--head", branch, "--base", self.contract["base"],
                          "--title", issue["title"], "--body-file", "-", stdin=body)
            item["pr"] = int(url.rstrip("/").rsplit("/", 1)[1])
            self.event("pr", key, number=item["pr"])
        # The first push runs review and CI together; post-review repairs and base syncs go straight to CI.
        self.move(key, "ci" if item["reviewed_sha"] else "review", pushed_at=time.time())

    def pr_view(self, item):
        return self.gh_json("pr", "view", item["pr"], "--repo", self.contract["repo"], "--json",
                            "state,headRefOid,baseRefName,mergeable,mergeCommit,statusCheckRollup")

    def ci_result(self, item, view):
        """check_result for the checks on the PR head."""
        checks = []
        for entry in view["statusCheckRollup"] or []:
            done = entry.get("status", "COMPLETED") == "COMPLETED"
            value = (entry.get("conclusion") or entry.get("state") or "PENDING") if done else "PENDING"
            checks.append((entry.get("name") or entry.get("context"), value, entry.get("detailsUrl") or ""))
        if not checks and time.time() - (item["pushed_at"] or 0) < NO_CHECKS_GRACE:
            return "wait", []
        return check_result(checks, self.contract["policy"]["required_checks"])

    def pushed_view(self, key, item):
        """The open PR at the pushed commit, or None while GitHub catches up or the branch takes the base."""
        view = self.pr_view(item)
        need(view["state"] == "OPEN", f"PR #{item['pr']} is {view['state']} before the merge")
        if view["headRefOid"] != item["sha"]:
            need(time.time() - item["pushed_at"] < 600, f"PR #{item['pr']} head is not the verified commit")
            return None
        if view["mergeable"] == "CONFLICTING":
            self.sync_base(key, item)
            return None
        return view

    def ci_findings(self, checks):
        return [{"id": f"CI-{index}", "text": f"CI check {name} failed. {self.ci_log(url)}", "criterion": None}
                for index, (name, url) in enumerate(checks, 1)]

    def on_ci(self, key, item, issue):
        view = self.pushed_view(key, item)
        if view is None:
            return
        result, checks = self.ci_result(item, view)
        if result == "fail":
            self.repair(key, item, self.ci_findings(checks))
        elif result == "infra":
            raise GoalError(f"CI did not finish normally: {', '.join(name for name, _ in checks)}. "
                            "Rerun it on GitHub")
        elif result == "pass":
            self.move(key, "merge" if item["reviewed_sha"] else "review")
        elif time.time() - item["pushed_at"] > 3600:
            self.notify(f"ci-{key}-{item['sha']}", f"{key} has waited over 60 minutes for checks: "
                        + ", ".join(name for name, _ in checks))

    def ci_log(self, url):
        match = re.search(r"/actions/runs/(\d+)(?:/job/(\d+))?", url)
        if not match:
            return ""
        args = ["gh", "run", "view", match[1], "--repo", self.contract["repo"], "--log-failed"]
        if match[2]:
            args += ["--job", match[2]]
        log = run(args, cwd=self.store.root, check=False).stdout
        return "Log tail:\n" + log[-5000:] if log else ""

    def sync_base(self, key, item):
        """Bring the latest base into the branch. Its result needs CI again."""
        item["syncs"] += 1
        need(item["syncs"] <= MAX_SYNCS, f"{key} needed the base branch more than {MAX_SYNCS} times")
        self.fetch(item)
        if run(["git", "merge", "--no-edit", "-q", self.base_ref()], cwd=item["worktree"], check=False).returncode:
            run(["git", "merge", "--abort"], cwd=item["worktree"], check=False)
            self.event("conflict", key)
            self.repair(key, item, [{"id": "BASE-1", "criterion": None, "text":
                                     f"Merge {self.base_ref()} (already fetched) and resolve the conflicts. "
                                     "Keep both sides' behavior."}], counted=False)
            return
        item.update(sha=self.head(item))
        self.event("synced", key, sha=item["sha"])
        self.move(key, "publish")

    # -- review

    def on_review(self, key, item, issue):
        if not item["turn"] and self.pushed_view(key, item) is None:
            return
        path = self.checkout(f"review-{self.goal}-{key}", item["sha"])
        self.fetch(item)
        base = self.merge_base(item, item["sha"])
        risks = self.risks(item, issue, base, item["sha"])
        values = {**self.context(key, item, issue), "cwd": path, "merge_base": base,
                  "range": f"{base}..{item['sha']}", "risks": risk_text(risks)}
        reply = self.turn(key, "review", render_brief("review", **values), path)
        if reply is None:
            return
        if not same_sha(reply["sha"], item["sha"]):
            raise GoalError(f"review covered {reply['sha']}, PR head is {item['sha']}")
        view = self.pr_view(item)  # before the reply is consumed, so that a network error repeats nothing
        wanted = {entry["id"] for entry in issue["acceptance"]} | set(risks)
        got = {entry.get("id"): entry["status"] for entry in reply["criteria"]}
        run(["git", "worktree", "remove", "--force", path], cwd=self.store.root, check=False)
        item["turn"] = None
        item["nonblocking"] += [clip(json.dumps(entry, ensure_ascii=False), 400) for entry in reply["nonblocking"]]
        if self.decisions(key, item, reply, "review"):
            return
        item["criteria"] = {ident: got.get(ident, "unverified") for ident in wanted}
        claims = [{"id": f"F{index}", "criterion": entry.get("criterion"),
                   "text": f"{entry.get('path', '')}:{entry.get('line', '')} {entry['scenario']}"}
                  for index, entry in enumerate(reply["blocking"], 1)]
        claimed = {entry["criterion"] for entry in claims}
        claims += [{"id": f"{ident}-{status}", "criterion": ident,
                    "text": f"Runner check {ident} is {status}: {risks[ident]['text']} Paths: "
                            + ", ".join(risks[ident]["paths"][:40]) if ident in risks
                    else f"Acceptance {ident} is {status}; make its check pass and reproducible."}
                   for ident, status in item["criteria"].items()
                   if status not in ("pass", "environment") and ident not in claimed]
        missing = [ident for ident, status in item["criteria"].items() if status == "environment"]
        all_pass = all(item["criteria"].get(entry["id"]) == "pass" for entry in issue["acceptance"])
        passed = reply["verdict"] == "PASS" and not claims and not missing and all_pass
        self.event("review", key, role="review", sha=item["sha"], passed=passed, claims=len(claims))
        if passed:
            item.update(reviewed_sha=item["sha"], passed_sha=item["sha"])
            self.move(key, "ci")
            return
        if missing and not claims:
            # No code change can fix this; leave reviewed_sha unset so retry runs review again.
            item.update(reviewed_sha=None, passed_sha=None)
            why = "; ".join(f"{entry['id']}: {clip(entry['evidence'], 200)}" for entry in reply["criteria"]
                            if entry.get("id") in missing)
            raise GoalError(f"The review of PR #{item['pr']} found no defect but could not run "
                            f"{', '.join(missing)} in its environment. {why}")
        # Leave reviewed_sha unset when an environment check could not run so it is reviewed after repair.
        item.update(reviewed_sha=None if missing else item["sha"], passed_sha=None)
        # A check that is already red joins this repair; one that still runs is not worth the wait.
        result, checks = self.ci_result(item, view) if view["headRefOid"] == item["sha"] else ("wait", [])
        self.repair(key, item, claims + (self.ci_findings(checks) if result == "fail" else []))

    # -- merge

    def repair_risks(self, item, base, risks):
        """Runner checks that are still unpassed on HEAD or were touched again after the review."""
        reviewed = item["reviewed_sha"]
        if not reviewed or item["sha"] == item["passed_sha"]:
            return {}
        if item["sha"] == reviewed:
            return {ident: entry for ident, entry in risks.items() if item["criteria"].get(ident) != "pass"}
        delta_files = self.changed(item, reviewed, item["sha"])
        old_base = self.merge_base(item, reviewed)
        fresh = set(delta_files) | (set(self.changed(item, old_base, base)) if old_base != base else set())
        found = {}
        for ident, entry in risks.items():
            if item["criteria"].get(ident) != "pass":
                found[ident] = entry
            elif ident == "RISK-TESTS":
                touched = [path for path in entry["paths"] if path in delta_files and (
                    delta_files[path][1] != "0" or delta_files[path][0] == "D" or any(
                        line.startswith("+") and TEST_OFF.search(line) for line in
                        self.git(item, "diff", "--no-renames", "-U0", f"{reviewed}..{item['sha']}", "--",
                                 f":(literal){path}").splitlines()))]
                if touched:
                    found[ident] = {**entry, "paths": touched}
            elif fresh & set(entry["paths"]):
                found[ident] = {**entry, "paths": sorted(fresh & set(entry["paths"]))}
        if old_base == base:
            dropped = sorted(path for path, (kind, _) in delta_files.items()
                             if kind == "D" and TEST_PATH.search(path))
            if dropped:
                paths = sorted(set(found.get("RISK-TESTS", {}).get("paths", [])) | set(dropped))
                found["RISK-TESTS"] = {"paths": paths, "text": "Tests were deleted after the review."}
        return found

    def on_merge(self, key, item, issue):
        if self.state["halted"]:
            return
        if any(other["phase"] == "verify" for other in self.state["issues"].values()):
            return  # the previous merge has not passed its deployment check
        view = self.pr_view(item)
        if view["state"] == "MERGED":
            need(item["reviewed_sha"] and view["headRefOid"] == item["sha"],
                 f"PR #{item['pr']} was merged at an unreviewed commit")
            self.merged(key, item, view)
            return
        need(view["state"] == "OPEN", f"PR #{item['pr']} is {view['state']}")
        need(item["reviewed_sha"] and view["headRefOid"] == item["sha"],
             f"PR #{item['pr']} head changed after review")
        need(view["baseRefName"] == self.contract["base"], f"PR #{item['pr']} base changed")
        if view["mergeable"] == "UNKNOWN":
            return
        self.fetch(item)
        base = self.merge_base(item)
        changed = set(self.git(item, "diff", "--name-only", f"{base}..{self.base_ref()}").splitlines())
        mine = set(self.git(item, "diff", "--name-only", f"{base}..HEAD").splitlines())
        if view["mergeable"] == "CONFLICTING" or changed & mine:
            self.sync_base(key, item)
            return
        result, checks = self.ci_result(item, view)
        if result != "pass":
            need(result == "wait", f"CI is {result} at merge: {', '.join(name for name, _ in checks)}")
            return
        risks = self.risks(item, issue, base, item["sha"])
        item["criteria"] = {ident: status for ident, status in item["criteria"].items()
                            if not ident.startswith("RISK-") or ident in risks}
        policy = self.contract["policy"]
        reasons = self.merge_reasons(item, issue, base, risks) if item.get("merge_approved") != item["sha"] else []
        if reasons:
            lead = (f"PR #{item['pr']} passed its review, but" if item["passed_sha"] == item["sha"]
                    else f"PR #{item['pr']} needs approval before merge:")
            self.ask(key, "gate", f"{lead} {'; '.join(text for _, text in reasons)}. Allow the merge?",
                     "merge", reasons[0][0], grant="merge")
            return
        self.gh("pr", "merge", item["pr"], "--repo", self.contract["repo"], f"--{policy['merge_method']}",
                "--match-head-commit", item["sha"])
        self.merged(key, item, self.pr_view(item))

    def merge_reasons(self, item, issue, base, risks):
        """Why a PR still needs the user before merge, as (category, text)."""
        policy, reasons = self.contract["policy"], []
        if policy["merge_deploys"] != "no":
            reasons.append(("deploy", f"a merge may deploy (merge_deploys={policy['merge_deploys']})"))
        paths = undeclared(issue["touches"], self.changed(item, base, item["sha"]))
        if paths:
            reasons.append(("contract_change", "it changes CI or data paths that the approved contract does not name: "
                            + clip(", ".join(paths), 300)))
        if item["sha"] == item["reviewed_sha"] and item["passed_sha"] != item["sha"]:
            reasons.append(("normal", "the repair after a failed review made no new commit"))
        open_risks = self.repair_risks(item, base, risks)
        if open_risks:
            summary = ", ".join(f"{ident} ({', '.join(entry['paths'][:5])})" for ident, entry in open_risks.items())
            category = "security" if "RISK-GUARD" in open_risks else (
                "data_loss" if "RISK-DATA" in open_risks else (
                    "contract_change" if open_risks.keys() & {"RISK-CI", "RISK-SCOPE"} else "normal"))
            reasons.append((category, "post-review changes have unreviewed runner checks: " + clip(summary, 300)))
        if not policy["required_checks"]:
            reasons.append(("normal", "no required CI check is registered for this repository"))
        if not self.contract["permissions"]["merge"]:
            reasons.append(("normal", "the contract asks before each merge"))
        return reasons

    def merged(self, key, item, view):
        if view["state"] != "MERGED":
            raise Transient(f"PR #{item['pr']} merge is not visible yet")
        self.move(key, "verify", merge_sha=view["mergeCommit"]["oid"], merged_at=time.time())

    def unexpected(self, sha):
        repo, policy = self.contract["repo"], self.contract["policy"]
        found = [f"deployment to {entry.get('environment')}"
                 for entry in self.gh_json("api", f"repos/{repo}/deployments?sha={sha}")]
        suites = self.gh_json("api", f"repos/{repo}/commits/{sha}/check-suites")["check_suites"]
        found += [f"check from {entry['app']['slug']}" for entry in suites
                  if entry.get("latest_check_runs_count") and entry["app"]["slug"] not in policy["known_apps"]]
        statuses = self.gh_json("api", f"repos/{repo}/commits/{sha}/status")["statuses"]
        found += [f"status {entry['context']}" for entry in statuses
                  if entry["context"] not in policy["known_statuses"]]
        return sorted(set(found))

    def base_ci(self, sha):
        """check_result for the merge commit, plus the required checks that did not run on it."""
        repo = self.contract["repo"]
        runs = self.gh_json("api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100")["check_runs"]
        checks = [(entry["name"], (entry.get("conclusion") or "PENDING").upper()
                   if entry["status"] == "completed" else "PENDING", "") for entry in runs]
        statuses = self.gh_json("api", f"repos/{repo}/commits/{sha}/status")["statuses"]
        checks += [(entry["context"], entry["state"].upper(), "") for entry in statuses]
        # A job that needs another job has no check run yet, but its suite is still open.
        suites = self.gh_json("api", f"repos/{repo}/commits/{sha}/check-suites")["check_suites"]
        checks += [(f"{entry['app']['slug']} suite", "PENDING", "") for entry in suites
                   if entry.get("latest_check_runs_count") and entry.get("status", "completed") != "completed"]
        ran = {name for name, value, _ in checks if value != "SKIPPED"}
        absent = [name for name in self.contract["policy"]["required_checks"] if name not in ran]
        return *check_result(checks), absent if ran else absent or ["any check"]

    def repeats_pr(self, item, pending):
        """True when the base runs only checks that already passed in the PR on the same content."""
        self.fetch(item)
        if len({self.git(item, "rev-parse", f"{item[name]}^{{tree}}") for name in ("merge_sha", "sha")}) > 1:
            return False
        values = {}
        for entry in self.pr_view(item)["statusCheckRollup"] or []:
            values.setdefault(entry.get("name") or entry.get("context"), set()).add(
                entry.get("conclusion") or entry.get("state"))
        if not values or any(value != {"SUCCESS"} for value in values.values()) \
                or not {name for name, _ in pending} <= {*values, "github-actions suite"}:
            return False  # a check that the PR skipped, or one that it does not have, may run on the base
        flows = [{entry["workflow_id"] for entry in self.gh_json(
            "api", f"repos/{self.contract['repo']}/actions/runs?head_sha={item[name]}&per_page=100")["workflow_runs"]
            if entry["event"] in events} for name, events in (("merge_sha", {"push"}),
                                                              ("sha", {"push", "pull_request"}))]
        return bool(flows[0]) and flows[0] <= flows[1]

    def check_base(self, key, item):
        """Record the base branch CI after a merge and pause the goal when it is red. False while it runs."""
        result, checks, absent = self.base_ci(item["merge_sha"])
        names = clip(", ".join(sorted({name for name, _ in checks})), 200)
        base = self.contract["base"]
        if result == "wait" and not self.repeats_pr(item, checks):
            if time.time() - item["merged_at"] > 3600:
                self.notify(f"base-ci-{key}", f"{base} has waited over 60 minutes for checks after the merge of "
                            f"PR #{item['pr']}: {names}")
            return False
        if result == "wait":
            item["base_ci"] = f"pass in the PR on the same content; the repeated run on {base} was not awaited"
        elif result == "pass":
            item["base_ci"] = f"not run: {', '.join(absent)}" if absent else "pass"
        else:
            item["base_ci"] = f"{result}: {names}"
            text = f"{base} CI did not pass after the merge of PR #{item['pr']}: {names}"
            self.state["halted"] = self.state["halted"] or text
            self.ask(None, "gate", f"{text}. Remaining merges and new issues are paused. Continue with them?", None)
        self.event("base_ci", key, sha=item["merge_sha"], result=item["base_ci"])
        return True

    def on_verify(self, key, item, issue):
        """A merge must leave no deployment trace and a healthy base before the next merge or dependent issue."""
        policy = self.contract["policy"]
        found = self.unexpected(item["merge_sha"]) if policy["merge_deploys"] == "no" else []
        if found and not self.state["halted"] and item.get("tripwire") != found:
            item["tripwire"] = found
            self.state["halted"] = f"{key} merge {item['merge_sha'][:12]}: {', '.join(found)}"
            self.ask(None, "gate", f"The merge of PR #{item['pr']} triggered {', '.join(found)} although merges are "
                     "registered as not deploying. Remaining merges are paused. Allow them?", None, "deploy")
        if time.time() - item["merged_at"] < policy["settle_seconds"]:
            return
        if item.get("base_ci") is None and not self.check_base(key, item):
            return
        self.task("workspace", "state", "--issue", item["number"], "--set", "done")
        self.task("workspace", "release", "--issue", item["number"], "--owner", f"goal:{self.goal}")
        self.move(key, "merged")


class Critic(Runner):
    """One agent turn on a draft, before any goal state exists. Its own state makes the wait resumable."""

    def __init__(self, store, goal, contract):
        self.store, self.goal, self.folder, self.contract = store, goal, store.dir(goal), contract
        self.path, self.notices = self.folder / "critique.json", []
        self.state = read_json(self.path) if self.path.exists() else None
        previous = self.state["issues"]["contract"] if self.state else None
        profiles = goal_profiles(store, goal)
        if not self.state or self.state["digest"] != digest(contract):
            if previous and not self.state["result"]:
                self.drop_agent(previous)
            self.state = {"digest": digest(contract), "result": None, "profiles": profiles,
                          "issues": {"contract": new_check_state(previous)}}
        elif not self.state["result"]:
            self.state["profiles"] = profiles

    def save(self):
        write_json(self.path, self.state)

    def notify(self, ident, text):
        self.notices.append(text)

    def step(self):
        item = self.state["issues"]["contract"]
        if not item["sha"]:
            run(["git", "fetch", "-q", "origin", self.contract["base"]], cwd=self.store.root)
            item["sha"] = out(["git", "rev-parse", self.base_ref()], cwd=self.store.root)
            self.save()
        path = self.checkout(f"contract-{self.goal}", item["sha"])
        try:
            self.state["result"] = self.turn("contract", "critique", render_brief(
                "critique", repo=self.contract["repo"], cwd=path, sha=item["sha"],
                ci=ci_text(self.contract["policy"]),
                contract=json.dumps(self.contract, indent=1, ensure_ascii=False)), path)
        finally:
            self.save()
        if self.state["result"]:
            run(["git", "worktree", "remove", "--force", path], cwd=self.store.root, check=False)
        return self.state["result"]


# ---------------------------------------------------------------- commands

def cmd_profiles(args, store):
    modifying = bool(args.role or args.sets or args.reload or args.reset)
    if modifying:
        need(args.goal, "specify a goal id to change profiles")
    if args.reset:
        need(not (args.role or args.sets or args.reload),
             "--reset cannot be combined with --role, --set or --reload")
    if not modifying:
        if not args.goal:
            by_name = read_paseo_profiles()
            resolved, missing = inspect_default_profiles(by_name)
            warnings = profile_warnings(resolved)
            if missing:
                warnings.append(f"missing default Paseo profile(s): {', '.join(missing)}; "
                                "create them or map per goal with `profiles <goal> --role ...`.")
            return {"profiles": resolved, "available": available_profiles(by_name), "warnings": warnings}
        folder = store.dir(args.goal)
        if (folder / "state.json").exists():
            resolved = pending_profiles(folder, read_json(folder / "state.json"))
            try:
                avail = available_profiles(read_paseo_profiles())
            except GoalError:
                avail = {}
        else:
            by_name = read_paseo_profiles()
            resolved = goal_profiles(store, args.goal, by_name=by_name)
            avail = available_profiles(by_name)
        return {"goal": args.goal, "profiles": resolved, "available": avail, "warnings": profile_warnings(resolved)}
    folder = store.dir(args.goal)
    approved = (folder / "state.json").exists()
    role_map = parse_role_maps(args.role)
    field_sets = parse_field_sets(args.sets)
    if args.reset:
        new_profiles = load_profiles()
        if not approved:
            (folder / "profiles.json").unlink(missing_ok=True)
            return {"goal": args.goal, "profiles": new_profiles, "applied": "reset",
                    "warnings": profile_warnings(new_profiles)}
    else:
        need_paseo = bool(args.reload or role_map or (not approved and not (folder / "profiles.json").exists()))
        by_name = read_paseo_profiles() if need_paseo else None
        if args.reload:
            new_profiles = load_profiles(role_map=role_map, by_name=by_name)
        elif approved:
            new_profiles = pending_profiles(folder, read_json(folder / "state.json"))
            for role, name in role_map.items():
                new_profiles[role] = pick_paseo_profile(by_name, name)
        elif (folder / "profiles.json").exists():
            saved = read_json(folder / "profiles.json")
            new_profiles = {role: normalize_profile(saved[role], role) for role in PROFILE_ROLES}
            for role, name in role_map.items():
                new_profiles[role] = pick_paseo_profile(by_name, name)
        else:
            new_profiles = load_profiles(role_map=role_map, by_name=by_name)
        for role, field, value in field_sets:
            new_profiles[role][field] = value
        new_profiles = {role: normalize_profile(new_profiles[role], role) for role in PROFILE_ROLES}
    warnings = profile_warnings(new_profiles)
    if not approved:
        write_json(folder / "profiles.json", new_profiles)
        return {"goal": args.goal, "profiles": new_profiles, "applied": "saved", "warnings": warnings}
    write_json(folder / "inbox" / f"{time.time_ns()}.json", {"type": "profiles", "profiles": new_profiles})
    extra = {"runner": "stopped"} if (folder / "stop").exists() else launch(store, args.goal)
    return {"goal": args.goal, "profiles": new_profiles, "applied": "queued", "warnings": warnings, **extra}


def cmd_policy(args, store):
    policy = store.policy()
    changes = {name: getattr(args, name) for name in ("merge_deploys", "evidence", "merge_method")
               if getattr(args, name) is not None}
    for name in ("required_checks", "known_apps", "known_statuses"):
        if getattr(args, name) is not None:
            changes[name] = [item for item in getattr(args, name).split(",") if item]
    if changes:
        policy = validate_policy({**policy, **changes})
        write_json(store.base / "goal-policy.json", policy)
    return {"policy": policy}


def cmd_draft(args, store):
    contract = parse_contract(args.input)
    contract["policy"] = validate_policy(store.policy())
    validate_contract(contract)
    profiles = goal_profiles(store, contract["goal"])
    origin = out(["git", "remote", "get-url", "origin"], cwd=store.root).removesuffix(".git")
    need(re.search(rf"(^|[/:]){re.escape(contract['repo'])}$", origin, re.IGNORECASE),
         f"origin is not {contract['repo']}")
    folder = store.dir(contract["goal"])
    if (folder / "state.json").exists():
        need(args.amend, f"goal {contract['goal']} exists; pass --amend to change it")
    write_json(folder / "draft.json", contract)
    warnings = [] if contract["policy"]["required_checks"] else [
        "No required CI check is registered: every merge will ask the user. Register one with `policy`."]
    warnings += profile_warnings(profiles)
    return {"goal": contract["goal"], "digest": digest(contract), "issues": len(contract["issues"]),
            "merge_deploys": contract["policy"]["merge_deploys"],
            "critique": "not needed" if args.amend else critique_status(folder, contract),
            "warnings": warnings}


def critique_status(folder, contract):
    path = folder / "critique.json"
    state = read_json(path) if path.exists() else {}
    if not state.get("result"):
        return "required" if len(contract["issues"]) > 1 else "optional"
    return "done" if state["digest"] == digest(contract) else "done on an earlier draft"


def cmd_critique(args, store):
    """Let a fresh planner session check the draft before the user sees it. Run again while it reports running."""
    folder = store.dir(args.goal)
    need((folder / "draft.json").exists(), f"no draft for {args.goal}")
    with lock(folder / "critique.lock"):
        critic = Critic(store, args.goal, read_json(folder / "draft.json"))
        deadline = time.time() + args.wait
        while not critic.state["result"]:
            critic.notices = []
            if not critic.step():
                if time.time() >= deadline:
                    return {"goal": args.goal, "critique": "running", "notices": critic.notices}
                time.sleep(min(POLL_SECONDS, max(0, deadline - time.time())))
        return {"goal": args.goal, "critique": "done", **critic.state["result"]}


def parse_contract(source):
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        value = json.loads(text)
    except (OSError, ValueError) as exc:
        raise GoalError(f"invalid contract JSON: {exc}")
    need(isinstance(value, dict), "contract must be an object")
    value.pop("policy", None)
    return value


def cmd_approve(args, store):
    folder = store.dir(args.goal)
    need((folder / "draft.json").exists(), f"no draft for {args.goal}")
    contract = read_json(folder / "draft.json")
    need(digest(contract) == args.digest, "the draft changed after it was shown; show it again")
    validate_contract(contract)
    if (folder / "state.json").exists():
        write_json(folder / "inbox" / f"{time.time_ns()}.json", {"type": "amend", "contract": contract})
        (folder / "draft.json").unlink()
        return {"goal": args.goal, "amended": True, **launch(store, args.goal)}
    need(critique_status(folder, contract) != "required",
         f"this contract has not been critiqued yet; run `critique {args.goal}` and show the result to the user")
    profiles = goal_profiles(store, args.goal)
    write_json(folder / "contract.json", contract)
    write_json(folder / "state.json", {
        "goal": args.goal, "contract_digest": args.digest, "approved_at": now(), "phase": "running", "halted": None,
        "lead": os.environ.get("PASEO_AGENT_ID"), "profiles": profiles, "questions": [], "notified": [],
        "check": None, "outbox": [], "issues": {item["key"]: new_issue_state() for item in contract["issues"]}})
    (folder / "draft.json").unlink()
    (folder / "profiles.json").unlink(missing_ok=True)
    store.event(args.goal, kind="approved", digest=args.digest,
                profiles={role: format_profile(profiles[role]) for role in PROFILE_ROLES})
    return {"goal": args.goal, "approved": True, "digest": args.digest}


def unit(goal):
    return f"goalctl-{goal}"


def running(store, goal):
    try:
        with lock(store.dir(goal) / "runner.lock", probe=True):
            return False
    except GoalError:
        return True


def launch(store, goal):
    store.load(goal)
    if running(store, goal):
        return {"runner": "already running"}
    (store.dir(goal) / "stop").unlink(missing_ok=True)
    if not shutil.which("systemd-run"):
        return {"runner": "not started", "command": f"python3 {HERE} run {goal}"}
    # A user service outlives the dialogue session; a process detached from an agent shell does not.
    args = ["systemd-run", "--user", "--collect", "--quiet", f"--unit={unit(goal)}",
            f"--working-directory={store.root}", "--property=Restart=on-failure", "--property=RestartSec=30"]
    for name in ("PATH", "HOME", "PASEO_HOME", "SSH_AUTH_SOCK", "GH_CONFIG_DIR"):
        if os.environ.get(name):
            args.append(f"--setenv={name}={os.environ[name]}")
    result = run([*args, sys.executable, HERE, "run", goal], check=False)
    if result.returncode and "already" not in result.stderr:
        return {"runner": "not started", "error": clip(result.stderr, 200), "command": f"python3 {HERE} run {goal}"}
    return {"runner": "started", "unit": unit(goal)}


def cmd_start(args, store):
    return {"goal": args.goal, **launch(store, args.goal)}


def cmd_resume(args, store):
    """Reattach this session as the lead and restart the runner; the runner reconciles on its first tick."""
    folder = store.dir(args.goal)
    _, state = store.load(args.goal)
    lead = os.environ.get("PASEO_AGENT_ID")
    if lead and lead != state.get("lead"):
        (folder / "stop").touch()
        for _ in range(60):
            if not running(store, args.goal):
                break
            time.sleep(1)
        with lock(folder / "runner.lock"):
            _, state = store.load(args.goal)
            state["lead"] = lead
            write_json(folder / "state.json", state)
    return {"goal": args.goal, **launch(store, args.goal)}


def cmd_stop(args, store):
    store.load(args.goal)
    (store.dir(args.goal) / "stop").touch()
    return {"goal": args.goal, "stopping": True, "note": "agents that already run finish their turn"}


def cmd_answer(args, store):
    _, state = store.load(args.goal)
    question = next((item for item in state["questions"] if item["id"] == args.question), None)
    need(question and question["answer"] is None, f"no open question {args.question}")
    if question["kind"] == "gate":
        need(args.allow or args.deny, "this gate needs --allow or --deny")
    else:
        need(args.text, "this decision needs --text")
    text = args.text or ("allowed" if args.allow else "denied")
    write_json(store.dir(args.goal) / "inbox" / f"{time.time_ns()}.json",
               {"type": "answer", "id": args.question, "text": text, "allow": bool(args.allow)})
    return {"goal": args.goal, "question": args.question, **launch(store, args.goal)}


def cmd_run(args, store):
    """Exit 0 for every orderly end; only a crash makes the service manager restart the runner."""
    folder = store.dir(args.goal)
    try:
        with lock(folder / "runner.lock"):
            runner = Runner(store, args.goal)
            while True:
                try:
                    runner.moved = False
                    alive = runner.tick()
                except GoalError as exc:
                    runner.notify(f"fatal-{clip(exc, 60)}", f"the runner stopped: {exc}")
                    runner.flush()
                    return {"goal": args.goal, "error": str(exc)}
                if args.once or (folder / "stop").exists():
                    return {"goal": args.goal, "in_flight": alive, "phase": runner.state["phase"]}
                if not alive and not list((folder / "inbox").glob("*.json")):
                    return {"goal": args.goal, "in_flight": False, "phase": runner.state["phase"]}
                time.sleep(POLL_SECONDS if alive and not runner.moved else 1)
    except GoalError as exc:
        return {"goal": args.goal, "error": str(exc)}


def attention(store, goal):
    """What to do when work is left and no runner is alive: a restart of WSL or the computer ends it silently."""
    if running(store, goal) or not Runner(store, goal).has_work():
        return {}
    return {"attention": f"work is left but the runner is not running; continue with `resume {goal}`"}


def cmd_status(args, store):
    if not args.goal:
        return {"goals": [{"goal": name, "phase": read_json(store.dir(name) / "state.json")["phase"],
                           **attention(store, name)} for name in store.goals()[-20:]]}
    contract, state = store.load(args.goal)
    issues = {}
    for key, item in state["issues"].items():
        line = item["phase"]
        line += f" #{item['number']}" if item["number"] else ""
        line += f" PR{item['pr']}" if item["pr"] else ""
        line += f" {item['turn']['name']}" if item["turn"] else ""
        line += f" ({clip(item['reason'], 160)})" if item["reason"] else ""
        issues[key] = line
    questions = [{"id": item["id"], "issue": item["issue"], "kind": item["kind"], "category": item["category"],
                  "text": clip(item["text"], 500), "options": [clip(option, 160) for option in item["options"][:4]],
                  "recommendation": clip(item["recommendation"], 240)}
                 for item in state["questions"] if item["answer"] is None]
    profiles = pending_profiles(store.dir(args.goal), state)
    return {"goal": args.goal, "phase": state["phase"], **attention(store, args.goal), "halted": state["halted"],
            "goal_check": (state.get("check") or {}).get("result"), "runner": running(store, args.goal),
            "profiles": {role: format_profile(profiles[role]) for role in PROFILE_ROLES},
            "issues": issues, "questions": questions[:5], "more_questions": max(0, len(questions) - 5)}


def phase_minutes(events, key):
    """Minutes of one issue in each phase. `ci` is only the wait that is left after the review."""
    moves = [(datetime.fromisoformat(entry["at"]), entry["to"]) for entry in events
             if entry["kind"] == "phase" and entry["issue"] == key]
    total = {}
    for (start, phase), (end, _) in zip(moves, moves[1:]):
        total[phase] = total.get(phase, 0) + (end - start).total_seconds() / 60
    return {phase: round(value, 1) for phase, value in total.items()}


def waiting_minutes(events):
    """Minutes in which a question was open and nothing else could run."""
    phases, goal_wide, total, last = {}, set(), 0, None
    for entry in events:
        at = datetime.fromisoformat(entry["at"])
        active = set(phases.values()) & (ACTIVE - ({"merge"} if goal_wide else set()))
        if last and (goal_wide or "question" in phases.values()) and not active:
            total += (at - last).total_seconds() / 60
        last = at
        if entry["kind"] == "phase":
            phases[entry["issue"]] = entry["to"]
        elif entry["kind"] == "question" and not entry["issue"]:
            goal_wide.add(entry["id"])
        elif entry["kind"] == "answer":
            goal_wide.discard(entry["id"])
    return round(total)


def rework(events, key):
    """Counts from the event log. The counters in the state start again after an amendment."""
    mine = [entry for entry in events if entry.get("issue") == key]
    moves = [(entry["frm"], entry["to"]) for entry in mine if entry["kind"] == "phase"]
    after = {"review", "ci", "merge"}
    return {"failed_reviews": sum(entry["kind"] == "review" and entry["claims"] > 0 for entry in mine),
            "repairs": sum(left in after and right == "implement" for left, right in moves),
            "replans": sum(left in after and right == "plan" for left, right in moves),
            "blocked": sum((left, right) in {("implement", "plan"), ("implement", "question"), ("review", "question")}
                           for left, right in moves)}


def cmd_report(args, store):
    contract, state = store.load(args.goal)
    events = [json.loads(line) for line in (store.dir(args.goal) / "events.jsonl").read_text().splitlines()]
    started = datetime.fromisoformat(state["approved_at"])
    minutes = round((datetime.fromisoformat(events[-1]["at"]) - started).total_seconds() / 60)
    waiting = waiting_minutes(events)
    profile_changes = [{"at": entry["at"], "profiles": entry["profiles"]}
                       for entry in events if entry["kind"] == "profiles"]
    return {"goal": args.goal, "title": contract["title"], "outcome": contract["outcome"], "phase": state["phase"],
            "minutes": minutes, "waiting_minutes": waiting, "working_minutes": minutes - waiting,
            "turns": sum(item["kind"] == "turn" for item in events),
            "user_questions": len(state["questions"]), "halted": state["halted"],
            "profiles": {role: format_profile(state["profiles"][role]) for role in PROFILE_ROLES},
            **({"profile_changes": profile_changes} if profile_changes else {}),
            "goal_check": {name: (state.get("check") or {}).get(name) for name in
                           ("result", "sha", "criteria", "findings")},
            "issues": {key: {"phase": item["phase"], "issue": item["number"], "pr": item["pr"],
                             "merge_sha": item["merge_sha"], "minutes": phase_minutes(events, key),
                             **rework(events, key), "turns": item["counts"],
                             "criteria": item["criteria"], "base_ci": item.get("base_ci"), "reason": item["reason"],
                             "auto_decisions": [f"{clip(entry['question'], 160)} -> {clip(entry.get('choice', ''), 160)}"
                                                for entry in item["decisions"][:10]],
                             "nonblocking": [clip(entry, 200) for entry in item["nonblocking"][:10]],
                             "rollback": f"git revert -m 1 {item['merge_sha']}"
                             if item["merge_sha"] and contract["policy"]["merge_method"] == "merge"
                             else (f"git revert {item['merge_sha']}" if item["merge_sha"] else None)}
                       for key, item in state["issues"].items()}}


def cmd_cleanup(args, store):
    """Archive this goal's agents and remove worktrees of merged issues. Branches stay for cleanup-branch."""
    _, state = store.load(args.goal)
    need(state["phase"] == "done" and not running(store, args.goal), "the goal is still running")
    removed, kept = [], []
    agents = paseo_json("ls", "-g", "--label", f"goal={args.goal}")
    for agent in agents:
        run(["paseo", "archive", agent["id"]], env=paseo_env(), check=False)
        if agent.get("workspaceId"):
            run(["paseo", "workspace", "archive", agent["workspaceId"]], env=paseo_env(), check=False)
    for key, item in state["issues"].items():
        if item["phase"] != "merged" or not item["worktree"]:
            continue
        result = run(["python3", TASKCTL, "workspace", "remove", "--issue", item["number"]], cwd=store.root,
                     check=False)
        (kept if result.returncode else removed).append(item["worktree"])
    return {"goal": args.goal, "agents_archived": len(agents), "worktrees_removed": removed, "worktrees_kept": kept}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    profiles_cmd = commands.add_parser("profiles", help="show or override agent profiles")
    profiles_cmd.add_argument("goal", nargs="?")
    profiles_cmd.add_argument("--role", action="append", default=[], metavar="ROLE=PROFILE")
    profiles_cmd.add_argument("--set", dest="sets", action="append", default=[], metavar="ROLE.FIELD=VALUE")
    profiles_cmd.add_argument("--reload", action="store_true")
    profiles_cmd.add_argument("--reset", action="store_true")
    policy = commands.add_parser("policy", help="show or set this repository's merge policy")
    policy.add_argument("--merge-deploys", choices=("yes", "no", "unknown"))
    policy.add_argument("--evidence")
    policy.add_argument("--merge-method", choices=("merge", "squash", "rebase"))
    for name in ("--required-checks", "--known-apps", "--known-statuses"):
        policy.add_argument(name, metavar="A,B")
    draft = commands.add_parser("draft", help="validate a contract and print its digest")
    draft.add_argument("--input", default="-")
    draft.add_argument("--amend", action="store_true")
    critique = commands.add_parser("critique", help="let a fresh planner session check the draft before approval")
    critique.add_argument("goal")
    critique.add_argument("--wait", type=int, default=CRITIQUE_WAIT, metavar="SECONDS")
    approve = commands.add_parser("approve", help="freeze the draft the user approved")
    approve.add_argument("goal")
    approve.add_argument("--digest", required=True)
    for name in ("start", "resume", "stop", "report", "cleanup"):
        commands.add_parser(name).add_argument("goal")
    commands.add_parser("status").add_argument("goal", nargs="?")
    runner = commands.add_parser("run")
    runner.add_argument("goal")
    runner.add_argument("--once", action="store_true")
    answer = commands.add_parser("answer")
    answer.add_argument("goal")
    answer.add_argument("question")
    answer.add_argument("--text")
    choice = answer.add_mutually_exclusive_group()
    choice.add_argument("--allow", action="store_true")
    choice.add_argument("--deny", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = globals()[f"cmd_{args.command}"](args, Store())
    except (GoalError, Transient) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
