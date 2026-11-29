import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


BATCHCTL = Path(__file__).resolve().parents[1] / "scripts" / "batchctl.py"
TASKCTL = BATCHCTL.parents[2] / "execute-tasks" / "scripts" / "taskctl.py"
spec = importlib.util.spec_from_file_location("batchctl", BATCHCTL)
batch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(batch)


def pin(base, head, base_sha, head_sha):
    return {"base_ref": base, "head_ref": head, "base_sha": base_sha, "head_sha": head_sha}


def passing(pair, **extra):
    return {"pin": pair, "passed": True, **extra}


class FakeGitHub:
    def __init__(self):
        self.issues = {10: "open"}
        self.layers = {}
        self.calls = []

    def create_issue(self, issue):
        self.issues[issue] = "open"
        self.calls.append(("create", issue))

    def close(self, issue):
        self.issues[issue] = "closed"
        self.calls.append(("close", issue))

    def publish(self, key, pair, pr):
        self.calls.extend([("push", pair["head_sha"]), ("publish", pr["number"])])
        self.layers[key] = {"pr": pr, "pin": pair, "open": True, "draft": False,
                            "mergeable": True, "remote_review_clear": True,
                            "required_ci": passing(pair)}

    def read_stack(self, *keys, native="supported"):
        return {"complete": True, "members": list(keys), "native": native,
                "native_members": list(keys), "layers": {key: self.layers[key] for key in keys}}

    def merge(self, result):
        self.calls.append((result["method"], result["items"]))
        for key in result["items"]:
            self.layers[key]["open"] = False


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.base = "a" * 40
        self.lower = pin("main", "lower", self.base, "b" * 40)
        self.upper = pin("lower", "upper", self.lower["head_sha"], "c" * 40)
        self.github = FakeGitHub()
        self.manifest = {
            "repo": "owner/repo", "host": "github.com", "target": "main", "goal": "New feature",
            "coordinator": "neon", "approval": "approved selection",
            "permissions": {action: "approved in chat" for action in batch.PERMISSIONS},
            "targets": {
                "resolved": {"issue": 10, "scope": "existing", "criteria": {"AC-1": "try it", "AC-2": "repeat"}},
                "lower": {"scope": "API", "criteria": {"AC-1": "call API"}},
                "upper": {"issue": 12, "scope": "UI", "criteria": {"AC-1": "try UI"},
                          "depends": ["lower"], "parent": "lower"},
            },
        }
        self.state = batch.freeze(self.manifest)

    def gate(self, action, item, observations):
        return batch.gate(self.state, action, item, observations)

    def mark_verified(self, key, pair):
        batch.checkpoint(self.state, key, {
            "branch": pair["head_ref"], "worker": f"sol-{key}", "verified": passing(pair),
        })

    def review(self, key, pair, model=batch.OPUS):
        batch.checkpoint(self.state, key, {
            "reviewer": f"reviewer-{key}",
            "review": passing(pair, agent=f"reviewer-{key}", model=model),
        })

    def publish_layers(self):
        self.gate("record_issues", "lower", {})
        self.github.create_issue(11)
        batch.checkpoint(self.state, "lower", {"issue": 11})
        self.mark_verified("lower", self.lower)
        self.mark_verified("upper", self.upper)
        lower_pr = {"number": 21}
        for key, pair, pr, parent in (
            ("lower", self.lower, lower_pr, None), ("upper", self.upper, {"number": 22}, lower_pr)
        ):
            self.gate("publish", key, {"pin": pair, "pr_evidence": True, "parent_pr": parent})
            self.github.publish(key, pair, pr)
            batch.checkpoint(self.state, key, {"pr": pr, "disposition": "published"})
            self.review(key, pair)

    def test_fake_issue_closure_requires_all_checks_on_live_target(self):
        resolution = {"branch": "main", "sha": self.base, "checks": {"AC-1": "passed log"}}
        observed = {"issue": 10, "target_sha": self.base}
        batch.checkpoint(self.state, "resolved", {"resolution": resolution})
        with self.assertRaisesRegex(batch.WorkflowError, "every acceptance"):
            self.gate("close_issues", "resolved", observed)
        resolution["checks"]["AC-2"] = "second passing log"
        with self.assertRaisesRegex(batch.WorkflowError, "target-branch"):
            self.gate("close_issues", "resolved", {**observed, "target_sha": "e" * 40})
        self.gate("close_issues", "resolved", observed)
        self.github.close(10)
        self.assertEqual(self.github.calls, [("close", 10)])

    def test_fake_publication_and_native_merge_require_all_layers(self):
        self.publish_layers()
        observed = self.github.read_stack("lower", "upper")
        self.github.layers["upper"]["required_ci"]["passed"] = False
        with self.assertRaisesRegex(batch.WorkflowError, "required CI"):
            self.gate("merge", "lower", observed)
        self.github.layers["upper"]["required_ci"]["passed"] = True
        with self.assertRaisesRegex(batch.WorkflowError, "entire remaining stack"):
            self.gate("merge", "lower", self.github.read_stack("lower"))
        with self.assertRaisesRegex(batch.WorkflowError, "membership differs"):
            self.gate("merge", "upper", {**observed, "native_members": ["lower", "upper", "outside"]})
        result = self.gate("merge", "upper", observed)
        self.github.merge(result)
        self.assertEqual(self.github.calls, [
            ("create", 11), ("push", self.lower["head_sha"]), ("publish", 21),
            ("push", self.upper["head_sha"]), ("publish", 22),
            ("whole-stack", ["lower", "upper"]),
        ])

    def test_fake_fallback_requires_realignment_and_fresh_opus_and_ci(self):
        self.publish_layers()
        with self.assertRaisesRegex(batch.WorkflowError, "capability"):
            self.gate("merge", "lower", self.github.read_stack("lower", "upper", native="unknown"))
        self.github.merge(self.gate("merge", "lower", self.github.read_stack("lower", "upper", native="unsupported")))
        batch.checkpoint(self.state, "lower", {"disposition": "merged"})
        with self.assertRaisesRegex(batch.WorkflowError, "alignment"):
            self.gate("merge", "upper", self.github.read_stack("upper"))
        retargeted = pin("main", "upper", "d" * 40, "e" * 40)
        self.github.layers["upper"]["pin"] = retargeted
        self.mark_verified("upper", retargeted)
        with self.assertRaisesRegex(batch.WorkflowError, "review"):
            self.gate("merge", "upper", self.github.read_stack("upper"))
        self.review("upper", retargeted, model="another-model")
        with self.assertRaisesRegex(batch.WorkflowError, "review"):
            self.gate("merge", "upper", self.github.read_stack("upper"))
        self.review("upper", retargeted)
        with self.assertRaisesRegex(batch.WorkflowError, "required CI"):
            self.gate("merge", "upper", self.github.read_stack("upper"))
        self.github.layers["upper"]["required_ci"] = passing(retargeted)
        self.github.merge(self.gate("merge", "upper", self.github.read_stack("upper")))
        self.assertEqual(self.github.calls[-2:], [("bottom-up", ["lower"]), ("bottom-up", ["upper"])])

    def test_adopted_pr_prevents_duplicate_and_independent_pending_effect_isolated(self):
        self.publish_layers()
        batch.checkpoint(self.state, "upper", {"disposition": "adopted"})
        with self.assertRaisesRegex(batch.WorkflowError, "existing PR identity"):
            batch.checkpoint(self.state, "upper", {"pr": {"number": 23}})
        with self.assertRaisesRegex(batch.WorkflowError, "existing outcome"):
            self.gate("publish", "upper", {"pin": self.upper, "parent_pr": {"number": 21}, "pr_evidence": True})
        batch.checkpoint(self.state, "resolved", {"effect": {"pending": True}})
        self.assertEqual(self.gate("merge", "lower", self.github.read_stack("lower", "upper"))["items"],
                         ["lower", "upper"])
        batch.checkpoint(self.state, "upper", {"effect": {"pending": True}})
        with self.assertRaisesRegex(batch.WorkflowError, "pending"):
            self.gate("merge", "lower", self.github.read_stack("lower", "upper"))

    def test_child_publication_waits_for_parent_and_authority(self):
        self.mark_verified("upper", self.upper)
        with self.assertRaisesRegex(batch.WorkflowError, "open parent"):
            self.gate("publish", "upper", {"pin": self.upper, "pr_evidence": True})
        self.state["permissions"].pop("publish")
        with self.assertRaisesRegex(batch.WorkflowError, "permission"):
            self.gate("publish", "upper", {})

    def test_changed_lower_head_invalidates_an_upper_with_passing_old_receipts(self):
        self.publish_layers()
        repaired = {**self.lower, "head_sha": "f" * 40}
        self.mark_verified("lower", repaired)
        self.review("lower", repaired)
        self.github.layers["lower"]["pin"] = repaired
        self.github.layers["lower"]["required_ci"] = passing(repaired)
        with self.assertRaisesRegex(batch.WorkflowError, "upper: pending"):
            self.gate("merge", "lower", self.github.read_stack("lower", "upper"))


class GitIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.root = self.temp / "repo"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test Agent")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-m", "target")
        self.git("remote", "add", "origin", str(self.temp / "missing-remote"))

    def run_cli(self, *args, cwd=None, error=None):
        result = subprocess.run(args, cwd=cwd or self.root, text=True, capture_output=True)
        if error:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def git(self, *args, **kwargs):
        return self.run_cli("git", *args, **kwargs)

    def task(self, *args, **kwargs):
        return json.loads(self.run_cli(sys.executable, str(TASKCTL), *args, **kwargs) or "null")

    def payload(self, name, data):
        path = self.temp / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def test_stacked_workspace_and_pinned_create_pr_handoff_after_retarget(self):
        target = self.git("rev-parse", "HEAD")
        lower = self.task("workspace", "get", "--issue", "21", "--base", "main", "--base-sha", target)
        self.task("workspace", "claim", "--issue", "21", "--owner", "neon:batch")
        (Path(lower["worktree"]) / "lower").write_text("this is the lower layer", encoding="utf-8")
        self.git("add", "lower", cwd=lower["worktree"])
        self.git("commit", "-m", "lower", cwd=lower["worktree"])
        parent = self.git("rev-parse", "HEAD", cwd=lower["worktree"])
        upper = self.task("workspace", "get", "--issue", "22", "--base", lower["branch"], "--base-sha", parent)
        cwd = upper["worktree"]
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=cwd), parent)
        self.task("workspace", "claim", "--issue", "22", "--owner", "neon:batch")
        self.task("workspace", "claim", "--issue", "22", "--owner", "other", error="claimed by")
        plan_dir = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "agent-workflow", cwd=cwd))
        plan_dir.mkdir()
        plan = plan_dir / "TASKS.md"
        plan.write_text("Plan approval: approved\n\n## T001: Child\n- Depends on: none\n", encoding="utf-8")

        def task(command, *args, **kwargs):
            return self.task(command, "--plan", str(plan), *args, cwd=cwd, **kwargs)

        parent_pin = ("--base-branch", lower["branch"], "--base-sha", parent)
        task("init", *parent_pin)
        task("start", "--task", "T001")
        (Path(cwd) / "upper").write_text("this is the upper layer", encoding="utf-8")
        self.git("add", "upper", cwd=cwd)
        self.git("commit", "-m", "upper", cwd=cwd)
        self.assertEqual(self.git("diff", "--name-only", parent, "HEAD", cwd=cwd), "upper")

        def receipt(base, **extra):
            head = self.git("rev-parse", "HEAD", cwd=cwd)
            self.git("diff", "--check", base, head, cwd=cwd)
            self.assertEqual((Path(cwd) / "upper").read_text(), "this is the upper layer")
            return self.payload("receipt.json", {
                "commit_sha": head, "base_sha": base, "acceptance": "passed",
                "checks": [{"command": "git diff --check and inspect upper file", "status": "passed"}], **extra,
            })

        task("complete", "--task", "T001", "--evidence", receipt(parent, task_id="T001", diff_review="passed"))
        task("verify-plan", *parent_pin, "--evidence", receipt(parent))
        pub = task("pr-evidence", *parent_pin)
        self.assertEqual((pub["base_branch"], pub["base_sha"], pub["head_sha"]),
                         (lower["branch"], parent, self.git("rev-parse", "HEAD", cwd=cwd)))
        self.git("merge", "--squash", lower["branch"])
        self.git("commit", "-m", "squash lower into target")
        live_target = self.git("rev-parse", "HEAD")
        target_pin = ("--base-branch", "main", "--base-sha", live_target)
        task("pr-evidence", *target_pin, error="requested base branch and SHA")
        self.git("rebase", "--onto", live_target, parent, cwd=cwd)
        task("pr-evidence", *target_pin, error="current whole-plan verification")
        task("verify-plan", *target_pin, "--evidence", receipt(live_target))
        self.assertEqual(task("pr-evidence", *target_pin)["base_sha"], live_target)
        task("pr-evidence", *parent_pin, error="requested base branch and SHA")

    def test_ledger_resume_preserves_selection_and_detects_stale_writers(self):
        def batch_cli(action, *args, **kwargs):
            result = self.run_cli(sys.executable, str(BATCHCTL), "filters", action, *args, **kwargs)
            return json.loads(result or "null")

        manifest = self.payload("manifest.json", {
            "repo": "owner/repo", "host": "github.com", "target": "main", "owner": "neon",
            "coordinator": "neon", "approval": "message 1", "goal": "filters",
            "targets": {"ui": {"issue": 2, "scope": "UI", "criteria": {"AC-1": "refresh"}}},
        })
        batch_cli("init", manifest)
        record = self.payload("agent.json", {"worker": "sol-1"})
        batch_cli("record", record, "--item", "ui", "--revision", "1", error="Checkpoint changed")
        batch_cli("record", record, "--item", "ui", "--revision", "0")
        batch_cli("record", record, "--item", "new", "--revision", "1", error="outside the frozen batch")
        batch_cli("init", manifest, error="already exists")
        grant = self.payload("grant.json", {"publish": "message 2"})
        batch_cli("grant", grant, "--revision", "1")
        revoked = self.payload("revoke.json", {"publish": None})
        batch_cli("grant", revoked, "--revision", "2")
        resumed = batch_cli("show")
        self.assertEqual(resumed["manifest"]["targets"], {"ui": {
            "issue": 2, "scope": "UI", "criteria": {"AC-1": "refresh"},
        }})
        self.assertEqual(resumed["records"]["ui"]["worker"], "sol-1")
        self.assertNotIn("publish", resumed["permissions"])
        self.assertEqual(resumed["revision"], 3)
