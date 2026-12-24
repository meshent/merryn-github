"""Tests for the train manager's gate in .github/workflows/dotnet-release-train.yml.

The gate script is extracted from the workflow file itself, so these always test the copy that ships. Only one session
ever drives a train: Merryn issues a one-time dispatch token to the train's holder, the gate (the first job) presents it,
and a run Merryn refuses fails before anything is built. The train job runs in the project's concurrency group, so two
quick dispatches queue behind each other instead of racing.

    python3 tests/release-train/test_merryn_gate.py      # needs Python 3 and PyYAML
"""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/dotnet-release-train.yml"
GATE_ENV = ("MERRYN_API", "MERRYN_TRAIN", "MERRYN_DISPATCH", "REQUIRE_MERRYN_TRAIN", "TRAIN_DRY_RUN",
            "TRAIN_SPLIT", "TRAIN_REF", "TRAIN_PROMOTE", "TRAIN_MANIFEST", "REPOS_TOKEN", "GITHUB_RUN_ID")


def workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def load_gate(work):
    jobs = workflow()["jobs"]
    if "merryn-gate" not in jobs:
        raise AssertionError("dotnet-release-train.yml has no merryn-gate job")
    run = next(s for s in jobs["merryn-gate"]["steps"] if s.get("name") == "Write the Merryn gate script")["run"]
    script = run.split("<<'MERRYN_GATE_PY'\n", 1)[1].rsplit("MERRYN_GATE_PY", 1)[0]
    path = Path(work) / "merryn_gate.py"
    path.write_text(script, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("merryn_gate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Workflow(unittest.TestCase):
    """The workflow's shape: the gate runs first, the train waits on it and on the project's concurrency group."""

    def setUp(self):
        self.jobs = workflow()["jobs"]

    def test_the_gate_is_the_first_job_and_the_train_needs_it(self):
        self.assertIn("merryn-gate", self.jobs)
        self.assertNotIn("needs", self.jobs["merryn-gate"])
        # The source job is the train's first (coordinator:C155): the build and release jobs need it in turn.
        needs = self.jobs["source"].get("needs")
        self.assertIn("merryn-gate", [needs] if isinstance(needs, str) else (needs or []))
        self.assertEqual(self.jobs["train"]["needs"], "source")
        self.assertEqual(self.jobs["release"]["needs"], ["source", "train"])
        cond = self.jobs["source"]["if"]
        # A failed gate stops the train; a skipped one (no train named, none required) lets it run as before.
        self.assertIn("needs.merryn-gate.result == 'success'", cond)
        self.assertIn("needs.merryn-gate.result == 'skipped'", cond)
        self.assertIn("!cancelled()", cond)

    def test_the_gate_runs_when_a_train_is_required_or_named(self):
        cond = self.jobs["merryn-gate"]["if"]
        self.assertIn("inputs.require-merryn-train", cond)
        self.assertIn("inputs.merryn-train != ''", cond)

    def test_two_dispatches_of_one_project_queue_behind_each_other(self):
        # Workflow-level: the train is several jobs, and a job-level group would let another run in between them.
        group = workflow()["concurrency"]
        for name, job in self.jobs.items():
            self.assertNotIn("concurrency", job, name)
        self.assertEqual(group["group"], "release-train-${{ inputs.merryn-project || github.repository_owner }}")
        self.assertIs(group["cancel-in-progress"], False)

    def test_the_outcome_is_reported_after_the_train_whatever_it_was(self):
        report = self.jobs["merryn-report"]
        # After the frontend gates too, so a live train's report names a frontend only when its gate passed.
        self.assertEqual(sorted(report["needs"]), ["frontend-gates", "merryn-gate", "release", "source", "train"])
        self.assertIn("always()", report["if"])
        self.assertIn("needs.merryn-gate.result == 'success'", report["if"])


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        self.server.seen.append((self.path, self.headers.get("Authorization"), body))
        status, answer = self.server.answer
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Gate(unittest.TestCase):
    """The gate script against a fake Merryn."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.gate = load_gate(self.tmp.name)
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.seen = []
        self.server.answer = (200, {"ok": True, "detail": {"train": "coordinator:train-1", "dryRun": True}})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.saved = {k: os.environ.get(k) for k in GATE_ENV}
        for k in GATE_ENV:
            os.environ.pop(k, None)
        os.environ.update({"MERRYN_API": f"http://127.0.0.1:{self.server.server_port}/api/v1",
                           "MERRYN_TRAIN": "coordinator:train-1", "MERRYN_DISPATCH": "d1.secret",
                           "REQUIRE_MERRYN_TRAIN": "true",
                           "TRAIN_DRY_RUN": "true", "GITHUB_RUN_ID": "4242"})

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def verify(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.gate.verify()
        return code, out.getvalue()

    def test_a_run_without_a_train_fails_its_first_job_when_one_is_required(self):
        for name in ("MERRYN_TRAIN", "MERRYN_DISPATCH"):
            os.environ.pop(name)
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("carries no Merryn train", out)
        self.assertEqual(self.server.seen, [])

    def test_a_run_without_a_train_passes_when_none_is_required(self):
        for name in ("MERRYN_TRAIN", "MERRYN_DISPATCH", "REQUIRE_MERRYN_TRAIN"):
            os.environ.pop(name)
        code, _ = self.verify()
        self.assertEqual(code, 0)
        self.assertEqual(self.server.seen, [])

    def test_a_run_merryn_refuses_fails_naming_the_reason(self):
        self.server.answer = (403, {"ok": False, "code": "train-not-held",
                                    "message": "The train is held by claude-ai:claude@meshnet-7 (session s1), not the dispatcher."})
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("train-not-held", out)
        self.assertIn("held by claude-ai:claude@meshnet-7", out)
        path, auth, body = self.server.seen[0]
        self.assertEqual(path, "/api/v1/train-runs/coordinator%3Atrain-1/verify")
        self.assertIsNone(auth)   # no bearer token: the repository keeps no Merryn secret
        self.assertEqual(body, {"token": "d1.secret", "runId": "4242", "dryRun": True, "split": None})

    def test_a_valid_dry_run_passes(self):
        code, out = self.verify()
        self.assertEqual(code, 0, out)

    def test_a_live_run_fails_when_an_approved_head_moved(self):
        os.environ.update({"TRAIN_DRY_RUN": "false", "TRAIN_SPLIT": "release-2026-12-01"})
        self.server.answer = (200, {"ok": True, "detail": {"dryRun": False, "approvedHeads": {"meshNet.Pay": "aaaaaaa1111"}}})
        heads = {"meshNet.Pay": "bbbbbbb2222"}
        self.gate.ls_remote = lambda repo, branch: heads.get(repo, "") if branch == "release-2026-12-01" else ""
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("approval of train coordinator:train-1 is void", out)
        heads["meshNet.Pay"] = "aaaaaaa1111ffff"
        code, out = self.verify()
        self.assertEqual(code, 0, out)



class NoRepositorySecret(unittest.TestCase):
    """The owner, 2026-12-01: the train is managed through Merryn's MCP, not in the repository's settings."""

    def test_the_workflow_takes_no_merryn_train_secret(self):
        call = workflow()[True]["workflow_call"]
        self.assertNotIn("merryn-train-token", call.get("secrets", {}))
        self.assertNotIn("MERRYN_TRAIN_TOKEN", WORKFLOW.read_text(encoding="utf-8"))


def load_report(work):
    run = next(s for s in workflow()["jobs"]["merryn-report"]["steps"] if s.get("name") == "Report the run to Merryn")["run"]
    script = run.split("<<'MERRYN_REPORT_PY'\n", 1)[1].rsplit("MERRYN_REPORT_PY", 1)[0]
    path = Path(work) / "merryn_report.py"
    path.write_text(script, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("merryn_report", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Report(unittest.TestCase):
    """2026-12-02: a live train's report carries what it shipped, so Merryn records the release and its tickets."""

    SHIPPED = {"version": "0.1.2531.40112", "ref": "release", "repos": [
        {"repo": "o/Lib", "sha": "a" * 40, "tag": "train/0.1.2531.40112", "previousTag": "train/0.1.2530.1", "items": ["lib:L1"]},
        {"repo": "o/Web.Vocab", "sha": "b" * 40, "tag": "train/0.1.2531.40112", "previousTag": None, "items": ["vocab:V1"], "frontend": True}],
        "packages": [{"name": "Lib.Core", "version": "0.1.2531.40112", "repo": "o/Lib"}]}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.report = load_report(self.tmp.name)
        self.env = {"MERRYN_DISPATCH": "d1.secret", "GITHUB_RUN_ID": "77", "GITHUB_REPOSITORY": "o/platform",
                    "TRAIN_RELEASE": json.dumps(self.SHIPPED)}

    def tearDown(self):
        self.tmp.cleanup()

    def body(self, **env):
        from unittest.mock import patch
        with patch.dict(os.environ, {**self.env, **env}, clear=False):
            return self.report.body()

    def test_a_live_success_sends_the_version_repositories_and_packages(self):
        body = self.body(TRAIN_CONCLUSION="success", FRONTEND_GATES="success")
        self.assertEqual(body["conclusion"], "success")
        self.assertEqual(body["version"], "0.1.2531.40112")
        self.assertEqual([r["repo"] for r in body["repos"]], ["o/Lib", "o/Web.Vocab"])
        self.assertEqual(body["repos"][0]["items"], ["lib:L1"])
        self.assertEqual(body["packages"][0]["name"], "Lib.Core")
        self.assertTrue(body["url"].endswith("/o/platform/actions/runs/77"))

    def test_a_frontend_whose_gate_did_not_pass_is_left_out(self):
        for gates in ("failure", "skipped", ""):
            with self.subTest(gates=gates):
                self.assertEqual([r["repo"] for r in self.body(TRAIN_CONCLUSION="success", FRONTEND_GATES=gates)["repos"]], ["o/Lib"])

    def test_a_failed_run_or_a_dry_run_sends_only_its_outcome(self):
        self.assertNotIn("version", self.body(TRAIN_CONCLUSION="failure"))
        self.assertNotIn("repos", self.body(TRAIN_CONCLUSION="success", TRAIN_RELEASE=""))
        self.assertNotIn("repos", self.body(TRAIN_CONCLUSION="success", TRAIN_RELEASE="not json"))

    # --- a failed build's failures: Merryn files one blocker ticket each ------------------------------------------------

    RECORD = json.dumps({"repos": {"Lib": {"sha": "a" * 40}, "meshNet": {"sha": "b" * 40}}})

    def failures(self, listed, record=RECORD):
        from unittest.mock import patch
        text = listed if isinstance(listed, str) else json.dumps(listed)
        with patch.dict(os.environ, {"TRAIN_FAILURES": text, "TRAIN_SOURCE_RECORD": record}):
            return self.report.failures()

    def test_the_failures_are_wired_from_the_build_job_and_checked_against_the_source_record(self):
        jobs = workflow()["jobs"]
        self.assertEqual(jobs["train"]["outputs"]["failures"], "${{ steps.build.outputs.failures }}")
        build = next(s for s in jobs["train"]["steps"] if s.get("id") == "build")
        self.assertTrue(build["run"].endswith('train.py" build'))
        outcome, details = jobs["merryn-report"]["steps"]
        # The build job's list never reaches the step that sends the outcome: too large a value would stop that step.
        self.assertNotIn("needs.train.outputs", json.dumps([outcome, jobs["merryn-report"]["env"]]))
        self.assertIs(details["continue-on-error"], True)
        self.assertTrue(details["run"].endswith("merryn_report.py\" failures"))
        env = details["env"]
        self.assertEqual(env["TRAIN_FAILURES"], "${{ needs.train.outputs.failures }}")
        self.assertEqual(env["TRAIN_SOURCE_RECORD"], "${{ needs.source.outputs.record }}")

    def test_only_a_recorded_repository_s_well_formed_failures_are_kept(self):
        kept = [{"repo": "meshNet", "test": "SeedTests", "message": "one\ntwo"},
                {"repo": "Lib", "project": "Lib.Core", "code": "CS0535", "message": ""}]
        self.assertEqual(self.failures([
            *kept, {"repo": "Elsewhere", "test": "SeedTests"}, {"repo": "Lib", "message": "names nothing"},
            {"repo": "Lib", "test": "a b\nc"}, {"repo": ["Lib"], "code": "X1"}, "text", None]), kept)
        fenced = self.failures([{"repo": "Lib", "code": "CS1", "project": "../x", "message": "```\x1b" + "y" * 900, "extra": 1}])
        self.assertEqual(sorted(fenced[0]), ["code", "message", "repo"])
        self.assertTrue(fenced[0]["message"].startswith("'''yyy"))
        self.assertEqual(len(fenced[0]["message"]), 600)
        self.assertEqual(len(self.failures([kept[0]] * 90)), 40)

    def test_anything_but_a_list_against_a_record_is_nothing(self):
        for listed, record in (("", self.RECORD), ("not json", self.RECORD), ("{}", self.RECORD), ('[{"repo":"Lib","code":"X1"}]', ""),
                               ('[{"repo":"Lib","code":"X1"}]', "[]")):
            with self.subTest(listed=listed, record=record):
                self.assertEqual(self.failures(listed, record), [])

    def sent(self, statuses=(), argv=("failures",), **env):
        """main() against a fake Merryn: every body it POSTed, answering each with the next of statuses (then 200)."""
        from unittest.mock import patch
        bodies, answers = [], list(statuses)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                bodies.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(answers.pop(0) if answers else 200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        out = io.StringIO()
        try:
            with patch.dict(os.environ, {**self.env, "MERRYN_API": f"http://127.0.0.1:{server.server_port}/api/v1",
                                         "MERRYN_TRAIN": "coordinator:train-3", "TRAIN_SOURCE_RECORD": self.RECORD,
                                         "TRAIN_FAILURES": json.dumps([{"repo": "Lib", "test": "SeedTests", "message": "m"}]), **env}), \
                    patch.object(self.report.sys, "argv", ["merryn_report.py", *argv]), contextlib.redirect_stdout(out):
                self.report.main()
        finally:
            server.shutdown()
            server.server_close()
        return bodies, out.getvalue()

    def test_the_outcome_and_the_failures_are_two_reports_of_the_same_run(self):
        (path, outcome), = self.sent(argv=(), TRAIN_CONCLUSION="failure")[0]
        self.assertEqual(path, "/api/v1/train-runs/coordinator%3Atrain-3/report")
        self.assertNotIn("failures", outcome)
        (_, second), = self.sent(TRAIN_CONCLUSION="failure")[0]
        self.assertEqual(second, {**outcome, "failures": [{"repo": "Lib", "test": "SeedTests", "message": "m"}]})

    def test_an_empty_list_sends_nothing_and_a_refused_one_is_a_warning(self):
        self.assertEqual(self.sent(TRAIN_CONCLUSION="failure", TRAIN_FAILURES="")[0], [])
        bodies, out = self.sent(statuses=[500], TRAIN_CONCLUSION="failure")
        self.assertEqual(len(bodies), 1)
        self.assertIn("did not take the 1 failure(s)", out)
        self.assertIn("did not take the run's outcome", self.sent(statuses=[403], argv=(), TRAIN_CONCLUSION="failure")[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
