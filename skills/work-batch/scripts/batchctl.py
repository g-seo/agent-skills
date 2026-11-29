#!/usr/bin/env python3
"""Checkpoint a Paseo batch and evaluate evidence gates. Does not contact external services."""
import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "execute-tasks" / "scripts"))
from taskctl import WorkflowError, atomic_json, now, registry_lock, workspace_context


PERMISSIONS = {"record_issues", "close_issues", "publish", "merge", "rewrite"}
FIELDS = {"issue", "source", "worker", "worktree", "branch", "verified", "reviewer",
          "review", "pr", "disposition", "blocker", "effect", "resolution", "alignment"}
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
OPUS = "claude-opus-5-5"


def require(condition, message):
    if not condition:
        raise WorkflowError(message)


def load_json(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    require(isinstance(value, dict), "Expected a JSON object")
    return value


def freeze(manifest):
    for field in ("repo", "host", "target", "goal", "coordinator", "approval"):
        require(isinstance(manifest.get(field), str) and manifest[field].strip(),
                f"Missing manifest {field}")
    grants = manifest.get("permissions", {})
    require(isinstance(grants, dict) and grants.keys() <= PERMISSIONS
            and all(isinstance(value, str) and value.strip() for value in grants.values()),
            "Permissions must map action names to explicit approval references")
    targets = manifest.get("targets")
    require(isinstance(targets, dict) and targets, "At least one approved target is required")
    seen, parents, issues = set(), set(), set()
    for key, target in targets.items():
        require(SLUG.fullmatch(key) and isinstance(target, dict), "Invalid target")
        criteria = target.get("criteria")
        require(target.get("scope") and isinstance(criteria, dict) and criteria
                and all(isinstance(value, str) and value.strip() for value in criteria.values()),
                f"{key}: scope and criterion-to-verification map required")
        depends = target.get("depends", [])
        require(isinstance(depends, list) and all(isinstance(dep, str) and dep in seen for dep in depends),
                f"{key}: prerequisites must appear earlier in the fixed target list")
        parent = target.get("parent")
        if parent is not None:
            require(parent in depends and parent not in parents,
                    f"{key}: stacking requires a single linear chain of direct prerequisites")
            parents.add(parent)
        issue = target.get("issue")
        if issue is not None:
            require(type(issue) is int and issue > 0 and issue not in issues, f"{key}: invalid or duplicate issue")
            issues.add(issue)
        seen.add(key)
    records = {key: {"issue": target["issue"]} if "issue" in target else {}
               for key, target in targets.items()}
    return {"version": 1, "revision": 0, "manifest": manifest, "records": records,
            "permissions": grants.copy(), "history": []}


def checkpoint(state, key, change):
    require(change and change.keys() <= FIELDS, "Unknown or empty checkpoint fields")
    record = state["records"][key]
    if "issue" in change:
        issue = change["issue"]
        require(type(issue) is int and issue > 0 and record.get("issue", issue) == issue
                and all(other.get("issue") != issue for name, other in state["records"].items() if name != key),
                "A target's issue number is unique and can be bound only once")
    if "pr" in change and record.get("pr"):
        require(change["pr"] == record["pr"], "Reconcile the existing PR identity before continuing")
    record.update(change)
    return {"item": key, "change": change}


def stack(state, key):
    targets = state["manifest"]["targets"]
    integrated = {"merged", "resolved"}
    records = state["records"]
    while parent := targets[key].get("parent"):
        if records[parent].get("disposition") in integrated:
            break
        key = parent
    chain = [key]
    for item, target in targets.items():
        if target.get("parent") == chain[-1] and records[item].get("disposition") not in integrated:
            chain.append(item)
    return chain


def passed(receipt, pin):
    return isinstance(receipt, dict) and receipt.get("pin") == pin and receipt.get("passed") is True


def gate(state, action, key, observed):
    require(action in state["permissions"], f"Missing explicit batch permission: {action}")
    records = state["records"]
    manifest = state["manifest"]
    record = records[key]
    target = manifest["targets"][key]
    require(not (record.get("effect") or {}).get("pending"), "Reconcile the pending effect first")
    if action == "record_issues":
        require(not record.get("issue") or observed.get("issue") == record["issue"],
                "Issue write must target the bound issue")
        return {"items": [key]}
    if action == "close_issues":
        resolution = record.get("resolution") or {}
        require(record.get("issue") and observed.get("issue") == record["issue"]
                and resolution.get("branch") == manifest["target"]
                and resolution.get("sha") == observed.get("target_sha")
                and SHA.fullmatch(resolution.get("sha") or "")
                and set(resolution.get("checks", {})) == set(target["criteria"])
                and all(isinstance(value, str) and value.strip() for value in resolution["checks"].values()),
                "Closing requires fresh target-branch evidence for every acceptance criterion")
        return {"items": [key]}
    if action in ("publish", "rewrite"):
        pin = observed.get("pin")
        require(record.get("disposition") not in ("adopted", "merged", "resolved"),
                "Reconcile or monitor the existing outcome without publishing")
        parent = target.get("parent")
        parent_record = records.get(parent, {})
        if parent and parent_record.get("disposition") not in ("merged", "resolved"):
            require(parent_record.get("disposition") in ("published", "adopted")
                    and observed.get("parent_pr") == parent_record.get("pr")
                    and (parent_record.get("verified") or {}).get("pin", {}).get("head_sha")
                    == (pin.get("base_sha") if isinstance(pin, dict) else None),
                    "Publish against the verified open parent first")
        require(valid_pin(pin) and pin["head_ref"] == record.get("branch")
                and pin["base_ref"] == expected_base(state, key)
                and passed(record.get("verified"), pin)
                and observed.get("pr_evidence") is True and record.get("issue"),
                "Publishing requires matching taskctl evidence for the intended base and head")
        if action == "rewrite":
            require("publish" in state["permissions"] and record.get("disposition") == "published"
                    and record.get("pr") and SHA.fullmatch(observed.get("old_head") or ""),
                    "Rewriting requires an owned PR and its observed previous head")
        return {"items": [key], "pin": pin}
    return merge_plan(state, key, observed)


def expected_base(state, key):
    parent = state["manifest"]["targets"][key].get("parent")
    if parent and state["records"][parent].get("disposition") not in ("merged", "resolved"):
        return state["records"][parent].get("branch")
    return state["manifest"]["target"]


def valid_pin(pin):
    return (isinstance(pin, dict) and all(isinstance(pin.get(field), str) and pin[field]
            for field in ("base_ref", "head_ref", "base_sha", "head_sha"))
            and all(SHA.fullmatch(pin[field]) for field in ("base_sha", "head_sha"))
            and pin["base_sha"] != pin["head_sha"] and pin["base_ref"] != pin["head_ref"])


def merge_plan(state, key, observed):
    records = state["records"]
    targets = state["manifest"]["targets"]
    chain = stack(state, key)
    integrated = {item for item, record in records.items()
                  if record.get("disposition") in ("merged", "resolved")}
    layers = [item for item in chain if item not in integrated]
    require(layers and observed.get("complete") is True and observed.get("members") == layers
            and set(observed.get("layers", {})) == set(layers),
            "Need fresh observations of the entire remaining stack")
    known = integrated.copy()
    previous = None
    for item in layers:
        record = records[item]
        live = observed["layers"][item]
        pin = live.get("pin")
        review = record.get("review") or {}
        require(not record.get("blocker") and not (record.get("effect") or {}).get("pending")
                and set(targets[item].get("depends", [])) <= known and live.get("pr") == record.get("pr")
                and record.get("pr") and record.get("disposition") in ("published", "adopted")
                and live.get("open") is True and live.get("draft") is False
                and live.get("mergeable") is True and live.get("remote_review_clear") is True
                and valid_pin(pin) and pin["head_ref"] == record.get("branch")
                and pin["base_ref"] == expected_base(state, item)
                and (previous is None or pin["base_sha"] == previous["head_sha"])
                and passed(record.get("verified"), pin) and passed(review, pin)
                and review.get("model") == OPUS and review.get("agent") == record.get("reviewer")
                and review.get("agent") and review.get("agent") != record.get("worker")
                and passed(live.get("required_ci"), pin),
                f"{item}: pending identity, alignment, prerequisite, validation, review, or required CI")
        known.add(item)
        previous = pin
    native = observed.get("native")
    if len(layers) > 1:
        require(native in ("supported", "unsupported"), "Establish native stack merge capability first")
        if native == "supported":
            require(observed.get("native_members") == layers, "Native merge membership differs from the batch")
            return {"method": "whole-stack", "items": layers}
    return {"method": "bottom-up", "items": layers[:1]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", help="Stable local batch ID")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show")
    for command in ("init", "record", "grant", "gate"):
        subparser = sub.add_parser(command)
        subparser.add_argument("input", help="Path to a JSON object")
        if command in ("record", "grant"):
            subparser.add_argument("--revision", type=int, required=True)
        if command in ("record", "gate"):
            subparser.add_argument("--item", required=True)
        if command == "gate":
            subparser.add_argument("--action", choices=sorted(PERMISSIONS), required=True)
    args = parser.parse_args()
    try:
        require(SLUG.fullmatch(args.batch), "Expected a lowercase batch ID")
        directory = workspace_context()[1] / "agent-workflow" / "batches"
        path = directory / f"{args.batch}.json"
        if args.command == "show":
            result = load_json(path)
        else:
            payload = load_json(args.input)
            with registry_lock(directory):
                if args.command == "init":
                    require(not path.exists(), "Batch already exists; use show to resume")
                    result = freeze(payload)
                else:
                    result = load_json(path)
                    if hasattr(args, "item"):
                        require(args.item in result["records"], "Target is outside the frozen batch")
                    if args.command == "gate":
                        result = gate(result, args.action, args.item, payload)
                        print(json.dumps(result, ensure_ascii=False))
                        return
                    require(args.revision == result["revision"], "Checkpoint changed; reload before updating")
                    if args.command == "record":
                        event = checkpoint(result, args.item, payload)
                    else:
                        require(payload and payload.keys() <= PERMISSIONS and
                                all(value is None or (isinstance(value, str) and value.strip())
                                    for value in payload.values()), "Expected explicit permission references or null")
                        for action, approval in payload.items():
                            if approval is None:
                                result["permissions"].pop(action, None)
                            else:
                                result["permissions"][action] = approval
                        event = {"permissions": payload}
                    result["revision"] += 1
                    result["history"].append({"revision": result["revision"], "at": now(), **event})
                atomic_json(path, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (WorkflowError, OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
