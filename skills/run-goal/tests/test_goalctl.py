import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock


GOALCTL = Path(__file__).resolve().parents[1] / "scripts" / "goalctl.py"
FAKE = Path(__file__).resolve().parent / "fake_cli.py"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


g, fake = load("goalctl", GOALCTL), load("fake_cli", FAKE)
REAL_RUN = g.run
PASS = [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}]
RUNNING = [{"name": "ci", "status": "IN_PROGRESS", "conclusion": ""}]
FAIL = [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE",
         "detailsUrl": "https://github.com/o/r/actions/runs/7/job/8"}]


def issue(key, depends_on=(), touches=None, criteria=2, **extra):
    return {"key": key, "title": f"area: {key}", "summary": f"Summary {key}", "number": None,
            "acceptance": [{"id": f"AC-{index}", "given": f"{key} given {index}", "when": "it runs",
                            "then": "it works", "check": f"check {index}"} for index in range(1, criteria + 1)],
            "out_of_scope": ["other"], "depends_on": list(depends_on),
            "touches": touches or [f"{key.lower()}.txt"], **extra}


def contract(*issues, **extra):
    if len(issues) > 1:
        extra = {"acceptance": [{"id": "GOAL-1", "given": "all merged", "when": "it runs", "then": "it works",
                                 "check": "run it"}], **extra}
    return {"goal": "demo-goal", "title": "Demo", "outcome": "It works", "repo": "o/r", "base": "main",
            "decisions": [{"id": "D1", "question": "Which?", "answer": "This", "source": "user"}],
            "evidence": ["a.txt:1"], "open_questions": [],
            "permissions": {"issues": True, "push": True, "pr": True, "merge": True, "deploy": False},
            "issues": list(issues) or [issue("A")], **extra}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "o").mkdir()
        self.remote = self.tmp / "o" / "r.git"
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote), cwd=self.tmp)
        self.repo = self.tmp / "repo"
        self.git("clone", "-q", str(self.remote), str(self.repo), cwd=self.tmp)
        (self.repo / "README").write_text("x\n")
        home = self.tmp / "paseo"
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"daemon": {"agentProfiles": [
            {"name": name, "provider": "p", "model": f"model-{name}", "modeId": "auto", "thinkingOptionId": level}
            for name, level in (("planner", "high"), ("worker", "medium"), ("reviewer", "high"))]}}))
        env = {"PASEO_HOME": str(home), "PASEO_AGENT_ID": "lead", "PASEO_WORKSPACE_ID": "w",
               "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig"), "GIT_CONFIG_SYSTEM": "/dev/null"}
        (self.tmp / "gitconfig").write_text("[user]\nname=t\nemail=t@example.invalid\n[init]\ndefaultBranch=main\n")
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("remote", "set-head", "origin", "main")
        self.world = {"agents": [], "lead": [], "issues": [], "prs": [], "merged": [], "calls": [], "script": {},
                      "files": {}, "checks": {"*": PASS}, "deployments": [], "suites": [["github-actions", 2]],
                      "base_checks": [["ci", "success"]], "flows": {"push": [1], "pull_request": [1]},
                      "remote": str(self.remote)}
        self.put()
        self.store = g.Store(self.repo)
        g.write_json(self.store.base / "goal-policy.json", {
            **g.DEFAULT_POLICY, "merge_deploys": "no", "evidence": "docs", "required_checks": ["ci"],
            "settle_seconds": 0})
        launcher = mock.patch.object(g, "launch", lambda *_: {"runner": "test"})
        launcher.start()
        self.addCleanup(launcher.stop)
        commands = mock.patch.object(g, "run", self.run_command)
        commands.start()
        self.addCleanup(commands.stop)

    def run_command(self, args, cwd=None, stdin=None, env=None, check=True):
        if args[0] not in ("gh", "paseo"):
            return REAL_RUN(args, cwd=cwd, stdin=stdin, env=env, check=check)
        code, output, error = fake.call(self.tmp / "world.json", args[0], [str(item) for item in args[1:]], stdin,
                                        os.environ if env is None else env)
        if check and code:
            raise g.Transient(error)
        return subprocess.CompletedProcess(args, code, output, error)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, text=True, capture_output=True,
                              check=True).stdout.strip()

    def put(self):
        (self.tmp / "world.json").write_text(json.dumps(self.world))

    def pull(self):
        self.world = json.loads((self.tmp / "world.json").read_text())
        return self.world

    def change(self, **fields):
        self.pull().update(fields)
        self.put()

    @contextlib.contextmanager
    def in_repo(self):
        before = os.getcwd()
        os.chdir(self.repo)
        try:
            yield
        finally:
            os.chdir(before)

    def call(self, *args, stdin=None, ok=True):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                mock.patch("sys.stdin", io.StringIO(stdin or "")), self.in_repo():
            code = g.main(list(args))
        self.assertEqual(code == 0, ok, errors.getvalue() + output.getvalue())
        return json.loads(output.getvalue()) if ok else errors.getvalue()

    def begin(self, value, script=None, **world):
        self.world.update(script=script or {}, **world)
        self.put()
        draft = self.call("draft", stdin=json.dumps(value))
        if draft["critique"] == "required":
            self.critiqued(draft["digest"])
        self.call("approve", "demo-goal", "--digest", draft["digest"])

    def critiqued(self, digest):
        """Skip the critique, which has its own tests."""
        g.write_json(self.store.dir("demo-goal") / "critique.json", {"digest": digest, "result": {"weak_criteria": []}})

    def tick(self):
        """A new runner for every tick: each step must survive a restart."""
        return g.Runner(self.store, "demo-goal").tick()

    def drive(self, limit=120, until=None):
        for _ in range(limit):
            alive = self.tick()
            if until and until():
                return
            if not alive:
                self.pull()
                return
        events = (self.store.dir("demo-goal") / "events.jsonl").read_text().splitlines()
        self.fail("still running:\n" + "\n".join(events[-6:]))

    def state(self):
        return g.read_json(self.store.dir("demo-goal") / "state.json")

    def phase(self, key):
        return self.state()["issues"][key]["phase"]

    def answer(self, *args):
        self.call("answer", "demo-goal", *args)

    def agents(self, prefix):
        return [agent for agent in self.pull()["agents"] if agent["labels"]["goal-turn"].startswith(prefix)]


class HappyPath(Base):
    def test_one_issue_is_planned_built_reviewed_and_merged_once(self):
        self.begin(contract())
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertEqual([agent["labels"]["goal-turn"] for agent in self.world["agents"]],
                         ["plan-1", "impl-1", "review-1"])
        self.assertEqual([agent["model"] for agent in self.world["agents"]],
                         ["model-planner", "model-worker", "model-reviewer"])
        self.assertEqual((len(self.world["issues"]), len(self.world["prs"]), self.world["merged"]), (1, 1, [100]))
        self.assertIn("Closes #1", self.world["prs"][0]["body"])
        self.assertEqual(len(self.world["lead"]), 1)
        self.assertIn("1 merged, 0 stopped", self.world["lead"][0])
        self.assertIn("a.txt", self.git("ls-tree", "--name-only", "main", cwd=self.remote))
        lease = self.store.base / "issues" / "1.json"
        self.assertIsNone(json.loads(lease.read_text())["lease"])

    def test_criteria_are_identical_everywhere_and_the_reviewer_sees_no_plan(self):
        self.begin(contract())
        self.drive()
        text = g.acceptance_text(issue("A"))
        self.assertIn(text, self.world["issues"][0]["body"])
        for agent in self.world["agents"]:
            self.assertIn(text, agent["prompts"][0])
        review = self.agents("review")[0]["prompts"][0]
        for secret in ("PLAN-SECRET", "IMPL-SECRET", "a.txt:1"):
            self.assertNotIn(secret, review)

    def test_agents_get_no_caller_identity_and_no_publishing_credentials(self):
        self.begin(contract())
        self.drive()
        for agent in self.world["agents"]:
            self.assertIsNone(agent["caller"])
            self.assertEqual(agent["env"]["RAILWAY_TOKEN"], "disabled")
            self.assertEqual(agent["env"]["GIT_SSH_COMMAND"], "false")
            self.assertEqual(list(Path(agent["env"]["GH_CONFIG_DIR"]).iterdir()), [])
            result = subprocess.run(["git", "push", "origin", "HEAD:refs/heads/x"], cwd=self.repo,
                                    env={**os.environ, **agent["env"]}, capture_output=True)
            self.assertNotEqual(result.returncode, 0)

    def test_existing_issue_is_used(self):
        self.begin(contract(issue("A", number=1)), issues=[{"number": 1, "body": "old", "state": "OPEN"}])
        self.drive()
        self.assertNotIn("issue create", self.world["calls"])
        self.assertEqual(self.phase("A"), "merged")


class Scheduling(Base):
    def test_independent_issues_overlap_in_time_and_a_dependent_starts_from_the_merge(self):
        self.begin(contract(issue("A"), issue("B"), issue("C", depends_on=["A"])))
        self.drive(until=lambda: self.phase("A") == self.phase("B") == "implement")
        self.assertEqual(self.phase("C"), "waiting")
        self.drive()
        self.assertEqual({self.phase(key) for key in "ABC"}, {"merged"})
        merge = next(pr["merge"] for pr in self.world["prs"] if "demo-goal:A" in pr["body"])
        tree = self.state()["issues"]["C"]["worktree"]
        self.git("merge-base", "--is-ancestor", merge, "HEAD", cwd=tree)

    def test_shared_paths_run_one_after_another(self):
        self.begin(contract(issue("A", touches=["src/**"]), issue("B", touches=["src/app.txt"])))
        for _ in range(60):
            alive = self.tick()
            phases = {self.phase("A"), self.phase("B")}
            self.assertFalse(phases <= g.ACTIVE, phases)
            if not alive:
                break
        self.assertEqual({self.phase("A"), self.phase("B")}, {"merged"})

    def test_overlap_found_by_the_plan_waits_and_is_planned_again(self):
        self.begin(contract(issue("A"), issue("B")), files={"A": ["shared.txt"], "B": ["shared.txt"]})
        self.drive()
        self.assertEqual({self.phase("A"), self.phase("B")}, {"merged"})
        self.assertEqual(len([agent for agent in self.agents("plan") if agent["labels"]["goal-issue"] == "B"]), 2)
        self.assertIn("A impl-1\nB impl-1", self.git("show", "main:shared.txt", cwd=self.remote))

    def test_at_most_three_run_at_once(self):
        self.begin(contract(*[issue(key) for key in "ABCDE"]))
        self.drive(until=lambda: self.assertLessEqual(
            sum(item["phase"] in g.ACTIVE for item in self.state()["issues"].values()), g.MAX_PARALLEL))
        self.assertEqual(len(self.world["merged"]), 5)


class Review(Base):
    BLOCK = {"verdict": "FAIL", "blocking": [{"path": "a.txt", "line": 1, "scenario": "BOOM", "criterion": "AC-2"}],
             "criteria": [{"id": "AC-1", "status": "pass"}, {"id": "AC-2", "status": "fail"}]}

    def test_failed_review_goes_to_the_same_worker_and_merges_without_rereview(self):
        self.begin(contract(), {"A/review-1": {"value": self.BLOCK}})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        worker, = self.agents("impl")
        self.assertEqual(worker["thinking"], "medium")
        self.assertIn("BOOM", worker["prompts"][1])
        self.assertEqual(len(self.agents("review")), 1)
        self.assertEqual(self.state()["issues"]["A"]["sha"], self.world["prs"][0]["head"])

    def test_failure_without_a_new_commit_asks_before_merge_and_never_auto_merges(self):
        for choice, expected, merged in (("--deny", "stopped", []), ("--allow", "merged", [100])):
            with self.subTest(choice=choice):
                self.begin_again()
                self.begin(contract(), {"A/review-1": {"value": self.BLOCK}, "A/impl-2": {"noop": True}})
                self.drive()
                self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
                self.assertIn("made no new commit", self.state()["questions"][0]["text"])
                self.answer("Q1", choice)
                self.drive()
                self.assertEqual((self.phase("A"), self.world["merged"]), (expected, merged))

    def test_two_repairs_one_new_plan_then_the_chain_stops(self):
        script = {"A/review-1": {"value": self.BLOCK}, "A/review-2": {"value": self.BLOCK}}
        checks = {"*": PASS, "A@3": FAIL, "A@4": FAIL}
        self.begin(contract(issue("A"), issue("B", depends_on=["A"]), issue("C")), script, checks=checks)
        self.drive()
        self.assertEqual([self.phase(key) for key in "ABC"], ["stopped", "stopped", "merged"])
        mine = [agent for agent in self.world["agents"] if agent["labels"]["goal-issue"] == "A"]
        self.assertEqual([agent["labels"]["goal-turn"] for agent in mine],
                         ["plan-1", "impl-1", "review-1", "plan-2", "review-2"])
        self.assertIn("FAILED-LOG-TAIL", mine[3]["prompts"][0])
        self.assertEqual(len(mine[1]["prompts"]), 4)

    def test_pass_without_evidence_is_not_accepted(self):
        bare = {"value": {"criteria": [{"id": "AC-1", "status": "pass", "evidence": " "},
                                       {"id": "AC-2", "status": "pass", "evidence": "ran"}]}}
        self.begin(contract(), {"A/review-1": bare})
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.assertIn("needs evidence", self.agents("review")[0]["prompts"][1])

    def test_unverified_or_missing_criterion_blocks(self):
        for criteria in ([{"id": "AC-1", "status": "pass"}, {"id": "AC-2", "status": "unverified"}],
                         [{"id": "AC-1", "status": "pass"}]):
            with self.subTest(criteria=criteria):
                self.begin_again()
                self.begin(contract(), {"A/review-1": {"value": {"criteria": criteria}}})
                self.drive()
                self.assertEqual(len(self.agents("review")), 1)
                self.assertEqual(self.phase("A"), "merged")
                self.assertIn("AC-2 is unverified", self.agents("impl")[0]["prompts"][1])

    def begin_again(self):
        self.doCleanups()
        self.setUp()

    def test_review_of_another_commit_is_rejected(self):
        self.begin(contract(), {"A/review-1": {"value": {"sha": "0" * 40}}})
        self.drive()
        self.assertEqual(self.phase("A"), "question")
        self.assertEqual(self.world["merged"], [])


    def test_review_runs_while_ci_runs_and_its_findings_do_not_wait_for_ci(self):
        self.begin(contract(), {"A/review-1": {"value": self.BLOCK}}, checks={"*": RUNNING})
        self.drive(until=lambda: self.phase("A") == "ci")
        self.assertIn("BOOM", self.agents("impl")[0]["prompts"][1])
        self.assertEqual((len(self.agents("review")), self.pull()["merged"]), (1, []))
        self.change(checks={"*": PASS})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")

    def test_red_ci_joins_the_repair_of_a_failed_review(self):
        self.begin(contract(), {"A/review-1": {"value": self.BLOCK}}, checks={"*": PASS, "A@2": FAIL})
        self.drive()
        worker, = self.agents("impl")
        self.assertEqual((self.phase("A"), len(worker["prompts"])), ("merged", 2))
        self.assertIn("BOOM", worker["prompts"][1])
        self.assertIn("FAILED-LOG-TAIL", worker["prompts"][1])

    def test_network_error_after_the_review_does_not_repeat_it(self):
        self.begin(contract())
        self.drive(until=lambda: self.agents("review"))
        self.change(fail=["gh pr"])
        self.tick()
        self.assertEqual((self.phase("A"), self.state()["issues"]["A"]["errors"]), ("review", 1))
        self.change(fail=[])
        later = g.time.time() + 600
        with mock.patch.object(g.time, "time", lambda: later):
            self.drive()
        self.assertEqual((self.phase("A"), len(self.agents("review"))), ("merged", 1))


class Gates(Base):
    def test_ci_failure_is_repaired_with_its_log_and_merges_without_rereview(self):
        self.begin(contract(), checks={"*": PASS, "A@3": FAIL})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertIn("FAILED-LOG-TAIL", self.agents("impl")[0]["prompts"][1])
        self.assertEqual(len(self.agents("review")), 1)
        item = self.state()["issues"]["A"]
        self.assertEqual(item["sha"], self.world["prs"][0]["head"])

    def test_missing_or_pending_required_check_waits(self):
        for checks in ([], RUNNING, [{"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                       [{"name": "ci", "status": "COMPLETED", "conclusion": "SKIPPED"}]):
            with self.subTest(checks=checks):
                self.doCleanups()
                self.setUp()
                self.begin(contract(), checks={"*": checks})
                for _ in range(15):
                    self.assertTrue(self.tick())
                self.assertEqual(self.phase("A"), "ci")
                self.assertEqual(self.pull()["merged"], [])

    def test_cancelled_ci_asks_instead_of_changing_code(self):
        self.begin(contract(), checks={"*": [{"name": "ci", "status": "COMPLETED", "conclusion": "CANCELLED"}]})
        self.drive()
        self.assertEqual(self.phase("A"), "question")
        self.assertEqual(len(self.agents("impl")[0]["prompts"]), 1)

    def test_ci_that_turns_red_before_the_merge_blocks_it(self):
        self.begin(contract(), checks={"*": PASS, "A@4": FAIL})
        self.drive()
        self.assertEqual(self.phase("A"), "question")
        self.assertEqual(self.world["merged"], [])

    def test_unknown_merge_policy_asks_first(self):
        g.write_json(self.store.base / "goal-policy.json", {**g.DEFAULT_POLICY, "settle_seconds": 0})
        self.begin(contract())
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("merged", [100]))

    def test_declined_merge_stops_the_chain(self):
        g.write_json(self.store.base / "goal-policy.json", {**g.DEFAULT_POLICY, "merge_deploys": "yes"})
        self.begin(contract(issue("A"), issue("B", depends_on=["A"])))
        self.drive()
        self.answer("Q1", "--deny")
        self.drive()
        self.assertEqual([self.phase("A"), self.phase("B"), self.world["merged"]], ["stopped", "stopped", []])

    def test_retry_of_another_merge_problem_does_not_approve_the_merge(self):
        g.write_json(self.store.base / "goal-policy.json", {**g.DEFAULT_POLICY, "settle_seconds": 0})
        self.begin(contract(), checks={"*": PASS, "A@4": FAIL})
        self.drive()
        self.assertIsNone(self.state()["questions"][0]["grant"])
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.assertEqual(self.state()["questions"][1]["grant"], "merge")

    def test_changed_pr_head_is_not_merged(self):
        self.begin(contract())
        self.drive(until=lambda: self.phase("A") == "merge")
        self.pull()["prs"][0]["force_head"] = "f" * 40
        self.put()
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))

    def test_merge_made_elsewhere_at_an_unreviewed_commit_is_reported(self):
        self.begin(contract(issue("A"), issue("B", depends_on=["A"])))
        self.drive(until=lambda: self.phase("A") == "merge")
        self.pull()["prs"][0].update(state="MERGED", head="f" * 40, merge="e" * 40)
        self.put()
        self.drive()
        self.assertEqual([self.phase("A"), self.phase("B")], ["question", "waiting"])

    def test_next_merge_waits_for_the_deployment_check_of_the_previous_one(self):
        policy = g.read_json(self.store.base / "goal-policy.json")
        g.write_json(self.store.base / "goal-policy.json", {**policy, "settle_seconds": 900})
        self.begin(contract(issue("A"), issue("B")))
        for _ in range(20):
            self.assertTrue(self.tick())
        self.assertEqual({self.phase("A"), self.phase("B")}, {"verify", "merge"})
        self.assertEqual(len(self.pull()["merged"]), 1)

    def test_deployment_trace_pauses_the_remaining_merges(self):
        for traces in ({"deployments": [{"environment": "production"}]}, {"suites": [["railway-app", 1]]}):
            for choice, expected in (("--allow", "merged"), ("--deny", "stopped")):
                with self.subTest(traces=traces, choice=choice):
                    self.doCleanups()
                    self.setUp()
                    self.begin(contract(issue("A"), issue("B", depends_on=["A"])), **traces)
                    self.drive()
                    self.assertEqual([self.phase("A"), self.phase("B")], ["merged", "waiting"])
                    self.assertTrue(self.state()["halted"])
                    self.change(deployments=[], suites=[])
                    self.answer("Q1", choice)
                    self.drive()
                    self.assertEqual(self.phase("B"), expected)

    def test_app_suite_without_check_runs_is_not_a_deployment(self):
        self.begin(contract(), suites=[["github-actions", 2], ["railway-app", 0]])
        self.drive()
        self.assertIsNone(self.state()["halted"])


class BaseBranch(Base):
    def test_red_base_after_a_merge_pauses_the_rest(self):
        for value in ("failure", "cancelled"):
            for choice, expected in (("--allow", "merged"), ("--deny", "stopped")):
                with self.subTest(value=value, choice=choice):
                    self.doCleanups()
                    self.setUp()
                    self.begin(contract(issue("A"), issue("B", depends_on=["A"])), base_checks=[["ci", value]])
                    self.drive()
                    self.assertEqual([self.phase("A"), self.phase("B")], ["merged", "waiting"])
                    self.assertIn("main CI did not pass", self.state()["halted"])
                    self.assertEqual(len(self.state()["questions"]), 1)
                    self.change(base_checks=[["ci", "success"]])
                    self.answer("Q1", choice)
                    self.drive()
                    self.assertEqual(self.phase("B"), expected)

    def test_running_base_checks_hold_the_dependent(self):
        for world in ({"base_checks": [["ci", None]]}, {"suite_status": "in_progress"}):
            with self.subTest(world=world):
                self.doCleanups()
                self.setUp()
                self.begin(contract(issue("A"), issue("B", depends_on=["A"])),
                           flows={"push": [1, 2], "pull_request": [1]}, **world)
                for _ in range(20):
                    self.assertTrue(self.tick())
                self.assertEqual([self.phase("A"), self.phase("B")], ["verify", "waiting"])
                self.change(base_checks=[["ci", "success"]], suite_status="completed")
                self.drive()
                self.assertEqual([self.phase("A"), self.phase("B")], ["merged", "merged"])

    def test_base_checks_that_only_repeat_the_pr_are_not_awaited(self):
        self.begin(contract(), base_checks=[["ci", None]], suite_status="in_progress")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertIn("same content", self.call("report", "demo-goal")["issues"]["A"]["base_ci"])

    def test_base_checks_repeat_pr_works_after_a_repaired_commit(self):
        self.begin(contract(), {"A/review-1": {"value": Review.BLOCK}},
                   base_checks=[["ci", None]], suite_status="in_progress")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertIn("same content", self.call("report", "demo-goal")["issues"]["A"]["base_ci"])

    def test_base_checks_that_may_add_something_are_awaited(self):
        skipped = [{"name": "deploy", "status": "COMPLETED", "conclusion": "SKIPPED"}]
        cases = {"workflow": {"flows": {"push": [1, 2], "pull_request": [1]}},
                 "no workflow yet": {"flows": {"push": [], "pull_request": [1]}},
                 "skipped job": {"checks": {"*": PASS + skipped}},
                 "other check": {"base_checks": [["ci", None], ["deploy", None]]}, "other content": {}}
        for name, world in cases.items():
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self.begin(contract(), **{"base_checks": [["ci", None]], **world})
                if name == "other content":
                    self.drive(until=lambda: self.phase("A") == "merge")
                    BaseChanges.push_main(self, "other.txt", "x\n")
                for _ in range(12):
                    self.assertTrue(self.tick())
                self.assertEqual(self.phase("A"), "verify")

    def test_base_without_checks_is_reported_and_does_not_block(self):
        self.begin(contract(), base_checks=[])
        self.drive()
        report = self.call("report", "demo-goal")["issues"]["A"]
        self.assertEqual((report["phase"], report["base_ci"]), ("merged", "not run: ci"))

    def test_each_goal_wide_pause_needs_its_own_answer(self):
        self.begin(contract(issue("A"), issue("B", depends_on=["A"])), base_checks=[["ci", "failure"]],
                   deployments=[{"environment": "production"}])
        self.drive()
        self.assertEqual(len(self.state()["questions"]), 2)
        self.change(base_checks=[["ci", "success"]], deployments=[])
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual(self.phase("B"), "waiting")
        self.assertIn("main CI did not pass", self.state()["halted"])
        self.answer("Q2", "--allow")
        self.drive()
        self.assertEqual(self.phase("B"), "merged")


class DiffRisks(Base):
    def seed(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "seed")
        self.git("push", "-q", "origin", "HEAD:main")

    def test_repository_without_required_checks_asks_before_the_merge(self):
        policy = g.read_json(self.store.base / "goal-policy.json")
        g.write_json(self.store.base / "goal-policy.json", {**policy, "required_checks": []})
        self.assertTrue(self.call("draft", stdin=json.dumps(contract()))["warnings"])
        self.begin(contract())
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.assertIn("no required CI check", self.state()["questions"][0]["text"])
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")

    def test_ci_and_data_paths_outside_the_contract_need_the_user(self):
        for name in (".github/workflows/ci.yml", "db/migrations/2.sql"):
            folder = name.rsplit("/", 1)[0]
            for touches, asked in (["**"], True), ([f"{folder}/**"], False):
                with self.subTest(name=name, touches=touches):
                    self.doCleanups()
                    self.setUp()
                    self.begin(contract(issue("A", touches=touches)), files={"A": [name]})
                    self.drive()
                    self.assertEqual(self.phase("A"), "question" if asked else "merged")
                    if asked:
                        self.assertEqual(self.world["merged"], [])
                        self.assertIn(name, self.state()["questions"][0]["text"])
                        self.answer("Q1", "--allow")
                        self.drive()
                        self.assertEqual(self.phase("A"), "merged")

    def test_reviewer_must_pass_each_runner_check(self):
        silent = {"value": {"criteria": [{"id": "AC-1", "status": "pass", "evidence": "ran"},
                                         {"id": "AC-2", "status": "pass", "evidence": "ran"}]}}
        self.begin(contract(), {"A/impl-1": {"file": "src/authGuard.py"}, "A/review-1": silent})
        self.drive()
        prompt = self.agents("review")[0]["prompts"][0]
        self.assertIn("- RISK-GUARD\n", prompt)
        self.assertIn("- RISK-SCOPE\n", prompt)
        self.assertIn("RISK-GUARD is unverified", self.agents("impl")[0]["prompts"][1])
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.assertIn("RISK-GUARD", self.state()["questions"][0]["text"])
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")

    def test_lost_tests_are_flagged_without_any_report(self):
        cases = ({"delete": "tests/test_a.py"}, {"file": "tests/test_a.py", "content": "@unittest.skip('x')\n"},
                 {"file": "tests/test_new.py", "content": "it.only('x')\n"})
        for act in cases:
            with self.subTest(act=act):
                self.doCleanups()
                self.setUp()
                self.seed("tests/test_a.py", "def test_a(): assert 1\n")
                self.begin(contract(issue("A", touches=["a.txt", "tests/**"])), {"A/impl-1": act})
                self.drive()
                self.assertIn("- RISK-TESTS\n", self.agents("review")[0]["prompts"][0])
                self.assertEqual(self.phase("A"), "merged")

    def test_added_test_is_not_flagged(self):
        self.seed("tests/test_a.py", "def test_a(): assert 1\n")
        self.begin(contract(issue("A", touches=["tests/"])),
                   {"A/impl-1": {"file": "tests/test_a.py", "content": "def test_b(): assert 2\n"}})
        self.drive()
        self.assertNotIn("- RISK-", self.agents("review")[0]["prompts"][0])

    def test_passed_check_asks_before_merge_only_when_a_repair_touches_its_paths(self):
        fail = {"value": {"verdict": "FAIL", "blocking": [{"path": "a.txt", "line": 1, "scenario": "bad"}]}}
        for repaired, asked in (("a.txt", False), ("auth.py", True)):
            with self.subTest(repaired=repaired):
                self.doCleanups()
                self.setUp()
                self.begin(contract(issue("A", touches=["a.txt", "auth.py"])),
                           {"A/impl-1": {"file": "auth.py"}, "A/review-1": fail, "A/impl-2": {"file": repaired}})
                self.drive()
                self.assertEqual(len(self.agents("review")), 1)
                self.assertEqual(self.phase("A"), "question" if asked else "merged")
                if asked:
                    self.assertEqual(self.world["merged"], [])
                    self.assertIn("RISK-GUARD", self.state()["questions"][0]["text"])
                    self.assertEqual(self.state()["questions"][0]["category"], "security")
                    self.answer("Q1", "--allow")
                    self.drive()
                    self.assertEqual(self.phase("A"), "merged")

    def test_failed_check_is_dropped_when_the_repair_removes_its_cause(self):
        fail = {"value": {"verdict": "FAIL", "criteria": [
            {"id": "AC-1", "status": "pass", "evidence": "ran"}, {"id": "AC-2", "status": "pass", "evidence": "ran"},
            {"id": "RISK-SCOPE", "status": "fail"}]}}
        self.begin(contract(), {"A/impl-1": {"file": "extra.txt"}, "A/review-1": fail,
                                "A/impl-2": {"delete": "extra.txt"}})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertNotIn("RISK-SCOPE", self.state()["issues"]["A"]["criteria"])
        self.assertEqual(len(self.agents("review")), 1)

    def test_repair_that_weakens_tests_asks_before_merge(self):
        cases = (
            ("after_review_delete", {"A/review-1": {"value": Review.BLOCK}}, {"*": PASS}, {"delete": "tests/test_a.py"}),
            ("after_ci_skip", {}, {"*": PASS, "A@3": FAIL}, {"file": "tests/test_a.py", "content": "@unittest.skip('x')\n"}),
        )
        for name, script, checks, repair_act in cases:
            with self.subTest(name=name):
                self.doCleanups()
                self.setUp()
                self.seed("tests/test_a.py", "def test_a(): assert 1\n")
                self.begin(contract(issue("A", touches=["a.txt", "tests/**"])),
                           {**script, "A/impl-2": repair_act}, checks=checks)
                self.drive()
                self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
                self.assertIn("RISK-TESTS", self.state()["questions"][0]["text"])
                self.answer("Q1", "--deny")
                self.drive()
                self.assertEqual((self.phase("A"), self.world["merged"]), ("stopped", []))

    def test_repair_that_deletes_branch_added_test_asks_before_merge(self):
        self.begin(contract(issue("A", touches=["a.txt", "tests/**"])),
                   {"A/impl-1": {"file": "tests/test_new.py", "content": "def test_new(): assert 1\n"},
                    "A/review-1": {"value": Review.BLOCK},
                    "A/impl-2": {"delete": "tests/test_new.py", "file": "a.txt", "content": "fixed\n"}})
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.assertIn("RISK-TESTS", self.state()["questions"][0]["text"])

    def test_repair_adding_regression_test_to_passed_risk_tests_auto_merges(self):
        self.seed("tests/test_a.py", "def test_old(): assert 1\n")
        fail = {"value": {"verdict": "FAIL", "blocking": [{"path": "a.txt", "line": 1, "scenario": "bad"}],
                          "criteria": [{"id": "AC-1", "status": "pass"}, {"id": "AC-2", "status": "fail"},
                                       {"id": "RISK-TESTS", "status": "pass"}]}}
        self.begin(contract(issue("A", touches=["a.txt", "tests/**"])),
                   {"A/impl-1": {"file": "tests/test_a.py", "overwrite": True, "content": "def test_new(): assert 1\n"},
                    "A/review-1": fail,
                    "A/impl-2": {"file": "tests/test_a.py", "content": "def test_reg(): assert 2\n"}})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertEqual(self.state()["questions"], [])

    def test_path_rules(self):
        for pattern, path, expected in (("src/", "src/a.py", True), ("src/*.py", "src/a.js", False),
                                        ("**/a.py", "a.py", True), ("app/[id]/**", "app/[id]/page.tsx", True),
                                        ("app/[id].tsx", "app/[id].tsx", True), ("src/a.py", "src/a.pyc", False)):
            self.assertEqual(g.covered(pattern, path), expected, (pattern, path))
        for path, expected in (("src/authGuard.ts", True), ("src/HTTPAuth.go", True), ("src/author.py", False),
                               ("docs/auth.md", False), ("tests/test_auth.py", False)):
            self.assertEqual(g.guarded(path), expected, path)
        self.assertEqual(g.undeclared(["a.txt"], ["tests/migrations/1.py", "docs/migrations/1.md"]), [])


class Critique(Base):
    def draft(self, *issues, **extra):
        return self.call("draft", stdin=json.dumps({**contract(*(issues or (issue("A"), issue("B")))), **extra}))

    def critique(self, *args):
        for _ in range(5):
            result = self.call("critique", "demo-goal", "--wait", "0", *args)
            if result["critique"] == "done":
                return result
        self.fail("still running")

    def test_single_issue_can_be_approved_without_critique(self):
        draft = self.call("draft", stdin=json.dumps(contract()))
        self.assertEqual(draft["critique"], "optional")
        self.call("approve", "demo-goal", "--digest", draft["digest"])
        self.drive()
        self.assertEqual((self.phase("A"), self.agents("critique")), ("merged", []))

    def test_approval_needs_a_critique_by_another_session(self):
        question = {"question": "Keep old rows?", "why": "lost", "options": ["yes"], "recommendation": "yes"}
        self.change(script={"contract/critique-1": {"value": {"missing_decisions": [question]}}})
        draft = self.draft()
        self.assertEqual(draft["critique"], "required")
        self.assertIn("run `critique", self.call("approve", "demo-goal", "--digest", draft["digest"], ok=False))
        self.assertEqual(self.critique()["missing_decisions"], [question])
        agent = self.pull()["agents"][0]
        self.assertEqual(agent["model"], "model-planner")
        self.assertEqual(agent["env"]["GH_TOKEN"], "")
        self.assertIn('"outcome": "It works"', agent["prompts"][0])
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)
        # The corrected draft needs no second session.
        self.assertEqual(self.draft(title="Fixed")["critique"], "done on an earlier draft")
        self.call("approve", "demo-goal", "--digest", self.draft(title="Fixed")["digest"])
        self.drive()
        self.assertEqual([self.phase("A"), self.phase("B")], ["merged", "merged"])

    def test_waiting_again_continues_the_same_session(self):
        self.change(hold=True)
        self.draft()
        for _ in range(3):
            self.assertEqual(self.call("critique", "demo-goal", "--wait", "0")["critique"], "running")
        self.assertEqual(len(self.pull()["agents"]), 1)
        # A new draft replaces the running session and still needs a result.
        draft = self.draft(title="Other")
        self.call("critique", "demo-goal", "--wait", "0")
        self.assertEqual([agent["archived"] for agent in self.pull()["agents"]], [True, False])
        self.call("approve", "demo-goal", "--digest", draft["digest"], ok=False)

    def test_unusable_critique_can_be_run_again(self):
        self.change(script={"contract/critique-1": {"text": "no"}})
        self.draft()
        for _ in range(6):
            with contextlib.suppress(AssertionError):
                self.critique()
                break
        self.assertEqual(len(self.pull()["agents"]), 2)


class GoalCheck(Base):
    PAIR = (issue("A"), issue("B", depends_on=["A"]))

    def test_several_issues_need_goal_criteria(self):
        value = contract(*self.PAIR)
        del value["acceptance"]
        self.assertIn("goal.acceptance", self.call("draft", stdin=json.dumps(value), ok=False))

    def test_one_issue_is_proven_by_its_own_review(self):
        criteria = contract(*self.PAIR)["acceptance"]
        self.assertIn("two or more", self.call("draft", stdin=json.dumps(contract(acceptance=criteria)), ok=False))
        self.begin(contract(acceptance=[]))
        self.drive()
        self.assertEqual((self.agents("goal"), self.state()["check"]["result"]), ([], "not needed"))

    def test_agents_know_which_tests_ci_already_runs(self):
        for base_checks, known in ([["ci", "success"]], True), ([], False):
            with self.subTest(base_checks=base_checks):
                self.doCleanups()
                self.setUp()
                self.begin(contract(*self.PAIR), base_checks=base_checks)
                self.drive()
                for name in ("plan", "impl", "review"):
                    self.assertIn("gate the merge: `ci`.", self.agents(name)[0]["prompts"][0])
                self.assertIn(f"on this content: {'`ci`' if known else 'none'}.", self.agents("goal")[0]["prompts"][0])

    def test_final_base_is_checked_by_a_new_reviewer(self):
        self.begin(contract(*self.PAIR))
        self.drive()
        (agent,) = self.agents("goal")
        main = self.git("rev-parse", "main", cwd=self.remote)
        self.assertEqual(agent["model"], "model-reviewer")
        self.assertIn(main, agent["prompts"][0])
        self.assertNotIn("SECRET", agent["prompts"][0])
        check = self.call("report", "demo-goal")["goal_check"]
        self.assertEqual((check["result"], check["sha"], check["criteria"]), ("pass", main, {"GOAL-1": "pass"}))
        self.assertIn("deployment needs their approval", self.world["lead"][-1])
        self.assertEqual(self.state()["phase"], "done")
        self.assertNotIn("goal-demo-goal", self.git("worktree", "list"))

    def test_unmet_goal_is_reported_and_an_amendment_checks_it_again(self):
        defect = {"path": "a.txt", "line": 1, "scenario": "A ignores B"}
        cases = (({"verdict": "FAIL", "blocking": [defect]}, "fail"),
                 ({"criteria": []}, "unverified"),
                 ({"verdict": "PASS", "blocking": [defect]}, "fail"),
                 ({"sha": "0" * 40}, "unverified"))
        for value, expected in cases:
            with self.subTest(value=value):
                self.doCleanups()
                self.setUp()
                self.begin(contract(*self.PAIR), {"goal/goal-1": {"value": value}})
                self.drive()
                self.assertEqual(self.call("status", "demo-goal")["goal_check"], expected)
                self.assertIn("do not offer deployment", self.world["lead"][-1])
                self.change(script={})
                draft = self.call("draft", "--amend", stdin=json.dumps(contract(*self.PAIR, issue("C"))))
                self.call("approve", "demo-goal", "--digest", draft["digest"])
                self.drive()
                self.assertEqual(self.phase("C"), "merged")
                self.assertEqual(self.call("status", "demo-goal")["goal_check"], "pass")
                self.assertEqual(len(self.agents("goal")), 2)
                self.assertIn("deployment needs their approval", self.world["lead"][-1])

    def test_incomplete_or_paused_goal_is_not_checked(self):
        self.begin(contract(*self.PAIR), {"B/plan-1": {"value": {"contradictions": ["no"]}}})
        self.drive()
        self.call("stop", "demo-goal")
        state = self.state()
        state["issues"]["B"]["phase"] = "stopped"
        g.write_json(self.store.dir("demo-goal") / "state.json", state)
        self.drive()
        self.assertEqual(self.state()["check"]["result"], "not run: B stopped")
        for choice, expected in (("--allow", "pass"), ("--deny", "not run: declined by the user")):
            with self.subTest(choice=choice):
                self.doCleanups()
                self.setUp()
                self.begin(contract(*self.PAIR))
                self.drive(until=lambda: self.phase("B") == "merge")
                self.change(base_checks=[["ci", "failure"]])
                self.drive()
                self.assertEqual((self.agents("goal"), self.state()["phase"]), ([], "running"))
                self.answer("Q1", choice)
                self.drive()
                self.assertEqual((self.state()["check"]["result"], self.state()["phase"]), (expected, "done"))


class Decisions(Base):
    CRITICAL = {"category": "privacy_legal", "question": "Store the address?", "options": ["yes", "no"],
                "recommendation": "no"}

    def test_critical_decision_pauses_only_its_issue_and_the_answer_reaches_everyone(self):
        self.begin(contract(issue("A"), issue("B")), {"A/plan-1": {"value": {"decisions": [self.CRITICAL]}}})
        self.drive()
        self.assertEqual([self.phase("A"), self.phase("B")], ["question", "merged"])
        self.assertIn("Store the address?", self.world["lead"][0])
        self.answer("Q1", "--text", "never store it")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        for agent in self.world["agents"]:
            if agent["labels"]["goal-issue"] == "A" and agent["labels"]["goal-turn"] != "plan-1":
                self.assertIn("never store it", agent["prompts"][0])

    def test_ordinary_decision_is_logged_for_the_report(self):
        normal = {"category": "normal", "question": "Cache?", "choice": "no cache"}
        self.begin(contract(), {"A/plan-1": {"value": {"decisions": [normal]}}})
        self.drive()
        self.assertEqual(self.call("report", "demo-goal")["issues"]["A"]["auto_decisions"], ["Cache? -> no cache"])
        self.assertEqual(self.state()["questions"], [])

    def test_contradiction_asks_the_user(self):
        self.begin(contract(), {"A/plan-1": {"value": {"contradictions": ["AC-1 is impossible"]}}})
        self.drive()
        self.assertEqual(self.state()["questions"][0]["category"], "contract_change")
        self.assertEqual(self.agents("impl"), [])

    def test_blocked_worker_consults_the_planner_first(self):
        blocked = {"status": "blocked", "question": {"category": "normal", "question": "Which helper?"}}
        self.begin(contract(), {"A/impl-1": {"noop": True, "value": blocked}})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertIn("Which helper?", self.agents("plan-2")[0]["prompts"][0])
        self.assertEqual(len(self.agents("impl")), 1)
        self.assertEqual(self.state()["questions"], [])

    def test_reviewer_critical_decision_is_asked_before_merge(self):
        self.begin(contract(), {"A/review-1": {"value": {"decisions": [self.CRITICAL]}}})
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.answer("Q1", "--text", "fine")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")

    def test_plan_asks_user_for_product_behavior_and_rollout_decisions(self):
        for category in ("product_behavior", "rollout"):
            with self.subTest(category=category):
                self.doCleanups()
                self.setUp()
                decision = {"category": category, "question": "Reset invalid filter?",
                            "reason": "changes what users see after reload",
                            "options": ["reset silently", "show toast and reset"],
                            "recommendation": "show toast and reset"}
                self.begin(contract(), {"A/plan-1": {"value": {"decisions": [decision]}}})
                self.drive()
                self.assertEqual((self.phase("A"), self.agents("impl")), ("question", []))
                status = self.call("status", "demo-goal")["questions"][0]
                self.assertEqual(status["category"], category)
                self.assertIn("Why: changes what users see after reload", status["text"])
                self.assertEqual(status["options"], ["reset silently", "show toast and reset"])
                self.assertEqual(status["recommendation"], "show toast and reset")
                self.answer("Q1", "--text", "show toast and reset")
                self.drive()
                self.assertEqual(self.phase("A"), "merged")
                for agent in self.world["agents"]:
                    if agent["labels"]["goal-turn"] != "plan-1":
                        self.assertIn("show toast and reset", agent["prompts"][0])

    def test_plan_critical_decision_without_options_or_recommendation_is_nudged(self):
        base = {"summary": "", "files": [], "steps": [], "verify": [], "contradictions": []}
        bare = {"category": "product_behavior", "question": "Reset?", "options": ["only one"], "recommendation": "x"}
        no_rec = {"category": "product_behavior", "question": "Reset?", "options": ["a", "b"], "recommendation": ""}
        self.assertIn("two concrete options", g.reply_problem("plan", {**base, "decisions": [bare]}))
        self.assertIn("recommendation", g.reply_problem("plan", {**base, "decisions": [no_rec]}))
        valid = {"category": "product_behavior", "question": "Reset?", "options": ["a", "b"], "recommendation": "a"}
        self.begin(contract(), {"A/plan-1/0": {"value": {"decisions": [bare]}},
                                "A/plan-1/1": {"value": {"decisions": [valid]}}})
        self.drive()
        self.assertEqual(self.phase("A"), "question")
        self.assertIn("two concrete options", self.agents("plan-1")[0]["prompts"][1])
        self.assertEqual(self.state()["questions"][0]["options"], ["a", "b"])

    def test_multiple_plan_decisions_keep_their_own_options_and_wait_for_all_answers(self):
        d1 = {"category": "product_behavior", "question": "Empty query?", "reason": "UX differs",
              "options": ["all items", "empty list"], "recommendation": "all items"}
        d2 = {"category": "rollout", "question": "Behind feature flag?", "reason": "staged release",
              "options": ["flag on", "direct"], "recommendation": "flag on"}
        normal = {"category": "normal", "question": "Helper name?", "choice": "parse"}
        self.begin(contract(), {"A/plan-1": {"value": {"decisions": [d1, d2, normal]}}})
        self.drive()
        self.assertEqual((self.phase("A"), self.agents("impl")), ("question", []))
        qs = self.call("status", "demo-goal")["questions"]
        self.assertEqual([q["id"] for q in qs], ["Q1", "Q2"])
        self.assertEqual(qs[0]["options"], ["all items", "empty list"])
        self.assertEqual(qs[1]["options"], ["flag on", "direct"])
        self.answer("Q1", "--text", "all items")
        self.drive()
        self.assertEqual((self.phase("A"), self.agents("impl")), ("question", []))
        self.answer("Q2", "--text", "flag on")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertEqual(self.call("report", "demo-goal")["issues"]["A"]["auto_decisions"], [])
        for agent in self.world["agents"]:
            if agent["labels"]["goal-turn"] != "plan-1":
                self.assertIn("all items", agent["prompts"][0])
                self.assertIn("flag on", agent["prompts"][0])


class Environment(Base):
    """A check that cannot run here is a question for the lead, never a defect in the code."""
    NO_DB = {"id": "AC-2", "status": "environment", "evidence": "no PostgreSQL on port 5432"}

    def test_review_without_its_environment_asks_and_retries_review(self):
        for verdict in ("PASS", "FAIL"):
            with self.subTest(verdict=verdict):
                self.doCleanups()
                self.setUp()
                self.begin(contract(), {"A/review-1": {"value": {"verdict": verdict, "criteria": [
                    {"id": "AC-1", "status": "pass"}, self.NO_DB]}}})
                self.drive()
                self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
                self.assertIn("no PostgreSQL on port 5432", self.world["lead"][0])
                self.assertEqual((len(self.agents("impl")[0]["prompts"]), len(self.agents("plan"))), (1, 1))
                self.answer("Q1", "--allow")
                self.drive()
                self.assertEqual(self.phase("A"), "merged")
                self.assertEqual(len(self.agents("impl")[0]["prompts"]), 1)
                self.assertEqual(len(self.agents("review")), 2)
                self.assertIn("- AC-2\n", self.agents("review")[1]["prompts"][0])
                entry = self.call("report", "demo-goal")["issues"]["A"]
                self.assertEqual((entry["failed_reviews"], entry["blocked"]), (0, 1))

    def test_missing_environment_never_merges(self):
        value = {"value": {"criteria": [{"id": "AC-1", "status": "pass"}, self.NO_DB]}}
        self.begin(contract(), {"A/review-1": value, "A/review-2": value})
        self.drive()
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.answer("Q2", "--deny")
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("stopped", []))

    def test_missing_environment_of_a_runner_check_asks_too(self):
        self.begin(contract(issue("A", touches=["a.txt", "auth/**"])),
                   {"A/impl-1": {"file": "auth/login.py"}, "A/review-1": {"value": {"criteria": [
                       {"id": "AC-1", "status": "pass"}, {"id": "AC-2", "status": "pass"},
                       {"id": "RISK-GUARD", "status": "environment", "evidence": "no server"}]}}})
        self.drive()
        self.assertIn("RISK-GUARD: no server", self.world["lead"][0])
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))

    def test_real_findings_are_repaired_without_the_environment(self):
        self.begin(contract(), {"A/review-1": {"value": {"verdict": "FAIL", "criteria": [
            {"id": "AC-1", "status": "fail"}, self.NO_DB]}}})
        self.drive()
        repair = self.agents("impl")[0]["prompts"][1]
        findings = repair.split("## Findings", 1)[1].split("## Acceptance", 1)[0]
        self.assertIn("AC-1 is fail", findings)
        self.assertNotIn("AC-2", findings)
        self.assertEqual(len(self.agents("review")), 2)
        self.assertIn("- AC-2\n", self.agents("review")[1]["prompts"][0])
        self.assertEqual(self.phase("A"), "merged")

    def test_worker_without_its_environment_asks_at_once_and_keeps_its_commits(self):
        blocked = {"status": "blocked", "question": {"category": "environment", "question": "PostgreSQL is down"}}
        self.begin(contract(), {"A/impl-1": {"value": blocked}, "A/impl-2": {"noop": True}})
        self.drive()
        self.assertEqual((self.phase("A"), len(self.agents("plan"))), ("question", 1))
        self.assertIn("PostgreSQL is down", self.world["lead"][0])
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual((self.phase("A"), len(self.agents("plan")), len(self.agents("impl"))), ("merged", 1, 1))

    def test_environment_is_not_a_category_for_decisions(self):
        entry = {"category": "environment", "question": "x"}
        plan = {"summary": "", "files": [], "steps": [], "verify": [], "decisions": [entry], "contradictions": []}
        self.assertIn("unknown decision category", g.reply_problem("plan", plan))

    def test_goal_check_without_its_environment_is_unverified_and_can_be_repeated(self):
        value = contract(issue("A"), issue("B"))
        self.begin(value, {"goal/goal-1": {"value": {"criteria": [{**self.NO_DB, "id": "GOAL-1"}]}}})
        self.drive()
        check = self.call("report", "demo-goal")["goal_check"]
        self.assertEqual(check["result"], "unverified")
        self.assertIn("no PostgreSQL", check["findings"][0])
        draft = self.call("draft", "--amend", stdin=json.dumps(value))
        self.call("approve", "demo-goal", "--digest", draft["digest"])
        self.drive()
        self.assertEqual(self.call("status", "demo-goal")["goal_check"], "pass")


class Workers(Base):
    def test_bad_reply_is_nudged_then_gated(self):
        self.begin(contract(), {"A/plan-1/0": {"text": "I think..."}})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.doCleanups()
        self.setUp()
        self.begin(contract(), {"A/plan-1": {"text": "no"}})
        self.drive()
        self.assertEqual(self.phase("A"), "question")
        self.assertEqual(len(self.agents("plan")[0]["prompts"]), 1 + g.MAX_NUDGES)
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")

    def test_wrong_location_or_dirty_tree_is_rejected(self):
        for act in ({"value": {"cwd": "/tmp"}}, {"value": {"start_sha": "0" * 40}},
                    {"value": {"head_sha": "0" * 40}}, {"dirty": True}, {"leftover": True}, {"noop": True}):
            with self.subTest(act=act):
                self.doCleanups()
                self.setUp()
                self.begin(contract(), {"A/impl-1": act})
                self.drive()
                self.assertEqual((self.phase("A"), self.world["prs"]), ("question", []))

    def test_planner_must_not_change_the_worktree(self):
        self.begin(contract(), {"A/plan-1": {"leftover": True}})
        self.drive()
        self.assertEqual((self.phase("A"), self.agents("impl")), ("question", []))

    def test_session_started_in_another_directory_is_archived(self):
        self.begin(contract(), wrong_cwd="/tmp")
        self.drive()
        self.assertEqual(self.phase("A"), "question")
        self.assertTrue(self.world["agents"][0]["archived"])

    def test_running_agent_is_not_replaced(self):
        self.begin(contract(), hold=True)
        for _ in range(10):
            self.assertTrue(self.tick())
        self.assertEqual(len(self.pull()["agents"]), 1)

    def test_short_sha_replies_are_accepted_and_invalid_prefixes_rejected(self):
        full = "abcdef0123456789abcdef0123456789abcdef01"
        for value, expected in ((full, True), (full.upper(), True), (full[:7], True), (full[:12], True),
                                (full[:6], False), ("0" * 7, False), ("not-hex!", False), ("", False), (None, False)):
            self.assertEqual(g.same_sha(value, full), expected, value)
        self.begin(contract(issue("A"), issue("B", depends_on=["A"])),
                   {"A/impl-1": {"short_sha": 7}, "A/review-1": {"short_sha": 12}, "goal/goal-1": {"short_sha": 8}})
        self.drive()
        self.assertEqual(([self.phase("A"), self.phase("B")], self.state()["check"]["result"]),
                         (["merged", "merged"], "pass"))
        self.doCleanups()
        self.setUp()
        self.begin(contract(), {"A/review-1": {"short_sha": 6}})
        self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))

    def test_pending_permission_is_reported_once(self):
        self.begin(contract(), hold=True, permissions=[{"id": "p"}])
        for _ in range(8):
            self.tick()
        self.assertEqual(len(self.pull()["lead"]), 1)
        self.assertIn("permission", self.world["lead"][0])


class Recovery(Base):
    def crash(self, target, name):
        """Run `target.name` for real, then die before the runner can save the result."""
        original = getattr(target, name)

        def wrapper(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt
        return mock.patch.object(target, name, wrapper)

    def test_crash_after_each_remote_write_repeats_nothing(self):
        real = g.Runner.gh
        for command in (("issue", "create"), ("pr", "create"), ("pr", "merge")):
            with self.subTest(command=command):
                self.doCleanups()
                self.setUp()
                self.begin(contract())
                crashed = []

                def once(runner, *args, stdin=None):
                    result = real(runner, *args, stdin=stdin)
                    if args[:2] == command and not crashed:
                        crashed.append(args)
                        raise KeyboardInterrupt
                    return result
                with mock.patch.object(g.Runner, "gh", once):
                    with self.assertRaises(KeyboardInterrupt):
                        self.drive()
                    self.drive()
                self.assertEqual(self.phase("A"), "merged")
                self.assertEqual((len(self.world["issues"]), len(self.world["prs"]), self.world["merged"]),
                                 (1, 1, [100]))

    def test_crash_after_agent_start_adopts_the_running_agent(self):
        self.begin(contract())
        with self.crash(g, "agent_start"), self.assertRaises(KeyboardInterrupt):
            self.drive()
        self.drive()
        self.assertEqual([agent["labels"]["goal-turn"] for agent in self.world["agents"]],
                         ["plan-1", "impl-1", "review-1"])

    def test_crash_after_repair_message_does_not_send_it_twice(self):
        self.begin(contract(), {"A/review-1": {"value": Review.BLOCK}})
        real, crashed = g.out, []

        def once(args, **kwargs):
            result = real(args, **kwargs)
            if args[:2] == ["paseo", "send"] and not crashed:
                crashed.append(args)
                raise KeyboardInterrupt
            return result
        with mock.patch.object(g, "out", once):
            with self.assertRaises(KeyboardInterrupt):
                self.drive()
            self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertEqual(len(self.agents("impl")[0]["prompts"]), 2)

    def test_archived_worker_is_replaced_for_a_repair(self):
        self.begin(contract(), {"A/review-1": {"value": Review.BLOCK}})
        self.drive(until=lambda: self.phase("A") == "review")
        next(agent for agent in self.pull()["agents"] if agent["labels"]["goal-turn"] == "impl-1")["archived"] = True
        self.put()
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertEqual([agent["labels"]["goal-turn"] for agent in self.agents("impl")], ["impl-1", "impl-2"])

    def test_network_errors_back_off_and_recover(self):
        self.begin(contract(), fail=["gh issue"])
        self.assertTrue(self.tick())
        self.assertTrue(self.tick())
        item = self.state()["issues"]["A"]
        self.assertEqual((item["phase"], item["errors"]), ("setup", 1))
        self.assertTrue(item["retry_at"])
        self.change(fail=[])
        with mock.patch.object(g.time, "time", lambda: item["retry_at"] + 1):
            self.tick()
        self.assertEqual(self.phase("A"), "plan")

    def test_lead_messages_wait_until_it_is_reachable(self):
        self.begin(contract(), lead_down=True)
        self.drive()
        self.assertEqual(len(self.state()["outbox"]), 1)
        self.change(lead_down=False)
        self.tick()
        self.assertEqual((len(self.pull()["lead"]), self.state()["outbox"]), (1, []))

    def test_changed_contract_file_stops_the_runner(self):
        self.begin(contract())
        path = self.store.dir("demo-goal") / "contract.json"
        value = g.read_json(path)
        value["issues"][0]["acceptance"][0]["then"] = "less"
        g.write_json(path, value)
        with self.assertRaises(g.GoalError):
            self.tick()
        self.assertIn("no longer matches", self.call("run", "demo-goal", "--once")["error"])
        self.assertEqual(self.pull()["agents"], [])

    def test_second_runner_is_refused(self):
        self.begin(contract())
        with g.lock(self.store.dir("demo-goal") / "runner.lock"):
            self.assertTrue(g.running(self.store, "demo-goal"))
            self.assertIn("another runner", self.call("run", "demo-goal", "--once")["error"])
        self.assertFalse(g.running(self.store, "demo-goal"))


class BaseChanges(Base):
    def push_main(self, name, content):
        with tempfile.TemporaryDirectory() as folder:
            self.git("clone", "-q", str(self.remote), folder, cwd=self.tmp)
            (Path(folder) / name).write_text(content)
            self.git("add", "-A", cwd=folder)
            self.git("commit", "-qm", f"main {name}", cwd=folder)
            self.git("push", "-q", "origin", "main", cwd=folder)

    def test_unrelated_base_change_does_not_repeat_the_review(self):
        self.begin(contract())
        self.drive(until=lambda: self.phase("A") == "merge")
        self.push_main("other.txt", "x\n")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertEqual(len(self.agents("review")), 1)

    def test_conflicting_base_change_goes_back_to_the_worker_and_merges_after_ci(self):
        self.begin(contract(), {"A/impl-2": {"noop": True}})
        self.drive(until=lambda: self.phase("A") == "merge")
        self.push_main("a.txt", "main wins\n")
        original = g.Runner.repair

        def resolve(runner, key, item, findings, counted=True):
            # Stand in for the worker's conflict resolution.
            self.assertFalse(counted)
            subprocess.run(["git", "merge", "-q", "-X", "ours", "--no-edit", "origin/main"], cwd=item["worktree"],
                           check=True, capture_output=True)
            item["sha"] = runner.head(item)
            original(runner, key, item, findings, counted)
        with mock.patch.object(g.Runner, "repair", resolve):
            self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertEqual(self.state()["issues"]["A"]["repairs"], 0)
        self.assertEqual(len(self.agents("review")), 1)

    def test_conflicting_base_change_on_guarded_path_asks_before_merge(self):
        self.begin(contract(issue("A", touches=["auth.py"])),
                   {"A/impl-1": {"file": "auth.py"}, "A/impl-2": {"noop": True}}, files={"A": ["auth.py"]})
        self.drive(until=lambda: self.phase("A") == "merge")
        self.push_main("auth.py", "main wins\n")
        original = g.Runner.repair

        def resolve(runner, key, item, findings, counted=True):
            subprocess.run(["git", "merge", "-q", "-X", "ours", "--no-edit", "origin/main"], cwd=item["worktree"],
                           check=True, capture_output=True)
            item["sha"] = runner.head(item)
            original(runner, key, item, findings, counted)
        with mock.patch.object(g.Runner, "repair", resolve):
            self.drive()
        self.assertEqual((self.phase("A"), self.world["merged"]), ("question", []))
        self.assertIn("RISK-GUARD", self.state()["questions"][0]["text"])
        self.answer("Q1", "--allow")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")

    def test_clean_merge_of_the_same_file_merges_after_ci_without_rereview(self):
        self.push_main("a.txt", "".join(f"{line}\n" for line in range(30)))
        self.begin(contract())
        self.drive(until=lambda: self.phase("A") == "merge")
        self.push_main("a.txt", "top\n" + "".join(f"{line}\n" for line in range(1, 30)))
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertEqual(len(self.agents("review")), 1)
        self.assertTrue(self.git("show", "main:a.txt", cwd=self.remote).startswith("top\n"))


class Amendments(Base):
    def amend(self, value):
        draft = self.call("draft", "--amend", stdin=json.dumps(value))
        self.call("approve", "demo-goal", "--digest", draft["digest"])

    def test_changed_issue_is_replanned_without_a_second_writer(self):
        self.begin(contract(), hold=True)
        for _ in range(5):
            self.tick()
        self.change(hold=False)
        changed = contract()
        changed["issues"][0]["acceptance"][0]["then"] = "it works better"
        self.amend(changed)
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertTrue(self.agents("plan-1")[0]["archived"])
        self.assertIn("it works better", self.agents("review")[0]["prompts"][0])

    def test_amendment_can_revive_a_stopped_issue_and_cannot_change_a_merged_one(self):
        self.begin(contract(issue("A"), issue("B")), {"B/plan-1": {"value": {"contradictions": ["no"]}}})
        self.drive()
        self.assertEqual([self.phase("A"), self.phase("B")], ["merged", "question"])
        changed = contract(issue("A", criteria=1), issue("B"))
        self.amend(changed)
        self.tick()
        self.assertEqual(self.phase("B"), "question")
        self.assertIn("rejected", self.pull()["lead"][-1])
        self.amend(contract(issue("A"), issue("B", criteria=1)))
        self.drive()
        self.assertEqual(self.phase("B"), "merged")

    def test_approval_needs_the_shown_digest(self):
        self.call("draft", stdin=json.dumps(contract()))
        self.assertIn("changed after", self.call("approve", "demo-goal", "--digest", "sha256:0", ok=False))


class Contracts(Base):
    def test_invalid_contracts_are_refused(self):
        bad = [dict(open_questions=["?"]), dict(issues=[]), dict(goal="Bad Goal"), dict(extra=1),
               dict(issues=[issue("A", depends_on=["B"]), issue("B", depends_on=["A"])]),
               dict(issues=[issue("A", depends_on=["Z"])]), dict(issues=[issue("A"), issue("A")]),
               dict(issues=[{**issue("A"), "acceptance": []}]),
               dict(issues=[{**issue("A"), "acceptance": [{**issue("A")["acceptance"][0], "id": "RISK-CI"}]}]), dict(issues=[{**issue("A"), "touches": []}]),
               dict(decisions=[{"id": "D", "question": "q", "answer": "", "source": "user"}])]
        grants = contract()["permissions"]
        bad += [dict(permissions={**grants, "deploy": True}), dict(permissions={**grants, "push": False}),
                dict(permissions={"merge": True})]
        for change in bad:
            with self.subTest(change=change):
                self.call("draft", stdin=json.dumps({**contract(), **change}), ok=False)

    def test_other_repository_and_missing_profile_are_refused(self):
        self.assertIn("origin is not", self.call("draft", stdin=json.dumps(contract(repo="x/y")), ok=False))
        path = Path(os.environ["PASEO_HOME"]) / "config.json"
        config = g.read_json(path)
        config["daemon"]["agentProfiles"] = [item for item in config["daemon"]["agentProfiles"]
                                             if item["name"] != "reviewer"]
        g.write_json(path, config)
        self.assertIn("reviewer", self.call("draft", stdin=json.dumps(contract()), ok=False))

    def test_policy_needs_evidence_for_no_deploy(self):
        (self.store.base / "goal-policy.json").unlink()
        self.assertIn("evidence", self.call("policy", "--merge-deploys", "no", ok=False))
        self.call("policy", "--merge-deploys", "no", "--evidence", "docs/deploy.md", "--required-checks", "a,b")
        self.assertEqual(self.call("policy")["policy"]["required_checks"], ["a", "b"])

    def test_briefs_render_every_field(self):
        for path in g.BRIEFS.glob("*.md"):
            with self.assertRaises(g.GoalError):
                g.render_brief(path.stem)

    def test_json_extraction(self):
        text = 'x {"a": 1} ```json\n{"a": {"b": "}"}, "c": 2}\n``` tail'
        self.assertEqual(g.last_object(text, {"a", "c"}), {"a": {"b": "}"}, "c": 2})
        self.assertIsNone(g.last_object("none {", {"a"}))


class Output(Base):
    def test_report_shows_where_the_time_went(self):
        events = [{"kind": "phase", "issue": key, "to": phase, "at": f"2026-12-20T12:{minute}:00+00:00"}
                  for key, phase, minute in (("A", "review", "00"), ("B", "plan", "01"), ("A", "implement", "03"),
                                             ("A", "review", "10"), ("A", "ci", "11"), ("A", "merge", "15"))]
        self.assertEqual(g.phase_minutes(events, "A"), {"review": 4.0, "implement": 7.0, "ci": 4.0})

    def test_waiting_counts_only_time_in_which_nothing_else_could_run(self):
        def event(minute, kind, issue=None, **fields):
            return {"kind": kind, "issue": issue, "at": f"2026-12-20T12:{minute}:00+00:00", **fields}
        events = [event("00", "phase", "A", to="plan"), event("01", "phase", "B", to="implement"),
                  event("02", "phase", "A", to="question"), event("10", "phase", "B", to="merged"),
                  event("15", "phase", "A", to="merge"), event("16", "question", id="Q2"),
                  event("26", "answer", id="Q2"), event("30", "phase", "A", to="verify")]
        self.assertEqual(g.waiting_minutes(events), 15)

    def test_report_keeps_the_rework_from_before_an_amendment(self):
        blocked = {"status": "blocked", "question": {"category": "cost", "question": "Pay?"}}
        self.begin(contract(), {"A/review-1": {"value": {"verdict": "FAIL", "criteria": [
            {"id": "AC-1", "status": "pass"}, {"id": "AC-2", "status": "fail"}]}},
            "A/impl-2": {"noop": True, "value": blocked}})
        self.drive()
        self.assertEqual(self.phase("A"), "question")
        draft = self.call("draft", "--amend", stdin=json.dumps(contract(issue("A", criteria=1))))
        self.call("approve", "demo-goal", "--digest", draft["digest"])
        self.drive()
        self.assertEqual((self.phase("A"), self.state()["issues"]["A"]["repairs"]), ("merged", 0))
        report = self.call("report", "demo-goal")
        entry = report["issues"]["A"]
        self.assertEqual([entry[name] for name in ("failed_reviews", "repairs", "replans", "blocked")], [1, 1, 0, 1])
        self.assertEqual(entry["turns"]["plan"], 2)
        self.assertEqual(report["minutes"], report["waiting_minutes"] + report["working_minutes"])

    def test_status_tells_a_dead_runner_from_one_that_waits(self):
        self.begin(contract(), {"A/plan-1": {"value": {"contradictions": ["no"]}}})
        self.assertIn("resume demo-goal", self.call("status", "demo-goal")["attention"])
        self.assertIn("attention", self.call("status")["goals"][0])
        with g.lock(self.store.dir("demo-goal") / "runner.lock"):
            self.assertNotIn("attention", self.call("status", "demo-goal"))
        self.drive()
        self.assertEqual(self.phase("A"), "question")
        self.assertNotIn("attention", self.call("status", "demo-goal"))
        self.answer("Q1", "--text", "go on")
        self.assertIn("attention", self.call("status", "demo-goal"))
        self.drive()
        self.assertEqual(self.state()["phase"], "done")
        self.assertNotIn("attention", self.call("status", "demo-goal"))
        self.assertNotIn("attention", self.call("status")["goals"][0])

    def test_status_of_a_paused_goal_does_not_ask_for_a_resume(self):
        self.begin(contract(issue("A"), issue("B", depends_on=["A"])))
        self.drive(until=lambda: self.phase("A") == "merge")
        self.change(base_checks=[["ci", "failure"]])
        self.drive()
        self.assertNotIn("attention", self.call("status", "demo-goal"))
        self.answer("Q1", "--allow")
        self.assertIn("attention", self.call("status", "demo-goal"))

    def test_outputs_stay_small(self):
        value = contract(*[issue(f"K{index}") for index in range(8)])
        self.begin(value)
        state = self.state()
        for item in state["issues"].values():
            item.update(phase="question", reason="r" * 5000, number=1, pr=2, worktree="/w" * 400)
        state["questions"] = [{"id": f"Q{index}", "issue": "K1", "kind": "decision", "category": "normal",
                               "text": "t" * 5000, "options": ["o" * 900] * 9, "recommendation": "r" * 5000,
                               "resume": "plan", "grant": None, "answer": None} for index in range(40)]
        g.write_json(self.store.dir("demo-goal") / "state.json", state)
        result = self.call("status", "demo-goal")
        self.assertLess(len(json.dumps(result)), 12000)
        self.assertEqual(result["more_questions"], 35)
        self.assertLess(len(json.dumps(self.call("draft", "--amend", stdin=json.dumps(value)))), 400)

    def test_report_and_cleanup(self):
        self.begin(contract())
        self.drive()
        report = self.call("report", "demo-goal")
        self.assertTrue(report["issues"]["A"]["rollback"].startswith("git revert -m 1 "))
        self.assertEqual(list(report["issues"]["A"]["minutes"]),
                         ["setup", "plan", "implement", "publish", "review", "ci", "merge", "verify"])
        result = self.call("cleanup", "demo-goal")
        self.assertEqual((result["agents_archived"], len(result["worktrees_removed"])), (3, 1))
        self.assertTrue(all(agent["archived"] for agent in self.pull()["agents"]))
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)


class Profiles(Base):
    def set_paseo_profiles(self, entries):
        path = Path(os.environ["PASEO_HOME"]) / "config.json"
        g.write_json(path, {"daemon": {"agentProfiles": entries}})

    def test_optional_profile_fields(self):
        self.set_paseo_profiles([
            {"name": "planner", "provider": "claude", "model": "opus", "modeId": "plan", "thinkingOptionId": None},
            {"name": "worker", "provider": "codex", "model": "gpt", "modeId": "", "thinkingOptionId": ""},
            {"name": "reviewer", "provider": "claude", "model": "opus", "modeId": "auto"},
        ])
        info = self.call("profiles")
        self.assertEqual(info["warnings"], [])
        self.assertEqual(sorted(info["profiles"]), ["planner", "reviewer", "worker"])
        self.assertIsNone(info["profiles"]["worker"]["thinkingOptionId"])
        self.begin(contract(), {"A/review-1": {"value": Review.BLOCK}})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        worker, = self.agents("impl")
        self.assertNotIn("--thinking", worker["args"])
        self.assertNotIn("--mode", worker["args"])
        reviewer, = self.agents("review")
        self.assertEqual((reviewer["provider"], reviewer["model"], reviewer["mode"], reviewer["thinking"]),
                         ("claude", "opus", "auto", None))

    def test_same_model_for_all_roles_via_custom_profile_before_draft(self):
        self.set_paseo_profiles([
            {"name": "claude-only", "provider": "claude", "model": "opus-5", "modeId": "auto",
             "thinkingOptionId": "high"},
        ])
        inspect = self.call("profiles")
        self.assertIn("claude-only", inspect["available"])
        self.assertTrue(any("missing default" in item for item in inspect["warnings"]))
        self.assertIn("planner", self.call("draft", stdin=json.dumps(contract()), ok=False))
        saved = self.call("profiles", "demo-goal", "--role", "all=claude-only", "--set", "reviewer.effort=medium")
        self.assertEqual(saved["applied"], "saved")
        draft = self.call("draft", stdin=json.dumps(contract()))
        for _ in range(5):
            if self.call("critique", "demo-goal", "--wait", "0")["critique"] == "done":
                break
        self.call("approve", "demo-goal", "--digest", draft["digest"])
        self.change(script={"A/review-1": {"value": Review.BLOCK}})
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        self.assertTrue(all(agent["model"] == "opus-5" for agent in self.pull()["agents"]))
        self.assertEqual(self.agents("critique")[0]["model"], "opus-5")
        self.assertEqual(self.agents("review")[0]["thinking"], "medium")
        review_prompt = self.agents("review")[0]["prompts"][0]
        self.assertNotIn("PLAN-SECRET", review_prompt)
        self.assertNotIn("IMPL-SECRET", review_prompt)
        report = self.call("report", "demo-goal")
        self.assertEqual(report["profiles"]["worker"], "claude/opus-5 (high, auto)")
        self.assertEqual(report["profiles"]["reviewer"], "claude/opus-5 (medium, auto)")

    def test_readonly_mode_warnings_and_field_validation(self):
        self.call("profiles", "demo-goal", "--set", "planner.mode=plan", "--set", "worker.mode=plan",
                  "--set", "reviewer.mode=read-only")
        draft = self.call("draft", stdin=json.dumps(contract()))
        self.assertTrue(any("worker uses mode 'plan'" in item for item in draft["warnings"]))
        self.assertTrue(any("reviewer uses mode 'read-only'" in item for item in draft["warnings"]))
        self.assertFalse(any("planner uses mode" in item for item in draft["warnings"]))
        # Clearing optional effort works while literal mode=default is preserved.
        updated = self.call("profiles", "demo-goal", "--set", "worker.mode=default", "--set", "worker.effort=unset",
                            "--set", "reviewer.mode=auto")
        self.assertEqual(updated["warnings"], [])
        self.assertEqual(updated["profiles"]["worker"]["modeId"], "default")
        self.assertIsNone(updated["profiles"]["worker"]["thinkingOptionId"])
        # Reset removes pre-approval overrides.
        reset = self.call("profiles", "demo-goal", "--reset")
        self.assertEqual(reset["applied"], "reset")
        self.assertEqual(reset["profiles"]["worker"]["thinkingOptionId"], "medium")
        # Invalid flags are refused.
        for bad in (("--set", "worker.effort=high"), ("demo-goal", "--role", "boss=worker"),
                    ("demo-goal", "--set", "worker.bogus=1"), ("demo-goal", "--set", "worker.provider="),
                    ("demo-goal", "--reset", "--set", "worker.effort=low")):
            with self.subTest(bad=bad):
                self.call("profiles", *bad, ok=False)

    def test_mid_goal_worker_switch_starts_fresh_worker_for_repair(self):
        self.begin(contract(), {"A/review-1": {"value": Review.BLOCK}})
        self.drive(until=lambda: self.phase("A") == "review")
        self.assertEqual(self.agents("impl")[0]["model"], "model-worker")
        # Chained updates before a tick compose cleanly and show up in status immediately.
        self.call("profiles", "demo-goal", "--role", "worker=reviewer")
        self.call("profiles", "demo-goal", "--set", "worker.effort=low")
        self.assertIn("model-reviewer (low, auto)", self.call("status", "demo-goal")["profiles"]["worker"])
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        workers = self.agents("impl")
        self.assertEqual([w["labels"]["goal-turn"] for w in workers], ["impl-1", "impl-2"])
        self.assertEqual((workers[0]["model"], workers[1]["model"], workers[1]["thinking"]),
                         ("model-worker", "model-reviewer", "low"))
        # Fresh worker gets full implement brief with plan and review findings.
        self.assertIn("## Plan", workers[1]["prompts"][0])
        self.assertIn("BOOM", workers[1]["prompts"][0])
        report = self.call("report", "demo-goal")
        self.assertEqual(report["profiles"]["worker"], "p/model-reviewer (low, auto)")
        self.assertTrue(report["profile_changes"])
        events = [json.loads(line) for line in (self.store.dir("demo-goal") / "events.jsonl").read_text().splitlines()]
        turn_profiles = {entry["turn"]: entry["profile"] for entry in events if entry["kind"] == "turn"}
        self.assertEqual(turn_profiles["impl-1"], "p/model-worker (medium, auto)")
        self.assertEqual(turn_profiles["impl-2"], "p/model-reviewer (low, auto)")
        # Inspecting an approved goal's profiles works even if Paseo config is temporarily unreadable.
        (Path(os.environ["PASEO_HOME"]) / "config.json").unlink()
        shown = self.call("profiles", "demo-goal")
        self.assertEqual(shown["profiles"]["worker"]["model"], "model-reviewer")
        self.assertEqual(shown["available"], {})

    def test_mid_turn_worker_switch_lets_current_turn_finish_then_switches(self):
        self.begin(contract(), {"A/review-1": {"value": Review.BLOCK}})
        self.drive(until=lambda: self.phase("A") == "implement")
        self.change(hold=True)
        self.tick()
        self.assertEqual(len(self.agents("impl")), 1)
        self.call("profiles", "demo-goal", "--role", "worker=reviewer")
        self.tick()
        # In-flight worker is not archived; it finishes normally.
        self.assertFalse(self.agents("impl")[0]["archived"])
        world = self.pull()
        agent = next(a for a in world["agents"] if a["labels"]["goal-turn"] == "impl-1")
        agent["status"] = "idle"
        agent["items"].append({"type": "assistant_message", "text": fake.reply(world, agent, agent["prompts"][0])})
        world["hold"] = False
        self.put()
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        workers = self.agents("impl")
        self.assertEqual([w["model"] for w in workers], ["model-worker", "model-reviewer"])

    def test_mid_goal_reload_and_backoff_recovery_and_stopped_goal(self):
        self.begin(contract(), {"A/review-1": {"value": Review.BLOCK}})
        self.drive(until=lambda: self.phase("A") == "review")
        # Edit Paseo config directly and reload mid-goal.
        self.set_paseo_profiles([
            {"name": "planner", "provider": "p", "model": "model-planner", "modeId": "auto", "thinkingOptionId": "high"},
            {"name": "worker", "provider": "p", "model": "model-worker-v2", "modeId": "auto", "thinkingOptionId": "xhigh"},
            {"name": "reviewer", "provider": "p", "model": "model-reviewer-v2", "modeId": "auto", "thinkingOptionId": "low"},
        ])
        # Simulate send failure on old worker -> backoff -> reload clears backoff and starts fresh worker.
        self.change(fail=["paseo send"])
        self.drive(until=lambda: self.phase("A") == "implement")
        self.tick()
        self.assertTrue(self.state()["issues"]["A"]["retry_at"])
        self.change(fail=[])
        reloaded = self.call("profiles", "demo-goal", "--reload")
        self.assertEqual(reloaded["applied"], "queued")
        self.drive()
        self.assertEqual(self.phase("A"), "merged")
        workers = self.agents("impl")
        self.assertEqual((workers[-1]["model"], workers[-1]["thinking"]), ("model-worker-v2", "xhigh"))
        self.assertEqual(len(self.agents("review")), 1)
        self.assertEqual(self.call("report", "demo-goal")["profiles"]["reviewer"], "p/model-reviewer-v2 (low, auto)")
        # Stopped goal queues without resuming.
        self.call("stop", "demo-goal")
        stopped = self.call("profiles", "demo-goal", "--set", "all.effort=medium")
        self.assertEqual(stopped["runner"], "stopped")


if __name__ == "__main__":
    unittest.main()
