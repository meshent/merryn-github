"""Tests for the release train script embedded in .github/workflows/dotnet-release-train.yml.

The script is extracted from the workflow file itself, so these always test the copy that ships.

    python3 tests/release-train/test_train.py            # unit tests (needs only Python 3 and PyYAML)
    TRAIN_DOTNET=1 python3 tests/release-train/test_train.py   # also the end-to-end tests on throwaway repos (needs dotnet)
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/dotnet-release-train.yml"


def load_train(work):
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["train"]["steps"]
    run = next(s for s in steps if s.get("name") == "Write the train script")["run"]
    script = run.split("<<'TRAIN_PY'\n", 1)[1].rsplit("TRAIN_PY", 1)[0]
    path = Path(work) / "train.py"
    path.write_text(script, encoding="utf-8")
    os.environ["TRAIN_WORK"] = str(Path(work) / "train")
    spec = importlib.util.spec_from_file_location("train", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, path


class Unit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.train, _ = load_train(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_order_puts_dependencies_first_and_keeps_input_order_for_ties(self):
        edges = {"azure": ["common"], "users": ["common", "azure"], "common": []}
        self.assertEqual(self.train.toposort(["azure", "users", "common"], edges, "repository"),
                         ["common", "azure", "users"])
        self.assertEqual(self.train.toposort(["b", "a"], {}, "x"), ["b", "a"])

    def test_a_cycle_fails_and_names_it(self):
        edges = {"a": ["b"], "b": ["c"], "c": ["a"]}
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.toposort(["a", "b", "c"], edges, "repository")
        self.assertIn("repository dependency cycle: a -> b -> c -> a", str(raised.exception))

    def test_ref_overrides_parse_repo_equals_ref_entries_split_on_newlines_and_commas(self):
        os.environ["TRAIN_REF_OVERRIDES"] = "meshNet.Pay=wip/pay, meshNet.Common = wip/common\n\nmeshNet.Users=feature/x\n"
        try:
            self.assertEqual(self.train.ref_overrides(),
                             {"meshNet.Pay": "wip/pay", "meshNet.Common": "wip/common", "meshNet.Users": "feature/x"})
            os.environ["TRAIN_REF_OVERRIDES"] = ""
            self.assertEqual(self.train.ref_overrides(), {})
            os.environ["TRAIN_REF_OVERRIDES"] = "meshNet.Pay"
            with self.assertRaises(self.train.TrainError) as raised:
                self.train.ref_overrides()
            self.assertIn("not of the form repo=ref", str(raised.exception))
        finally:
            os.environ.pop("TRAIN_REF_OVERRIDES", None)

    def test_stamp_is_the_directory_build_props_formula_from_one_reading(self):
        # 2026-10-08 08:40:56 UTC: 2472 whole days since 2020-01-01, 31256 seconds into the day -> 15628.
        self.assertEqual(self.train.stamp(datetime(2026, 10, 8, 8, 40, 56, tzinfo=timezone.utc)), (2472, 15628))
        self.assertEqual(self.train.stamp(datetime(2026, 10, 8, 0, 0, 1, tzinfo=timezone.utc)), (2472, 0))

    def test_conflicting_ref_overrides_are_rejected_in_either_order_and_identical_repeats_are_accepted(self):
        from unittest.mock import patch
        for entries in ("Down=lane,Down=main", "Down=main\nDown=lane"):
            with self.subTest(entries=entries), patch.dict(os.environ, TRAIN_REF_OVERRIDES=entries):
                with self.assertRaises(self.train.TrainError) as raised:
                    self.train.ref_overrides()
                self.assertIn("conflicting ref overrides for Down", str(raised.exception))
        with patch.dict(os.environ, TRAIN_REF_OVERRIDES=" Down = lane,\nDown=lane,Up=main"):
            self.assertEqual(self.train.ref_overrides(), {"Down": "lane", "Up": "main"})

    def test_a_zero_revision_is_named_the_way_nuget_normalizes_it(self):
        self.assertEqual(self.train.normalized_version(2472, 15628, (0, 0)), "0.0.2472.15628")
        self.assertEqual(self.train.normalized_version(2472, 0, (0, 0)), "0.0.2472")

    def test_promotion_names_the_hosts_whose_main_moved_even_when_another_repository_strands(self):
        # The caller fires one deploy for the whole train from hosts-promoted, so a host that moved is named even when the
        # step then fails on a stranded repository, and a stranded host or a package repository is never named.
        from unittest.mock import patch
        out = Path(self.tmp.name) / "github_output"
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        plan = {"version": "0.0.1", "promoted": [], "stranded": [], "release_behind": [], "repos": {
            "Lib": {"repo": "Lib", "sha": "a" * 40}, "Api": {"repo": "Api", "sha": "b" * 40, "host": True},
            "Auth": {"repo": "Auth", "sha": "c" * 40, "host": True}, "Web": {"repo": "Web", "sha": "d" * 40, "host": True}}}

        def promote(plan, name, repo, dest):
            if name == "Web":
                raise self.train.TrainError("refused")
            plan.setdefault("main_moved", []).append(name)
            plan["promoted"].append(name)

        with patch.dict(os.environ, GITHUB_OUTPUT=str(out)), patch.object(self.train, "promote_repo", promote):
            with self.assertRaises(self.train.TrainError):
                self.train.promote_all(plan, ["Lib", "Api", "Auth", "Web"])
        self.assertEqual(out.read_text(), "hosts-promoted=Api,Auth\n")
        out.unlink()
        plan = {**plan, "promoted": [], "main_moved": [], "stranded": [], "repos": {"Lib": plan["repos"]["Lib"]}}
        with patch.dict(os.environ, GITHUB_OUTPUT=str(out)), patch.object(self.train, "promote_repo", promote):
            self.train.promote_all(plan, ["Lib"])
        self.assertEqual(out.read_text(), "hosts-promoted=\n")

    def test_a_failure_stops_only_what_depends_on_it_and_the_build_names_every_failure(self):
        # One run reports everything: Low fails, so Mid (which needs Low) and the host that consumes Mid are not built,
        # while Side and the host that consumes only Side still are. A second, independent failure is named too. The
        # package list publish reads stays empty.
        from unittest.mock import patch
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)

        def repo(name, deps=(), **extra):
            return {"repo": name, "projects": [{"id": f"{name}.Lib"}], **extra}

        plan = {"version": "0.0.1", "train_ids": ["Low.Lib", "Mid.Lib", "Side.Lib"], "dry_run": True,
                "repo_order": ["Low", "Mid", "Side"], "selected": ["Low", "Mid", "Side"],
                "repo_edges": {"Low": [], "Mid": ["Low"], "Side": []},
                "hosts": ["Api", "Auth", "Pay"], "hosts_selected": ["Api", "Auth", "Pay"], "packages": [],
                "repos": {"Low": repo("Low"), "Mid": repo("Mid"), "Side": repo("Side"),
                          "Api": {"repo": "Api", "host": True, "projects": [], "consumes": ["Mid.Lib", "Side.Lib"]},
                          "Auth": {"repo": "Auth", "host": True, "projects": [], "consumes": ["Side.Lib"]},
                          "Pay": {"repo": "Pay", "host": True, "projects": [], "consumes": ["Side.Lib"]}}}
        self.train.PLAN.write_text(json.dumps(plan))
        built = []

        def build_repo(plan, name, repo, train_ids, version, env):
            built.append(name)
            if name in ("Low", "Pay"):
                raise self.train.TrainError(f"command failed (1): dotnet test {name}")
            return [] if repo.get("host") else [{"repo": name, "id": f"{name}.Lib", "version": version}]

        with patch.dict(os.environ, TRAIN_BUILD_JOBS="1"), patch.object(self.train, "build_repo", build_repo):
            with self.assertRaises(self.train.TrainError) as raised:
                self.train.cmd_build()
        self.assertEqual(built, ["Low", "Side", "Auth", "Pay"])
        self.assertIn("2 failed: Low, Pay; held back because of them: Mid, Api. Nothing is published.", str(raised.exception))
        state = json.loads(self.train.PLAN.read_text())
        self.assertEqual(sorted(state["failed"]), ["Low", "Pay"])
        self.assertEqual(state["blocked"], {"Mid": ["Low"], "Api": ["Mid"]})
        self.assertEqual(state["packages"], [])
        summary = Path(self.tmp.name) / "summary.md"
        state.update(ref="release", promoted=[], repo_order=["Low", "Mid", "Side"],
                     repos={n: {**r, "selected": True, "reason": "changed"} for n, r in state["repos"].items()})
        self.train.PLAN.write_text(json.dumps(state))
        with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)):
            self.train.cmd_summary()
        text = summary.read_text()
        self.assertIn("**Failed** (2; nothing is published)", text)
        self.assertIn("- Low: command failed (1): dotnet test Low", text)
        self.assertIn("Held back, because something they need failed: Mid (needs Low), Api (needs Mid).", text)

        # Every repository and host passing: the packages are listed for publish, nothing is recorded as failed.
        built.clear()
        self.train.PLAN.write_text(json.dumps(plan))
        with patch.dict(os.environ, TRAIN_BUILD_JOBS="1"), \
                patch.object(self.train, "build_repo", lambda plan, name, repo, *a: built.append(name) or (
                [] if repo.get("host") else [{"repo": name, "id": f"{name}.Lib"}])):
            self.train.cmd_build()
        self.assertEqual(built, ["Low", "Mid", "Side", "Api", "Auth", "Pay"])
        state = json.loads(self.train.PLAN.read_text())
        self.assertEqual([p["id"] for p in state["packages"]], ["Low.Lib", "Mid.Lib", "Side.Lib"])
        self.assertEqual((state["failed"], state["blocked"]), ({}, {}))

    # --- several repositories at once -----------------------------------------------------------------------------------

    def run_build(self, needs, jobs, hosts=(), fail=(), hold=None):
        """run_build over `needs`, with work that only notes itself: (failed, blocked, the steps in the order they started,
        the most that ran together). `hold` maps a step to one that must have started before it may end."""
        started, together, now, lock = [], [0], [0], threading.Condition()

        def step(kind):
            def go(name):
                with lock:
                    started.append((name, kind))
                    now[0] += 1
                    together[0] = max(together[0], now[0])
                    lock.notify_all()
                    want = (hold or {}).get((name, kind))
                    if want:
                        self.assertTrue(lock.wait_for(lambda: want in started, 10), f"{want} never started beside {name}")
                    now[0] -= 1
                if (name, kind) in fail:
                    raise self.train.TrainError(f"{name} {kind}")
                return [name]
            return go

        packages = {}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            failed, blocked, _ = self.train.run_build(list(needs), list(hosts), {n: set(d) for n, d in needs.items()}, jobs,
                                                      step("packages"), step("tests"), packages)
        self.out = out.getvalue()
        return failed, blocked, started, together[0]

    def test_one_job_finishes_each_repository_with_its_tests_before_the_next(self):
        needs = {"Low": [], "Side": [], "Mid": ["Low"], "Api": ["Mid"]}
        _, _, started, together = self.run_build(needs, 1, hosts=["Api"])
        self.assertEqual(started, [("Low", "packages"), ("Low", "tests"), ("Side", "packages"), ("Side", "tests"),
                                   ("Mid", "packages"), ("Mid", "tests"), ("Api", "packages")])
        self.assertEqual(together, 1)
        failed, blocked, started, _ = self.run_build(needs, 1, hosts=["Api"], fail=[("Low", "tests")])
        self.assertEqual((failed, blocked), ({"Low": "Low tests"}, {"Mid": ["Low"], "Api": ["Mid"]}))
        self.assertNotIn(("Mid", "packages"), started)

    def test_with_several_jobs_a_repository_waits_for_packages_not_for_tests_and_a_host_for_every_package(self):
        # Low's tests end only once Mid's packages have started: waiting for Low's tests would hang here.
        needs = {"Low": [], "Mid": ["Low"], "Side": [], "Api": ["Low"]}
        failed, blocked, started, together = self.run_build(needs, 2, hosts=["Api"],
                                                            hold={("Side", "packages"): ("Mid", "packages"),
                                                                  ("Mid", "packages"): ("Side", "packages"),
                                                                  ("Low", "tests"): ("Api", "packages")})
        self.assertEqual((failed, blocked), ({}, {}))
        self.assertEqual(together, 2)
        self.assertLess(started.index(("Low", "packages")), started.index(("Mid", "packages")))
        # Api names Low only, and still starts after every repository's packages.
        self.assertGreater(started.index(("Api", "packages")),
                           max(started.index((n, "packages")) for n in ("Low", "Mid", "Side")))
        self.assertIn("[Mid] started: Mid (tests)", self.out)

    def test_never_more_than_the_jobs_asked_for(self):
        _, _, started, together = self.run_build({f"R{i}": [] for i in range(9)}, 3)
        self.assertEqual((len(started), len(set(started))), (18, 18))
        self.assertLessEqual(together, 3)

    def test_what_fails_beside_the_failure_it_depends_on_is_blocked_and_not_a_second_failure(self):
        # Mid was already being built when Low's tests failed, and failed too: one cause, one ticket.
        needs = {"Low": [], "Mid": ["Low"], "Top": ["Mid"], "Side": []}
        failed, blocked, started, _ = self.run_build(needs, 2, fail=[("Low", "tests"), ("Mid", "tests"), ("Side", "tests")])
        self.assertEqual(failed, {"Low": "Low tests", "Side": "Side tests"})
        self.assertEqual(blocked, {"Mid": ["Low"], "Top": ["Mid"]})

    def test_an_error_that_is_not_the_train_s_own_still_ends_the_build(self):
        def boom(name):
            raise RuntimeError("disk full")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "disk full"):
            self.train.run_build(["A", "B"], [], {"A": set(), "B": {"A"}}, 2, boom, boom, {})

    def test_the_packages_are_listed_in_train_order_whatever_finished_first(self):
        from unittest.mock import patch
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        names = ["A", "B", "C"]
        self.train.PLAN.write_text(json.dumps({
            "version": "0.0.1", "train_ids": [], "dry_run": True, "repo_order": names, "selected": names, "repo_edges": {},
            "packages": [], "repos": {n: {"repo": n, "projects": []} for n in names}}))
        gate = {n: threading.Event() for n in names}

        def build_repo(plan, name, *rest):
            if name != "C":
                self.assertTrue(gate["C"].wait(10))
            gate[name].set()
            return [{"id": name}]

        with patch.dict(os.environ, TRAIN_BUILD_JOBS="3"), patch.object(self.train, "build_repo", build_repo), \
                patch.object(self.train, "test_repo", lambda *a: None), contextlib.redirect_stdout(io.StringIO()):
            self.train.cmd_build()
        self.assertEqual([p["id"] for p in json.loads(self.train.PLAN.read_text())["packages"]], names)

    def test_the_jobs_follow_the_cpus_unless_they_are_named(self):
        from unittest.mock import patch
        for cpus, jobs in ((1, 1), (3, 1), (7, 1), (8, 2), (16, 4)):
            with patch.object(self.train, "cores", lambda: cpus), patch.dict(os.environ, TRAIN_BUILD_JOBS="0"):
                self.assertEqual(self.train.build_jobs(), jobs)
        with patch.dict(os.environ, TRAIN_BUILD_JOBS="6"):
            self.assertEqual(self.train.build_jobs(), 6)
        for bad in ("-1", "2.5", "x"):
            with patch.dict(os.environ, TRAIN_BUILD_JOBS=bad), self.assertRaises(self.train.TrainError):
                self.train.build_jobs()

    def test_a_container_s_cpu_quota_counts_and_no_quota_is_the_machine(self):
        from unittest.mock import patch
        def with_files(files):
            def read(path, *a, **k):
                if str(path) in files:
                    return files[str(path)]
                raise FileNotFoundError(path)
            with patch.object(self.train.Path, "read_text", read), patch.object(self.train.os, "cpu_count", lambda: 32):
                return self.train.cores()
        v1 = "/sys/fs/cgroup/cpu/cpu.cfs_{}_us"
        self.assertEqual(with_files({"/sys/fs/cgroup/cpu.max": "300000 100000\n"}), 3)
        self.assertEqual(with_files({"/sys/fs/cgroup/cpu.max": "50000 100000\n"}), 1)
        self.assertEqual(with_files({"/sys/fs/cgroup/cpu.max": "max 100000\n"}), 32)
        self.assertEqual(with_files({v1.format("quota"): "1600000\n", v1.format("period"): "100000\n"}), 16)
        self.assertEqual(with_files({v1.format("quota"): "-1\n", v1.format("period"): "100000\n"}), 32)
        self.assertEqual(with_files({}), 32)

    def test_each_line_of_a_command_names_its_repository_when_several_run(self):
        script = Path(self.tmp.name) / "two.py"
        script.write_text("print('one')\nprint('two')\n")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.train.LANE.prefix = "[Lib] "
            try:
                self.train.run_reported([sys.executable, script])
            finally:
                self.train.LANE.prefix = ""
        self.assertIn("[Lib] one\n[Lib] two\n", out.getvalue())

    # --- what failed, for Merryn (merryn-report sends it, one blocker ticket per entry) --------------------------------

    TEST_OUTPUT = """\
  Lib.Tests -> /w/src/Lib/Lib/Lib.Tests/bin/Release/net11.0/Lib.Tests.dll
[xUnit.net 00:05:09.60]     Lib.Tests.SeedTests.Every_property_has_a_seed [FAIL]
  Failed Lib.Tests.SeedTests.Every_property_has_a_seed [8 ms]
  Error Message:
   Assert.Equal() Failure: Collections differ
Expected: ["A", "B"]
Actual:   ["A"]
  Stack Trace:
     at Lib.Tests.SeedTests.Every_property_has_a_seed() in /w/src/Lib/SeedTests.cs:line 189
  Failed Lib.Tests.SeedTests.Other(name: "a.b (c)", n: 1) [1 m 2 s]
  Error Message:
   not kept: the class is reported once
  Failed Lib.Tests.Outer+PlanTests.Startup_plan [< 1 ms]
  Error Message:
   Missing containers: plans
  Stack Trace:
  Failed A display name with no class [3 ms]
Failed!  - Failed:     4, Passed:  9391, Skipped:     0, Total:  9395, Duration: 9 m 56 s - Lib.Tests.dll (net11.0)
"""

    def read(self, text):
        reader = self.train.FailureReader()
        for line in text.splitlines(True):
            reader.feed(line)
        return reader.failures()

    def test_a_test_run_s_output_names_each_failing_class_once_with_its_first_message(self):
        found = self.read(self.TEST_OUTPUT)
        self.assertEqual([f.get("test") or f["code"] for f in found], ["SeedTests", "Outer+PlanTests", "test-failed"])
        self.assertEqual(found[0]["message"], "Lib.Tests.SeedTests.Every_property_has_a_seed\n"
                         "Assert.Equal() Failure: Collections differ\nExpected: [\"A\", \"B\"]\nActual:   [\"A\"]\n"
                         "(and 1 more like it in this run)")
        self.assertEqual(found[1]["message"], "Lib.Tests.Outer+PlanTests.Startup_plan\nMissing containers: plans")

    def test_a_build_s_output_names_each_error_code_once_per_project(self):
        error = "/w/src/Lib/Api/Host.cs(12,5): error CS0535: 'Host' does not implement 'IHost.Run()' [/w/src/Lib/Api/meshNet.Api.csproj::TargetFramework=net11.0]"
        found = self.read("\n".join([
            "/w/src/Lib/A.cs(1,1): warning CS0618: 'X' is obsolete: error-prone [/w/src/Lib/A.csproj]", error, "\x1b[31m" + error + "\x1b[0m",
            "/w/src/Lib/Down.csproj : error NU1605: Warning As Error: Detected package downgrade [/w/src/Lib/All.slnx]",
            "MSBUILD : error MSB1009: Project file does not exist.", "Build FAILED.", "    2 Error(s)"]) + "\n")
        self.assertEqual([(f.get("project"), f["code"]) for f in found],
                         [("meshNet.Api", "CS0535"), ("Down", "NU1605"), (None, "MSB1009")])  # a solution's restore error: the project it names
        self.assertEqual(found[0]["message"], "'Host' does not implement 'IHost.Run()'")  # printed twice, one error
        found = self.read("".join(f"/w/A.cs({n},1): error CS0103: The name 'x{n}' does not exist [/w/A.csproj]\n" for n in (1, 2, 3, 1, 2, 3)))
        self.assertEqual([f["message"] for f in found], ["The name 'x1' does not exist\n(and 2 more like it in this run)"])

    def test_a_single_project_s_restore_error_names_that_project(self):
        found = self.read("/w/R.csproj : error NU1102: Unable to find package X with version (>= 9)\n"
                          "/w/R.csproj : error NU1102:   - Found 85 version(s) in nuget.org [ Nearest version: 2.9.3 ]\n")
        self.assertEqual([(f.get("project"), f["code"]) for f in found], [("R", "NU1102")])

    def test_a_display_name_with_a_dot_is_not_a_class_and_a_huge_line_costs_nothing(self):
        found = self.read("  Failed appsettings.json is valid [1 ms]\n" + "x: error CS1: " + " " * 1_000_000 + "y\n")
        self.assertEqual([(f.get("test"), f.get("code")) for f in found], [(None, "test-failed")])

    def test_a_compiler_error_a_failed_test_prints_is_the_test_s_message_not_a_build_error(self):
        found = self.read("  Failed Gen.Tests.RoslynTests.Compiles [8 ms]\n  Error Message:\n   (3,1): error CS0103: no x\n  Standard Output Messages:\n"
                          " Program.cs(1,1): error CS0246: no y\n/w/B.cs(1,1): error CS0535: real [/w/B.csproj]\n")
        self.assertEqual([(f.get("test"), f.get("code")) for f in found], [("RoslynTests", None), (None, "CS0535")])
        self.assertIn("(3,1): error CS0103: no x", found[0]["message"])

    def test_the_failures_output_fits_one_environment_variable(self):
        many = [{"repo": "Lib", "test": f"T{i}", "message": "\u2192" * 600} for i in range(60)]
        text = self.train.failures_output(many)
        self.assertLessEqual(len(text.encode()), self.train.FAILURES_BYTES)
        self.assertEqual(json.loads(text), many[:len(json.loads(text))])
        self.assertEqual(len(json.loads(self.train.failures_output([{"repo": "Lib", "code": "x"}] * 60))), 40)

    def test_a_reported_command_s_output_reaches_the_log_and_its_failure_names_what_broke(self):
        script = Path(self.tmp.name) / "out.py"
        script.write_text("import sys\nprint(" + repr(self.TEST_OUTPUT) + ")\nsys.exit(int(sys.argv[1]))\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(self.train.TrainError) as raised:
            self.train.run_reported([sys.executable, script, "3"])
        self.assertIn("command failed (3)", str(raised.exception))
        self.assertEqual(len(raised.exception.failures), 3)
        self.assertIn("Failed!  - Failed:     4", out.getvalue())
        with contextlib.redirect_stdout(out):
            self.train.run_reported([sys.executable, script, "0"])  # a command that passes fails nothing

    def test_a_reported_command_ends_when_it_exits_even_if_a_server_it_left_running_holds_its_output(self):
        from unittest.mock import patch
        script = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)']); print('done')"
        real, joined = threading.Thread.join, []

        def join(thread, timeout=None):
            joined.append(timeout)
            return real(thread, 0.5)

        started = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()), patch.object(threading.Thread, "join", join):
            self.train.run_reported([sys.executable, "-c", script])
        self.assertEqual(joined, [15])
        self.assertLess(time.monotonic() - started, 6)

    def test_a_command_still_running_when_the_time_is_up_is_stopped_with_everything_it_started(self):
        from unittest.mock import patch
        pid = Path(self.tmp.name) / "pid"
        # The child ignores the polite signal, as a hung test host may.
        child = ("import os, pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 f"pathlib.Path({str(pid)!r}).write_text(str(os.getpid())); time.sleep(60)")
        script = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]).wait()"
        started = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()), patch.object(self.train, "DEADLINE", started + 3):
            with self.assertRaises(self.train.OutOfTime) as raised:
                self.train.run_reported([sys.executable, "-c", script])
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn("the build's time was up", str(raised.exception))
        self.assertEqual(raised.exception.failures, [])
        state = Path(f"/proc/{pid.read_text()}/stat")
        self.assertTrue(not state.exists() or state.read_text().rsplit(")", 1)[1].split()[0] == "Z")
        with patch.object(self.train, "DEADLINE", time.monotonic() - 1), patch.object(self.train.subprocess, "Popen") as popen:
            with self.assertRaises(self.train.OutOfTime):
                self.train.run_reported(["dotnet", "test", "A.slnx"])
        popen.assert_not_called()

    def test_a_stopped_command_that_had_already_named_a_failure_is_a_failure(self):
        from unittest.mock import patch
        line = "  Failed Api.Tests.OrderTests.Ships_it [12 ms]"
        script = f"import time; print({line!r}, flush=True); time.sleep(60)"
        with contextlib.redirect_stdout(io.StringIO()), patch.object(self.train, "DEADLINE", time.monotonic() + 3):
            with self.assertRaises(self.train.TrainError) as raised:
                self.train.run_reported([sys.executable, "-c", script])
        self.assertNotIsInstance(raised.exception, self.train.OutOfTime)
        self.assertEqual(len(raised.exception.failures), 1)

    def test_out_of_time_does_not_hide_a_failure_in_what_depends_on_it(self):
        late, real, both = self.train.OutOfTime("late"), self.train.TrainError("real"), threading.Barrier(2)
        needs = {"Low": set(), "Up": {"Low"}}

        def tests_of(name):
            both.wait(10)
            raise late if name == "Low" else real

        with contextlib.redirect_stdout(io.StringIO()):
            failed, blocked, errors = self.train.run_build(list(needs), [], needs, 2, lambda name: [], tests_of, {})
        self.assertEqual((sorted(failed), blocked), (["Low", "Up"], {}))
        # Both late: one cause, and what never started is held back as before.
        both.reset()
        real = late
        with contextlib.redirect_stdout(io.StringIO()):
            failed, blocked, errors = self.train.run_build(list(needs), [], needs, 2, lambda name: [], tests_of, {})
        self.assertEqual((sorted(failed), blocked), (["Low"], {"Up": ["Low"]}))

    def test_out_of_time_fails_the_build_without_blaming_a_repository(self):
        from unittest.mock import patch
        plan = {"train_ids": [], "version": "1.2.3.4", "selected": ["Low", "Side"], "hosts_selected": [], "repo_order": ["Low", "Side"],
                "repo_edges": {}, "repos": {n: {"repo": n, "projects": [], "test": True} for n in ("Low", "Side")}}
        for bad in ("-1", "1.5", "x"):
            with patch.dict(os.environ, TRAIN_BUILD_MINUTES=bad), self.assertRaises(self.train.TrainError):
                self.train.build_deadline()
        for none in ("", "0"):
            with patch.dict(os.environ, TRAIN_BUILD_MINUTES=none):
                self.assertIsNone(self.train.build_deadline())
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        self.train.PLAN.write_text(json.dumps(plan))
        out = Path(self.tmp.name) / "out"

        def build_repo(plan, name, *_):
            if name == "Side":
                raise self.train.OutOfTime("not started, the build's time was up")
            raise self.train.TrainError("command failed (1): dotnet test Low")

        with patch.dict(os.environ, TRAIN_BUILD_MINUTES="160", TRAIN_BUILD_JOBS="1", GITHUB_OUTPUT=str(out)), \
                patch.object(self.train, "build_repo", build_repo), patch.object(self.train, "DEADLINE", None):
            with self.assertRaises(self.train.TrainError) as raised:
                self.train.cmd_build()
        self.assertIn("2 failed: Low, Side; of these, out of time and not at fault: Side. Run the train again", str(raised.exception))
        self.assertIn("Nothing is published.", str(raised.exception))
        self.assertEqual(json.loads(self.train.PLAN.read_text())["packages"], [])
        self.assertIn('"repo":"Low"', out.read_text())
        self.assertNotIn("Side", out.read_text())

    def test_a_trusted_stage_refuses_a_reported_dotnet_command_too(self):
        self.train.trusted_stage()
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.run_reported(["dotnet", "test", "A.slnx"])
        self.assertIn("a trusted stage runs no repository code", str(raised.exception))

    def test_the_build_hands_on_every_failed_repository_s_failures_bounded_and_nothing_when_it_passes(self):
        from unittest.mock import patch
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        names = ["Many", "Plain", "Good"]
        plan = {"version": "0.0.1", "train_ids": [], "dry_run": True, "repo_order": names, "selected": names,
                "repo_edges": {}, "packages": [], "repos": {n: {"repo": n, "projects": []} for n in names}}
        many = [{"test": f"T{i}Tests", "message": "m"} for i in range(25)]

        def build_repo(plan, name, *rest):
            if name == "Many":
                raise self.train.TrainError("command failed (1): dotnet test", many)
            if name == "Plain":
                raise self.train.TrainError("Lib.Core packed at the wrong version")
            return []

        out = Path(self.tmp.name) / "github_output"
        self.train.PLAN.write_text(json.dumps(plan))
        with patch.dict(os.environ, GITHUB_OUTPUT=str(out)), patch.object(self.train, "build_repo", build_repo):
            with self.assertRaises(self.train.TrainError):
                self.train.cmd_build()
        key, _, value = out.read_text().partition("=")
        self.assertEqual((key, value.count("\n")), ("failures", 1))
        listed = json.loads(value)
        self.assertEqual([f["repo"] for f in listed], ["Many"] * 10 + ["Plain"])
        self.assertEqual(listed[0], {"repo": "Many", "test": "T0Tests", "message": "m"})
        self.assertEqual(listed[-1], {"repo": "Plain", "code": "build-failed", "message": "Lib.Core packed at the wrong version"})

        out.unlink()
        self.train.PLAN.write_text(json.dumps(plan))
        with patch.dict(os.environ, GITHUB_OUTPUT=str(out)), patch.object(self.train, "build_repo", lambda *a: []):
            self.train.cmd_build()
        self.assertFalse(out.exists())

    def test_a_failure_s_message_holds_no_token_code_fence_or_control_character_and_is_bounded(self):
        from unittest.mock import patch
        with patch.dict(os.environ, PACKAGES_TOKEN="tok-12345"):
            text = self.train.failure_text("a ```b``` \x07tok-12345\n" + "x" * 5000)
        self.assertTrue(text.startswith("a '''b''' ***\nxxx"))
        self.assertEqual(len(text), 600)

    def test_a_host_whose_main_moved_but_whose_tag_push_failed_is_still_named_for_the_deploy(self):
        # The real promote_repo against a stubbed git: main's push succeeds, the tag push fails. The host is stranded
        # (not tagged), but prod would lag main without a deploy, so hosts-promoted still names it.
        from unittest.mock import patch
        out = Path(self.tmp.name) / "github_output"
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        pushes = []

        def git(args, cwd=None, capture=False):
            if args[:1] == ["push"]:
                pushes.append(args[-1])
                if args[-1].startswith("refs/tags/"):
                    raise self.train.TrainError("tag push refused")
            return ""

        self.train.approve("o", ["Api", "Auth"])
        plan = {"org": "o", "version": "0.0.1", "ref": "release", "promoted": [], "stranded": [], "release_behind": [], "repos": {
            "Api": {"repo": "Api", "sha": "b" * 40, "main": "a" * 40, "host": True},
            "Auth": {"repo": "Auth", "sha": "c" * 40, "main": "c" * 40, "host": True}}}
        with patch.dict(os.environ, GITHUB_OUTPUT=str(out)), patch.object(self.train, "git", git), \
                patch.object(self.train, "run", lambda *a, **k: None):
            with self.assertRaises(self.train.TrainError):
                self.train.promote_all(plan, ["Api", "Auth"])
        self.assertIn("b" * 40 + ":refs/heads/main", pushes)
        self.assertEqual([s["repo"] for s in plan["stranded"]], ["Api", "Auth"])
        self.assertEqual(plan["promoted"], [])
        # Api's main moved here; Auth's main already was the sha. Both are on main, so both are named.
        self.assertEqual(out.read_text(), "hosts-promoted=Api,Auth\n")

    def test_manifest_accepts_names_and_objects_and_refuses_duplicates(self):
        path = Path(self.tmp.name) / "m.json"
        path.write_text(json.dumps({"org": "o", "repos": ["A", {"repo": "B", "solution": "B.Tests.slnx", "test": False}]}))
        manifest = self.train.load_manifest(path)
        self.assertEqual([r["repo"] for r in manifest["repos"]], ["A", "B"])
        self.assertEqual(manifest["repos"][1]["solution"], "B.Tests.slnx")
        self.assertFalse(manifest["repos"][1]["test"])
        path.write_text(json.dumps({"org": "o", "repos": ["A", "a"]}))
        with self.assertRaises(self.train.TrainError):
            self.train.load_manifest(path)

    def test_test_env_is_the_top_level_map_overlaid_by_the_repo_s_own(self):
        path = Path(self.tmp.name) / "m.json"
        path.write_text(json.dumps({"org": "o", "test-env": {"COSMOS_EMULATOR_OPTIONAL": "1"},
                                    "repos": ["A", {"repo": "B", "test-env": {"COSMOS_EMULATOR_OPTIONAL": "0", "X": "y"}}]}))
        manifest = self.train.load_manifest(path)
        self.assertEqual(manifest["repos"][0]["test-env"], {"COSMOS_EMULATOR_OPTIONAL": "1"})
        self.assertEqual(manifest["repos"][1]["test-env"], {"COSMOS_EMULATOR_OPTIONAL": "0", "X": "y"})
        path.write_text(json.dumps({"org": "o", "repos": [{"repo": "A", "test-env": {"N": 1}}]}))
        with self.assertRaises(self.train.TrainError):
            self.train.load_manifest(path)

    # --- Hosts (Phase 2): built and tested in the train's sequence, never packed --------------------------------------

    def test_manifest_hosts_take_build_and_test_targets_and_the_top_level_test_env(self):
        path = Path(self.tmp.name) / "m.json"
        path.write_text(json.dumps({"org": "o", "test-env": {"COSMOS_EMULATOR_OPTIONAL": "1"}, "repos": ["A"], "hosts": [
            {"repo": "meshNet", "deploy": "dispatch-deploy", "pins": "exact", "build": "meshNet.Api.slnx",
             "solution": "meshNet.Tests.slnx", "test-args": "--filter X"},
            "Plain"]}))
        hosts = self.train.load_manifest(path)["hosts"]
        self.assertEqual([h["repo"] for h in hosts], ["meshNet", "Plain"])
        self.assertTrue(all(h["host"] for h in hosts))
        self.assertEqual((hosts[0]["build"], hosts[0]["solution"], hosts[0]["test-args"], hosts[0]["deploy"]),
                         ("meshNet.Api.slnx", "meshNet.Tests.slnx", "--filter X", "dispatch-deploy"))
        self.assertEqual(hosts[1]["test-env"], {"COSMOS_EMULATOR_OPTIONAL": "1"})
        self.assertTrue(hosts[1]["test"])
        for bad in ({"org": "o", "repos": ["A"], "hosts": ["a"]},           # a repo and a host at once
                    {"org": "o", "repos": ["A"], "hosts": ["H", "h"]},      # a host twice
                    {"org": "o", "repos": ["A"], "hosts": [{"deploy": "x"}]}):
            path.write_text(json.dumps(bad))
            with self.assertRaises(self.train.TrainError):
                self.train.load_manifest(path)

    # --- Frontends (coordinator:C142): static web clients, gated in a job with no secret, promoted after the deploy --

    def test_no_workflow_here_restores_a_cache_by_prefix(self):
        # coordinator:C150: a frontend gate runs untrusted npm code in the caller's cache scope, so a prefix restore in
        # any reusable workflow a tenant calls could hand it a planted entry next to a token.
        for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
            workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
            for name, job in workflow.get("jobs", {}).items():
                for step in job.get("steps", []):
                    uses = str(step.get("uses", ""))
                    if uses.startswith("actions/cache"):
                        self.assertNotIn("restore-keys", step.get("with", {}), f"{path.name} job {name}")
                    if uses.startswith("actions/setup-"):
                        self.assertNotIn("cache", step.get("with", {}), f"{path.name} job {name}: {uses} caches")

    def test_dotnet_validate_can_turn_its_nuget_cache_off(self):
        # coordinator:C150: an exact key is plantable too, so a frontend tenant turns the cache off entirely.
        workflow = yaml.safe_load((ROOT / ".github/workflows/dotnet-validate.yml").read_text(encoding="utf-8"))
        on = workflow.get("on") or workflow[True]
        self.assertEqual(on["workflow_call"]["inputs"]["nuget-cache"]["type"], "boolean")
        caches = [step for job in workflow["jobs"].values() for step in job.get("steps", [])
                  if str(step.get("uses", "")).startswith("actions/cache")]
        self.assertTrue(caches)
        for step in caches:
            self.assertEqual(step.get("if"), "${{ inputs.nuget-cache }}")

    def test_manifest_frontends_take_a_gate_default_to_npm_and_refuse_duplicates_and_empty_gates(self):
        path = Path(self.tmp.name) / "m.json"
        path.write_text(json.dumps({"org": "o", "repos": ["A"], "hosts": ["H"], "frontends": [
            "Web.Plain", {"repo": "Web.Vocab", "gate": ["npm ci", "node --test test/*.test.mjs", "npm run build"]}]}))
        frontends = self.train.load_manifest(path)["frontends"]
        self.assertEqual([f["repo"] for f in frontends], ["Web.Plain", "Web.Vocab"])
        self.assertTrue(all(f["frontend"] and not f["test"] for f in frontends))
        self.assertEqual(frontends[0]["gate"], ["npm ci", "npm test", "npm run build"])
        self.assertEqual(frontends[1]["gate"], ["npm ci", "node --test test/*.test.mjs", "npm run build"])
        path.write_text(json.dumps({"org": "o", "repos": ["A"]}))
        self.assertEqual(self.train.load_manifest(path)["frontends"], [])       # an old manifest has none
        for bad in ({"org": "o", "repos": ["A"], "frontends": ["a"]},                 # a repo and a frontend at once
                    {"org": "o", "repos": ["A"], "hosts": ["H"], "frontends": ["h"]},  # a host and a frontend at once
                    {"org": "o", "repos": ["A"], "frontends": ["W", "w"]},            # a frontend twice
                    {"org": "o", "repos": ["A"], "frontends": [{"gate": ["npm test"]}]},
                    {"org": "o", "repos": ["A"], "frontends": [{"repo": "W", "gate": []}]},
                    {"org": "o", "repos": ["A"], "frontends": [{"repo": "W", "gate": "npm test"}]},
                    {"org": "o", "repos": ["A"], "frontends": [{"repo": "W", "gate": ["npm test", " "]}]},
                    {"org": "o", "repos": ["A"], "frontends": [{"repo": "W", "gate": ["npm test"], "shards": 4}]},  # no $GATE_SHARD
                    *({"org": "o", "repos": ["A"], "frontends": [{"repo": "W", "gate": ["t $GATE_SHARD"], "shards": n}]}
                      for n in (0, 21, "4", True, 1.5))):
            path.write_text(json.dumps(bad))
            with self.assertRaises(self.train.TrainError, msg=json.dumps(bad)):
                self.train.load_manifest(path)

    def test_a_frontend_rides_only_when_its_ref_is_ahead_of_main(self):
        front = {"ref": "release", "tag": {"tag": "train/0.0.9.1"}}
        self.assertEqual(self.train.select_frontend(front, True),
                         (True, "release is ahead of main; gated in the frontend-gates job, promoted after the deploy"))
        self.assertEqual(self.train.select_frontend(front, False), (False, "unchanged since train/0.0.9.1"))
        self.assertEqual(self.train.select_frontend({"ref": "release"}, False), (False, "unchanged"))

    def test_the_gate_job_holds_no_secret_and_no_permission_and_frontends_ready_needs_it_to_pass(self):
        # The gate runs the frontend's scripts and every npm dependency's install script. Sharing the train job would hand
        # them its tokens (/proc/<parent>/environ, $GITHUB_ENV, the train script, the local feed), so it gets its own job.
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        gates = workflow["jobs"]["frontend-gates"]
        self.assertEqual(gates["permissions"], {})
        # The archives and their digests come from the trusted source job (coordinator:C155), not the build.
        self.assertEqual(gates["needs"], "source")
        self.assertNotIn("secrets", json.dumps(gates))
        self.assertNotIn("TOKEN", json.dumps(gates))
        self.assertEqual(gates["strategy"]["matrix"]["frontend"], "${{ fromJSON(needs.source.outputs.frontends-matrix) }}")
        self.assertFalse(gates["strategy"]["fail-fast"])
        for job in ("source", "train", "release"):
            self.assertNotIn("setup-node", json.dumps(workflow["jobs"][job]["steps"]), job)  # no train job runs node
        # GitHub refuses the runner context in a job's env (the whole workflow then fails to load): only in steps.
        for name, job in workflow["jobs"].items():
            self.assertNotIn("runner.", json.dumps(job.get("env", {})), name)
        ready = (workflow.get("on") or workflow[True])["workflow_call"]["outputs"]["frontends-ready"]["value"]
        # Every gate passed in this run, or the source job left no gate to run because each passed before on the same commit.
        self.assertEqual(ready, "${{ (jobs.frontend-gates.result == 'success' || (jobs.frontend-gates.result == 'skipped' && "
                                "jobs.source.outputs.frontends-matrix == '[]')) && jobs.release.outputs.frontends-promotable || '' }}")

    def test_frontends_promotable_is_written_only_when_nothing_stranded(self):
        from unittest.mock import patch
        out = Path(self.tmp.name) / "github_output"
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)

        def plan(stranding):
            return {"version": "0.0.1", "verified": True, "promoted": [], "stranded": [], "release_behind": [], "selected": ["Lib"],
                    "hosts_selected": ["Api"], "frontends_selected": ["Web.Vocab", "Web.Pay"], "repos": {
                        "Lib": {"repo": "Lib", "sha": "a" * 40}, "Api": {"repo": "Api", "sha": "b" * 40, "host": True,
                                                                         "strand": stranding},
                        # The build's own idea of the frontends' shas is not what is promotable: the source stage's is.
                        "Web.Vocab": {"repo": "Web.Vocab", "sha": "e" * 40, "frontend": True},
                        "Web.Pay": {"repo": "Web.Pay", "sha": "f" * 40, "frontend": True}}}

        record = json.dumps({"repos": {}, "frontends": [{"repo": "Web.Vocab", "sha": "c" * 40},
                                                        {"repo": "Web.Pay", "sha": "d" * 40}]})
        self.train.VERIFIED.parent.mkdir(parents=True, exist_ok=True)
        self.train.VERIFIED.write_text("{}")                                     # the release stage verified this plan
        manifest = Path(self.tmp.name) / "m.json"
        manifest.write_text(json.dumps({"org": "o", "repos": ["Lib"], "hosts": ["Api"], "frontends": ["Web.Vocab", "Web.Pay"]}))
        promoted = []

        def promote(plan, name, repo, dest):
            if repo.get("strand"):
                raise self.train.TrainError("refused")
            promoted.append(name)
            plan.setdefault("main_moved", []).append(name)
            plan["promoted"].append(name)

        for stranding in (False, True):
            promoted.clear()
            self.train.write_trusted_plan(plan(stranding))
            with patch.dict(os.environ, GITHUB_OUTPUT=str(out), TRAIN_SOURCE_RECORD=record, TRAIN_MANIFEST=str(manifest)), \
                    patch.object(self.train, "promote_repo", promote):
                if stranding:
                    with self.assertRaises(self.train.TrainError):
                        self.train.cmd_promote()
                else:
                    self.train.cmd_promote()
            self.assertEqual(promoted, ["Lib"] if stranding else ["Lib", "Api"])   # never a frontend here
            lines = out.read_text().splitlines()
            out.unlink()
            if stranding:
                self.assertEqual(lines, ["hosts-promoted="])
            else:
                self.assertEqual(lines, ["hosts-promoted=Api",
                                         f"frontends-promotable=Web.Vocab={'c' * 40},Web.Pay={'d' * 40}"])

    def test_the_summary_lists_frontends_after_the_hosts(self):
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        self.train.PLAN.write_text(json.dumps({
            "version": "0.0.1.1", "dry_run": True, "ref": "release", "repo_order": ["Lib"], "selected": [],
            "repo_edges": {"Lib": []}, "packages": [], "promoted": [], "hosts": [], "frontends": ["Web.Vocab"],
            "frontends_selected": ["Web.Vocab"], "decisions": {}, "ship": {}, "repos": {
                "Lib": {"selected": False, "reason": "unchanged"},
                "Web.Vocab": {"selected": True, "reason": "release is ahead of main", "items": ["vocab:V806"]}}}))
        summary = Path(self.tmp.name) / "summary.md"
        from unittest.mock import patch
        with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)):
            self.train.cmd_summary()
        text = summary.read_text()
        self.assertIn("| Web.Vocab (frontend) | yes | release is ahead of main | — | vocab:V806 |", text)
        self.assertIn("Frontends: 1 considered, 1 gated in the frontend-gates job and promoted after the deploy.", text)

    def live_plan(self, **extra):
        return {"org": "o", "ref": "release", "version": "0.1.2531.40112", "dry_run": False, "repo_order": ["Lib"],
                "repo_edges": {"Lib": []}, "selected": ["Lib"], "promoted": ["Lib", "Api"], "stranded": [],
                "packages": [{"id": "Lib.Core", "version": "0.1.2531.40112", "repo": "Lib", "dependencies": []}],
                "hosts": ["Api"], "hosts_selected": ["Api"], "frontends": ["Web.Vocab"], "frontends_selected": ["Web.Vocab"],
                "repos": {"Lib": {"selected": True, "reason": "changed", "sha": "a" * 40, "items": ["lib:L1", "lib:L2"],
                                  "tag": {"tag": "train/0.1.2530.9", "sha": "9" * 40}},
                          "Api": {"selected": True, "reason": "consumes", "sha": "b" * 40, "items": [], "host": True, "tag": None},
                          "Web.Vocab": {"selected": True, "reason": "ahead", "sha": "c" * 40, "items": ["vocab:V1"], "frontend": True,
                                        "tag": {"tag": "train/0.1.2529.1", "sha": "8" * 40}}},
                "decisions": {}, "ship": {}, **extra}

    def record_env(self, dry_run=False, **extra):
        """The release job's record environment: the manifest the plan's names must be in, and the run's own flag."""
        manifest = Path(self.tmp.name) / "record-manifest.json"
        manifest.write_text(json.dumps({"org": "o", "repos": ["Lib"], "hosts": ["Api"], "frontends": ["Web.Vocab"]}))
        return {"TRAIN_MANIFEST": str(manifest), "TRAIN_DRY_RUN": "true" if dry_run else "false", **extra}

    def test_a_live_train_names_what_it_shipped_for_merryn_and_releases_each_tagged_repository_on_github(self):
        # 2026-12-02: Merryn's Releases screen listed one release of a month of trains, with no tickets. The run now hands
        # merryn-report what it shipped (per repository its tag, commit and the item keys since the previous train), and
        # every repository it tagged gets a GitHub release on that tag listing the pull requests since the previous one.
        from unittest.mock import patch
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        self.train.write_trusted_plan(self.live_plan())
        out = Path(self.tmp.name) / "github_output"
        posted = []

        class Response:
            status = 201
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def urlopen(request, timeout=None):
            posted.append((request.full_url, json.loads(request.data), dict(request.header_items())))
            return Response()

        with patch.dict(os.environ, GITHUB_OUTPUT=str(out), REPOS_TOKEN="t0ken", MERRYN_URL="", **self.record_env()), \
                patch.object(self.train.urllib.request, "urlopen", urlopen):
            self.train.cmd_record()
        summary = json.loads(out.read_text().split("merryn-release=", 1)[1])
        self.assertEqual(summary["version"], "0.1.2531.40112")
        self.assertEqual([(r["repo"], r.get("frontend", False)) for r in summary["repos"]],
                         [("o/Lib", False), ("o/Api", False), ("o/Web.Vocab", True)])
        lib = summary["repos"][0]
        self.assertEqual((lib["sha"], lib["tag"], lib["previousTag"], lib["items"]),
                         ("a" * 40, "train/0.1.2531.40112", "train/0.1.2530.9", ["lib:L1", "lib:L2"]))
        self.assertEqual(summary["packages"], [{"name": "Lib.Core", "version": "0.1.2531.40112", "repo": "o/Lib"}])
        # A GitHub release on each repository this run tagged (not the frontend: the caller promotes and tags it later).
        self.assertEqual([url for url, _, _ in posted], ["https://api.github.com/repos/o/Lib/releases", "https://api.github.com/repos/o/Api/releases"])
        url, body, headers = posted[0]
        self.assertEqual(body["tag_name"], "train/0.1.2531.40112")
        self.assertEqual(body["previous_tag_name"], "train/0.1.2530.9")
        self.assertTrue(body["generate_release_notes"])
        self.assertIn("lib:L1, lib:L2", body["body"])
        self.assertNotIn("previous_tag_name", posted[1][1])

    def test_record_acts_only_on_a_marked_plan_for_manifest_repositories_this_job_promoted_on_a_live_run(self):
        """coordinator:C155 review: the build's plan.json reaches the release job, and build code writes it. record creates
        GitHub releases, the merryn-release output and the Merryn record only from a plan a trusted stage of its own job
        wrote (marked), only for manifest repositories that plan promoted, and only when the run itself is live."""
        from unittest.mock import patch
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        out = Path(self.tmp.name) / "github_output"

        def record(env, write):
            posted = []

            class Response:
                status = 201
                def __enter__(self): return self
                def __exit__(self, *a): return False

            write()
            if out.exists():
                out.unlink()
            with patch.dict(os.environ, GITHUB_OUTPUT=str(out), REPOS_TOKEN="t0ken", MERRYN_URL="http://merryn.invalid/r",
                            MERRYN_TOKEN="m", **env), \
                    patch.object(self.train.urllib.request, "urlopen",
                                 lambda request, timeout=None: posted.append(request.full_url) or Response()):
                self.train.cmd_record()
            return posted, out.read_text() if out.exists() else ""

        forged = self.live_plan(promoted=["Lib", "meshent/any-repo-the-pat-can-write", "Elsewhere", "Api"],
                                stranded=[{"repo": "Lib", "base": "0" * 40, "sha": "0" * 40, "reason": "x"}])
        # The build's plan, unmarked (intake extracts it as is): nothing at all.
        posted, outputs = record(self.record_env(), lambda: self.train.PLAN.write_text(json.dumps(forged)))
        self.assertEqual((posted, outputs), ([], ""))
        # A marked plan changed afterwards is the build's again.
        def changed():
            self.train.write_trusted_plan(self.live_plan())
            self.train.PLAN.write_text(json.dumps(forged))
        posted, outputs = record(self.record_env(), changed)
        self.assertEqual((posted, outputs), ([], ""))
        # A marked plan that says live, under a dry-run dispatch: the run's own flag wins, nothing is sent.
        posted, outputs = record(self.record_env(dry_run=True), lambda: self.train.write_trusted_plan(forged))
        self.assertEqual((posted, outputs), ([], ""))
        # A marked live plan: a release only for the manifest's repositories, under the manifest's organization.
        posted, outputs = record(self.record_env(), lambda: self.train.write_trusted_plan(forged))
        self.assertEqual(posted, ["https://api.github.com/repos/o/Lib/releases", "https://api.github.com/repos/o/Api/releases",
                                  "http://merryn.invalid/r"])
        summary = json.loads(outputs.split("merryn-release=", 1)[1])
        self.assertEqual([r["repo"] for r in summary["repos"]], ["o/Lib", "o/Api", "o/Web.Vocab"])

    def test_pins_are_never_rewritten_through_a_symbolic_link(self):
        """coordinator:C155 review (LOW): the release stage rewrites pins in its own checkouts; a .csproj or
        Directory.Packages.props that is a link (or under a linked folder) would carry the write outside the repository."""
        root = Path(self.tmp.name)
        outside = root / "outside"
        (outside / "Lib").mkdir(parents=True)
        pinned = '<Project><ItemGroup><PackageReference Include="Up.Lib" Version="0.0.1.1" /></ItemGroup></Project>'
        (outside / "Lib" / "Lib.csproj").write_text(pinned)
        (outside / "Directory.Packages.props").write_text(pinned.replace("PackageReference", "PackageVersion"))
        repo = root / "repo"
        (repo / "Own").mkdir(parents=True)
        (repo / "Own" / "Own.csproj").write_text(pinned)
        (repo / "Linked.csproj").symlink_to(outside / "Lib" / "Lib.csproj")
        (repo / "Directory.Packages.props").symlink_to(outside / "Directory.Packages.props")
        (repo / "Folder").symlink_to(outside / "Lib", target_is_directory=True)
        changed = self.train.pin_train_versions(repo, {"Up.Lib": "0.0.2.1"})
        self.assertEqual(changed, [("Own/Own.csproj", "Up.Lib", "0.0.1.1", "0.0.2.1")])
        self.assertEqual((outside / "Lib" / "Lib.csproj").read_text(), pinned)
        self.assertIn('Version="0.0.1.1"', (outside / "Directory.Packages.props").read_text())

    def test_a_dry_run_names_nothing_for_merryn_and_a_refused_release_is_only_a_warning(self):
        from unittest.mock import patch
        import contextlib, io
        self.train.PLAN.parent.mkdir(parents=True, exist_ok=True)
        out = Path(self.tmp.name) / "github_output"
        self.train.write_trusted_plan(self.live_plan(dry_run=True, promoted=[]))
        with patch.dict(os.environ, GITHUB_OUTPUT=str(out), REPOS_TOKEN="t0ken", MERRYN_URL="", **self.record_env(True)):
            self.train.cmd_record()
        self.assertFalse(out.exists() and "merryn-release" in out.read_text())

        def refused(request, timeout=None):
            raise self.train.urllib.error.HTTPError(request.full_url, 422, "exists", {}, None)

        self.train.write_trusted_plan(self.live_plan())
        log = io.StringIO()
        with patch.dict(os.environ, GITHUB_OUTPUT=str(out), REPOS_TOKEN="t0ken", MERRYN_URL="", **self.record_env()), \
                patch.object(self.train.urllib.request, "urlopen", refused), contextlib.redirect_stdout(log):
            self.train.cmd_record()   # does not raise
        self.assertIn("no GitHub release for train/0.1.2531.40112 (422)", log.getvalue())
        self.assertIn("merryn-release=", out.read_text())

    def test_a_host_is_in_the_train_when_it_consumes_an_in_train_package_or_its_ref_is_ahead_of_main(self):
        host = {"ref": "release", "tag": {"tag": "train/0.0.9.1"},
                "consumes": ["meshNet.Commerce", "meshNet.Networks", "meshNet.Shares", "meshNet.Users", "meshNet.Common"]}
        ship = {"meshNet.Networks": "changed", "meshNet.Shares": "changed", "meshNet.Users": "x", "meshNet.Common": "x"}
        self.assertEqual(self.train.select_host(host, ship, False),
                         (True, "consumes 4 package(s) in this train: meshNet.Networks, meshNet.Shares, meshNet.Users "
                                "and 1 more"))
        self.assertEqual(self.train.select_host(host, {"meshNet.Pay": "x"}, True),
                         (True, "release is ahead of main; consumes nothing in this train"))
        self.assertEqual(self.train.select_host(host, {"meshNet.Pay": "x"}, False),
                         (False, "unchanged since train/0.0.9.1; consumes nothing in this train"))
        self.assertFalse(self.train.select_host({**host, "tag": None}, {}, False)[0])

    def test_the_summary_lists_hosts_after_the_repositories_with_what_they_consume(self):
        import contextlib, io
        self.train.WORK.mkdir(parents=True, exist_ok=True)
        plan = {"org": "o", "ref": "release", "version": "0.0.9.1", "dry_run": True, "repo_order": ["A"],
                "repo_edges": {"A": []}, "selected": ["A"], "promoted": [], "stranded": [], "packages": [],
                "hosts": ["H", "Q"], "hosts_selected": ["H"],
                "repos": {"A": {"selected": True, "reason": "1 of 1 package(s) changed", "sha": "a" * 40, "items": []},
                          "H": {"selected": True, "reason": "consumes 1 package(s) in this train: A.Lib", "sha": "b" * 40,
                                "items": ["test:T1"], "consumes": ["A.Lib"], "host": True},
                          "Q": {"selected": False, "reason": "unchanged; consumes nothing in this train", "sha": "c" * 40,
                                "items": [], "consumes": [], "host": True}},
                "decisions": {"A.Lib": {}}, "ship": {"A.Lib": "never published"}}
        self.train.PLAN.write_text(json.dumps(plan))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.train.cmd_summary()
        text = out.getvalue()
        self.assertIn("| H (host) | yes | consumes 1 package(s) in this train: A.Lib | A.Lib | test:T1 |", text)
        self.assertIn("| Q (host) | no | unchanged; consumes nothing in this train | — | — |", text)
        self.assertIn("Hosts: 2 considered, 1 built and tested against this train (never packed).", text)
        self.assertLess(text.index("| A | yes"), text.index("| H (host)"))

    def test_local_feed_is_mapped_for_train_ids_next_to_the_github_source(self):
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        (repo / "nuget.config").write_text(textwrap.dedent("""\
            <?xml version="1.0" encoding="utf-8"?>
            <configuration>
              <packageSources>
                <clear />
                <add key="nuget.org" value="https://api.nuget.org/v3/index.json" />
                <add key="github" value="https://nuget.pkg.github.com/meshent/index.json" />
              </packageSources>
              <packageSourceMapping>
                <packageSource key="github"><package pattern="meshNet.*" /></packageSource>
                <packageSource key="nuget.org"><package pattern="*" /></packageSource>
              </packageSourceMapping>
            </configuration>
            """))
        self.train.point_at_local_feed(repo, {"meshNet.Common"})
        text = (repo / "nuget.config").read_text()
        self.assertIn(f'<add key="train-local" value="{self.train.FEED}" />', text)
        self.assertIn('<packageSource key="train-local"><package pattern="meshNet.Common" /></packageSource>', text)
        self.assertIn('<package pattern="meshNet.*" /><package pattern="meshNet.Common" />', text)
        self.train.point_at_local_feed(repo, {"meshNet.Common"})  # idempotent
        self.assertEqual((repo / "nuget.config").read_text().count('key="train-local"'), 2)

    def test_a_repo_without_a_nuget_config_gets_one(self):
        repo = Path(self.tmp.name) / "bare"
        repo.mkdir()
        self.train.point_at_local_feed(repo, {"X"})
        self.assertIn('key="train-local"', (repo / "nuget.config").read_text())

    def test_an_empty_train_leaves_the_nuget_config_untouched(self):
        """A host-only train has no package to restore locally, and a packageSourceMapping source with no pattern fails
        restore ("must have at least one package pattern"): the config is not touched, and none is created."""
        repo = Path(self.tmp.name) / "mapped"
        repo.mkdir()
        config = ('<?xml version="1.0" encoding="utf-8"?><configuration><packageSources>'
                  '<add key="github" value="https://nuget.pkg.github.com/meshent/index.json" /></packageSources>'
                  '<packageSourceMapping><packageSource key="github"><package pattern="meshNet.*" /></packageSource>'
                  '</packageSourceMapping></configuration>')
        (repo / "nuget.config").write_text(config)
        self.train.point_at_local_feed(repo, set())
        self.assertEqual((repo / "nuget.config").read_text(), config)
        bare = Path(self.tmp.name) / "none"
        bare.mkdir()
        self.train.point_at_local_feed(bare, set())
        self.assertFalse((bare / "nuget.config").exists())

    def _nupkg(self, package_id, version, deps):
        self.train.FEED.mkdir(parents=True, exist_ok=True)
        path = self.train.FEED / f"{package_id}.{version}.nupkg"
        dependencies = "".join(f'<dependency id="{d}" version="{v}" />' for d, v in deps)
        nuspec = (f'<?xml version="1.0"?><package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">'
                  f'<metadata><id>{package_id}</id><version>{version}</version><dependencies><group>{dependencies}'
                  f'</group></dependencies></metadata></package>')
        with zipfile.ZipFile(path, "w") as z:
            z.writestr(f"{package_id}.nuspec", nuspec)
        return path

    def test_exact_pins_on_in_train_packages_move_to_the_train_version_and_floats_stay(self):
        repo = Path(self.tmp.name) / "pins"
        (repo / "Adapter").mkdir(parents=True)
        (repo / "Adapter" / "Adapter.csproj").write_text(textwrap.dedent("""\
            <Project Sdk="Microsoft.NET.Sdk">
              <ItemGroup>
                <PackageReference Include="Patterns.Messaging.Sms" Version="0.0.2460.13471" />
                <PackageReference Include="meshNet.Common" Version="*" />
                <PackageReference Include="Microsoft.Extensions.Http" Version="10.0.12" />
              </ItemGroup>
            </Project>
            """))
        (repo / "Directory.Packages.props").write_text(
            '<Project><ItemGroup><PackageVersion Include="Patterns.Messaging.Sms" Version="0.0.2460.13471" /></ItemGroup></Project>\n')
        (repo / "obj").mkdir()
        (repo / "obj" / "Stale.csproj").write_text('<PackageReference Include="Patterns.Messaging.Sms" Version="1" />')
        changed = self.train.pin_train_versions(repo, {"Patterns.Messaging.Sms": "0.0.2472.17298",
                                                            "meshNet.Common": "0.0.2472.17298"})
        self.assertEqual(sorted(Path(c[0]).as_posix() for c in changed), ["Adapter/Adapter.csproj", "Directory.Packages.props"])
        self.assertEqual({(c[1], c[2], c[3]) for c in changed},
                         {("Patterns.Messaging.Sms", "0.0.2460.13471", "0.0.2472.17298")})
        text = (repo / "Adapter" / "Adapter.csproj").read_text()
        self.assertIn('Include="Patterns.Messaging.Sms" Version="0.0.2472.17298"', text)
        self.assertIn('Include="meshNet.Common" Version="*"', text)                       # a float stays a float
        self.assertIn('Include="Microsoft.Extensions.Http" Version="10.0.12"', text)     # not in the train
        self.assertIn('Version="1"', (repo / "obj" / "Stale.csproj").read_text())          # obj/ is never touched
        self.assertEqual(self.train.pin_train_versions(repo, {"Patterns.Messaging.Sms": "0.0.2472.17298"}), [])  # idempotent

    def test_a_pin_on_a_package_outside_the_train_moves_forward_to_its_latest_train_tag_and_never_back(self):
        repo = Path(self.tmp.name) / "latest"
        (repo / "Host").mkdir(parents=True)
        (repo / "Host" / "Host.csproj").write_text(textwrap.dedent("""\
            <Project Sdk="Microsoft.NET.Sdk">
              <ItemGroup>
                <PackageReference Include="meshNet.Common" Version="0.0.2470.100" />
                <PackageReference Include="meshNet.Users" Version="0.0.2475.1" />
                <PackageReference Include="meshNet.Shares" Version="[0.0.2470.1, )" />
                <PackageReference Include="meshNet.Networks" Version="*" />
                <PackageReference Include="meshNet.Commerce" Version="0.0.2470.100" />
              </ItemGroup>
            </Project>
            """))
        latest = {"meshNet.Common": "0.0.2474.11566", "meshNet.Users": "0.0.2474.11566",
                  "meshNet.Shares": "0.0.2474.11566", "meshNet.Networks": "0.0.2474.11566"}
        changed = self.train.pin_train_versions(repo, {"meshNet.Commerce": "0.0.2476.9"}, latest)
        self.assertEqual({(c[1], c[2], c[3]) for c in changed},
                         {("meshNet.Common", "0.0.2470.100", "0.0.2474.11566"),     # outside the train: its latest tag
                          ("meshNet.Commerce", "0.0.2470.100", "0.0.2476.9")})      # in the train: the train version
        text = (repo / "Host" / "Host.csproj").read_text()
        self.assertIn('Include="meshNet.Users" Version="0.0.2475.1"', text)            # never moved back
        self.assertIn('Include="meshNet.Shares" Version="[0.0.2470.1, )"', text)       # a range is left as written
        self.assertIn('Include="meshNet.Networks" Version="*"', text)                  # a float stays a float

    def test_a_stale_pin_on_a_package_outside_the_train_moves_to_its_newest_release_on_the_feed(self):
        """Release train 0.0.2475 (run 38710323286): meshNet.Common was not in the train, so meshNet.Commerce.Models
        (in it) kept its csproj pin meshNet.Common 0.0.2455.8240 while its float on meshNet.Commerce.Types resolved
        Types 0.0.2474.11566, whose nuspec names meshNet.Common >= 0.0.2474.11566: NU1605 at pack. The pin must move to
        the newest release published ahead of the train: never back, never to a prerelease or to a later stamp, and a
        package the feed does not have, a range and a float stay as written."""
        from unittest.mock import patch
        repo = Path(self.tmp.name) / "commerce"
        (repo / "meshNet.Commerce.Models").mkdir(parents=True)
        (repo / "meshNet.Commerce.Models" / "meshNet.Commerce.Models.csproj").write_text(textwrap.dedent("""\
            <Project Sdk="Microsoft.NET.Sdk">
              <ItemGroup>
                <PackageReference Include="meshNet.Commerce.Types" Version="*" />
                <PackageReference Include="meshNet.Common" Version="0.0.2455.8240" />
                <PackageReference Include="meshNet.Users" Version="0.0.2476.1" />
                <PackageReference Include="meshNet.Shares" Version="[0.0.2400.1, )" />
                <PackageReference Include="meshNet.Unlisted" Version="0.0.2400.1" />
              </ItemGroup>
            </Project>
            """))
        feed = Path(self.tmp.name) / "orgfeed"
        feed.mkdir()
        for name in ("meshNet.Common.0.0.2455.8240", "meshNet.Common.0.0.2474.11566", "meshNet.Common.0.0.2475.1-beta",
                     "meshNet.Common.0.0.2490.1",            # stamped after this train: not published ahead of it
                     "meshNet.Commerce.Types.0.0.2474.11566", "meshNet.Users.0.0.2474.11566",
                     "meshNet.Shares.0.0.2474.11566"):
            (feed / f"{name}.nupkg").write_bytes(b"")
        version = "0.0.2476.9"
        ids = {"meshNet.Common", "meshNet.Commerce.Types", "meshNet.Users", "meshNet.Shares", "meshNet.Unlisted"}
        with patch.dict(os.environ, TRAIN_FEED=str(feed)):
            published = self.train.published_versions("o", ids, version)
        self.assertEqual(published, {"meshNet.Common": "0.0.2474.11566", "meshNet.Commerce.Types": "0.0.2474.11566",
                                     "meshNet.Users": "0.0.2474.11566", "meshNet.Shares": "0.0.2474.11566"})
        # main's carried pins and the feed merge to the higher of the two.
        self.assertEqual(self.train.newest(published, {"meshNet.Common": "0.0.2470.1", "meshNet.Users": "0.0.2475.2"},
                                           None)["meshNet.Users"], "0.0.2475.2")
        changed = self.train.pin_train_versions(repo, {"meshNet.Commerce.Models": version},
                                                self.train.newest(published, {"meshNet.Common": "0.0.2470.1"}))
        self.assertEqual({(c[1], c[2], c[3]) for c in changed},
                         {("meshNet.Common", "0.0.2455.8240", "0.0.2474.11566")})
        text = (repo / "meshNet.Commerce.Models" / "meshNet.Commerce.Models.csproj").read_text()
        self.assertIn('Include="meshNet.Common" Version="0.0.2474.11566"', text)       # what Types already requires
        self.assertIn('Include="meshNet.Commerce.Types" Version="*"', text)            # a float stays a float
        self.assertIn('Include="meshNet.Users" Version="0.0.2476.1"', text)            # never moved back
        self.assertIn('Include="meshNet.Shares" Version="[0.0.2400.1, )"', text)       # a range is left as written
        self.assertIn('Include="meshNet.Unlisted" Version="0.0.2400.1"', text)         # not on the feed: as written

    def test_promote_only_entries_parse_like_ref_overrides(self):
        self.assertEqual(self.train.repo_assignments("meshNet.Commerce=f16e4b1,\nmeshNet.Pay = 0b9a6ae",
                                                     "promote-only entry", "sha"),
                         {"meshNet.Commerce": "f16e4b1", "meshNet.Pay": "0b9a6ae"})
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.repo_assignments("meshNet.Pay=1,meshNet.Pay=2", "promote-only entry", "sha")
        self.assertIn("conflicting promote-only entrys for meshNet.Pay", str(raised.exception))
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.repo_assignments("meshNet.Pay", "promote-only entry", "sha")
        self.assertIn("is not of the form repo=sha", str(raised.exception))

    def test_promote_only_refuses_anything_but_a_commit_id_before_touching_the_work_folder(self):
        from unittest.mock import patch
        manifest = Path(self.tmp.name) / "m.json"
        manifest.write_text(json.dumps({"org": "o", "repos": ["Down"]}))
        self.train.WORK.mkdir(parents=True, exist_ok=True)
        sentinel = self.train.WORK / "keep.txt"
        sentinel.write_text("existing work")
        for value in ("--output=/tmp/x", "release", "HEAD~1", "f16e4b"):
            with self.subTest(value=value), patch.dict(os.environ, TRAIN_MANIFEST=str(manifest),
                                                       TRAIN_VERSION="0.0.2474.11566", TRAIN_PROMOTE=f"Down={value}"):
                with self.assertRaises(self.train.TrainError) as raised:
                    self.train.cmd_promote_only()
                self.assertIn("promote-only takes commit ids", str(raised.exception))
        with patch.dict(os.environ, TRAIN_MANIFEST=str(manifest), TRAIN_VERSION="latest", TRAIN_PROMOTE="Down=f16e4b1"):
            with self.assertRaises(self.train.TrainError) as raised:
                self.train.cmd_promote_only()
            self.assertIn("needs the train version", str(raised.exception))
        self.assertEqual(sentinel.read_text(), "existing work")

    def test_the_summary_names_stranded_repositories_and_a_ref_left_behind(self):
        import contextlib, io
        self.train.WORK.mkdir(parents=True, exist_ok=True)
        repo = lambda sha: {"selected": True, "reason": "release moved", "sha": sha, "items": []}
        plan = {"org": "o", "ref": "release", "version": "0.0.9.1", "dry_run": False, "repo_order": ["A", "B", "C"],
                "repo_edges": {"A": [], "B": [], "C": []}, "selected": ["A", "B", "C"], "packages": [],
                "repos": {"A": repo("a" * 40), "B": repo("b" * 40), "C": repo("c" * 40)},
                "promoted": ["A", "B"], "release_behind": ["B"],
                "stranded": [{"repo": "C", "sha": "c" * 40, "base": "d" * 40, "reason": "command failed (1): git push"}]}
        self.train.PLAN.write_text(json.dumps(plan))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.train.cmd_summary()
        text = out.getvalue()
        self.assertIn("Promoted (main fast-forwarded, tagged `train/0.0.9.1`): A, B.", text)
        self.assertIn("`release` moved while the train ran", text)
        self.assertIn("(main does; the next train reconciles it): B.", text)
        self.assertIn("**Stranded** (published at 0.0.9.1, main not moved, not tagged): C.", text)
        self.assertIn("promote-only `C=" + "d" * 40 + "`", text)

    def test_the_feed_is_read_from_a_folder_or_the_v3_flat_container_and_an_unreadable_feed_fails_closed(self):
        import io
        import urllib.error
        from unittest.mock import patch
        folder = Path(self.tmp.name) / "feed"
        folder.mkdir()
        for name in ("Up.Lib.0.0.9.1.nupkg", "up.lib.0.0.9.2.nupkg", "Up.Lib.Extra.0.0.9.3.nupkg"):
            (folder / name).write_bytes(b"x")
        with patch.dict(os.environ, TRAIN_FEED=str(folder)):
            versions = self.train.feed_versions("o", "Up.Lib")
        self.assertEqual(versions & {"0.0.9.1", "0.0.9.2", "0.0.9.3"}, {"0.0.9.1", "0.0.9.2"})
        seen = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class Opener:
            def open(self, request, timeout=None):
                seen.append(request.get_header("Authorization"))
                answer = answers[request.full_url]
                if isinstance(answer, int):
                    raise urllib.error.HTTPError(request.full_url, answer, "no", {}, None)
                return Response(json.dumps(answer).encode())

        index = "https://feed.test/o/index.json"
        answers = {index: {"resources": [{"@id": "https://feed.test/o/download", "@type": "PackageBaseAddress/3.0.0"}]},
                   "https://feed.test/o/download/up.lib/index.json": {"versions": ["0.0.9.1", "0.0.9.2"]},
                   "https://feed.test/o/download/gone/index.json": 404,
                   "https://feed.test/o/download/broken/index.json": 500}
        with patch.dict(os.environ, TRAIN_FEED=index, PACKAGES_TOKEN="s3cret-token"), \
                patch.object(self.train.urllib.request, "build_opener", lambda *handlers: Opener()):
            self.assertEqual(self.train.feed_versions("o", "Up.Lib"), {"0.0.9.1", "0.0.9.2"})
            self.assertEqual(self.train.feed_versions("o", "Gone"), set())                    # 404: not on the feed
            with self.assertRaises(self.train.TrainError) as raised:
                self.train.feed_versions("o", "Broken")                                        # anything else fails closed
            self.assertIn("could not read the package feed", str(raised.exception))
            self.assertNotIn("s3cret-token", str(raised.exception))
        self.assertEqual(set(seen), {"Basic " + self.train.basic_auth("s3cret-token")})
        # A redirect is never followed with the token on it.
        self.assertIsNone(self.train._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.test/"))

    def test_the_summary_lists_the_train_s_packages_with_their_reasons_and_the_counts(self):
        import contextlib, io
        self.train.WORK.mkdir(parents=True, exist_ok=True)
        repo = lambda reason, selected: {"selected": selected, "reason": reason, "sha": "a" * 40, "items": []}
        plan = {"org": "o", "ref": "release", "version": "0.0.9.1", "dry_run": True, "repo_order": ["A", "B", "C"],
                "repo_edges": {"A": [], "B": ["A"], "C": []}, "selected": ["A", "B"], "promoted": [], "stranded": [],
                "repos": {"A": repo("1 of 2 package(s) changed", True), "B": repo("1 of 1 package(s) changed", True),
                          "C": repo("unchanged since train/0.0.8.1", False)},
                "decisions": {"A.Lib": {}, "A.Extra": {}, "B.Lib": {}, "C.Lib": {}},
                "ship": {"A.Lib": "changed since train/0.0.8.1: A.Lib/Class.cs", "B.Lib": "depends on A.Lib, in this train"},
                "packages": [{"id": "A.Lib", "version": "0.0.9.1", "dependencies": []},
                             {"id": "B.Lib", "version": "0.0.9.1", "dependencies": ["A.Lib 0.0.9.1"]}]}
        self.train.PLAN.write_text(json.dumps(plan))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.train.cmd_summary()
        text = out.getvalue()
        self.assertIn("Repositories: 3 considered, 2 in this train. Packages: 4 considered, 2 in this train;", text)
        self.assertIn("| A.Lib | changed since train/0.0.8.1: A.Lib/Class.cs | 0.0.9.1 | — |", text)
        self.assertIn("| B.Lib | depends on A.Lib, in this train | 0.0.9.1 | A.Lib 0.0.9.1 |", text)
        self.assertNotIn("A.Extra |", text)
        self.assertIn("| C | no | unchanged since train/0.0.8.1 |", text)

    def test_a_package_s_commit_is_read_from_its_nuspec_and_a_download_redirect_never_carries_the_token(self):
        import io
        import urllib.error
        from unittest.mock import patch
        commit = "fafafa7cc547b5d533dcddde08d10f5edf5e53bc"
        nupkg = io.BytesIO()
        with zipfile.ZipFile(nupkg, "w") as z:
            z.writestr("meshNet.Pay.nuspec", '<?xml version="1.0"?><package xmlns="http://schemas.microsoft.com/packaging/'
                       '2013/05/nuspec.xsd"><metadata><id>meshNet.Pay</id><version>0.0.2474.11566</version><repository '
                       f'type="git" url="https://github.com/meshent/meshNet.Pay" commit="{commit}" /></metadata></package>')
        seen = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class Opener:
            def open(self, request, timeout=None):
                seen.append((request.full_url, request.get_header("Authorization")))
                answer = answers[request.full_url]
                if isinstance(answer, tuple):
                    raise urllib.error.HTTPError(request.full_url, answer[0], "Found", {"Location": answer[1]}, None)
                return Response(answer)

        index, base = "https://feed.test/o/index.json", "https://feed.test/o/download"
        blob = "https://blobs.test/meshnet.pay.nupkg?sig=x"
        answers = {index: json.dumps({"resources": [{"@id": base, "@type": "PackageBaseAddress/3.0.0"}]}).encode(),
                   f"{base}/meshnet.pay/0.0.2474.11566/meshnet.pay.0.0.2474.11566.nupkg": (302, blob),
                   blob: nupkg.getvalue(),
                   f"{base}/plain/1.0.0/plain.1.0.0.nupkg": (302, "http://blobs.test/plain.nupkg")}
        with patch.dict(os.environ, TRAIN_FEED=index, PACKAGES_TOKEN="s3cret-token"), \
                patch.object(self.train.urllib.request, "build_opener", lambda *handlers: Opener()):
            self.assertEqual(self.train.feed_commit("o", "meshNet.Pay", "0.0.2474.11566"), commit)
            with self.assertRaises(self.train.TrainError):                          # never follows to plain http
                self.train.feed_commit("o", "Plain", "1.0.0")
        auth = "Basic " + self.train.basic_auth("s3cret-token")
        self.assertIn((blob, None), seen)                                          # the redirect carried no token
        self.assertTrue(all(token == auth for url, token in seen if url.startswith("https://feed.test/")))
        self.assertNotIn("http://blobs.test/plain.nupkg", [url for url, _ in seen])

    def test_the_summary_names_a_ref_that_refused_the_train_s_push_without_moving(self):
        import contextlib, io
        self.train.WORK.mkdir(parents=True, exist_ok=True)
        plan = {"org": "o", "ref": "release", "version": "0.0.9.1", "dry_run": False, "repo_order": ["A"],
                "repo_edges": {"A": []}, "selected": ["A"], "packages": [], "promoted": ["A"], "stranded": [],
                "repos": {"A": {"selected": True, "reason": "release moved", "sha": "a" * 40, "items": []}},
                "release_behind": [], "release_refused": ["A"]}
        self.train.PLAN.write_text(json.dumps(plan))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.train.cmd_summary()
        self.assertIn("refused although `release` did not move** (branch protection or the token's rights?); main took "
                      "them: A.", out.getvalue())
        self.assertNotIn("moved while the train ran", out.getvalue())

    def test_a_package_that_restored_a_sibling_from_outside_the_train_fails(self):
        self._nupkg("A", "0.0.9.1", [("B", "0.0.9.1"), ("Newtonsoft.Json", "13.0.3")])
        self.assertEqual(self.train.check_package("A", "0.0.9.1", {"A": "0.0.9.1", "B": "0.0.9.1"})["dependencies"], ["B 0.0.9.1"])
        self._nupkg("C", "0.0.9.1", [("B", "[0.0.8.5, )")])
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.check_package("C", "0.0.9.1", {"B": "0.0.9.1", "C": "0.0.9.1"})
        self.assertIn("not the train version", str(raised.exception))

    def test_tokens_never_reach_the_log_or_an_error(self):
        import contextlib, io
        from unittest.mock import patch
        os.environ.update(REPOS_TOKEN="FAKE_REPOS_SECRET", PACKAGES_TOKEN="FAKE_PACKAGES_SECRET")
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), patch.dict(os.environ, GITHUB_SERVER_URL=f"file://{self.tmp.name}/none"):
                # Only a command that talks to a server carries the token: a fetch from nowhere fails, redacted.
                self.train.approve("o", ["Nowhere"])
                with self.assertRaises(self.train.TrainError):
                    self.train.git(["ls-remote", self.train.remote_url("o", "Nowhere")], capture=True)
                with self.assertRaises(self.train.TrainError) as raised:
                    self.train.run(["git", "nonexistent-subcommand", "--api-key", "FAKE_PACKAGES_SECRET"], capture=True)
            shown = out.getvalue() + str(raised.exception)
            for secret in ("FAKE_REPOS_SECRET", "FAKE_PACKAGES_SECRET", self.train.basic_auth("FAKE_REPOS_SECRET")):
                self.assertNotIn(secret, shown)
            self.assertIn("AUTHORIZATION: basic ***", shown)
            self.assertIn("--api-key ***", shown)
        finally:
            del os.environ["REPOS_TOKEN"], os.environ["PACKAGES_TOKEN"]

    def test_stamp_time_is_the_stamp_s_inverse(self):
        moment = datetime(2026, 10, 10, 6, 25, 32, tzinfo=timezone.utc)
        self.assertEqual(self.train.stamp_time(self.train.normalized_version(*self.train.stamp(moment), (0, 0))), moment)
        self.assertEqual(self.train.stamp_time("0.0.2474"), datetime(2026, 10, 10, tzinfo=timezone.utc))

    def test_a_change_touches_a_project_through_its_folder_imports_references_and_outside_paths(self):
        lib = {"path": "src/Lib/Lib.csproj", "projects": ["src/Core/Core.csproj"], "outside": ["shared/Common"]}
        core = {"path": "src/Core/Core.csproj", "projects": [], "outside": []}
        other = {"path": "src/Other/Other.csproj", "projects": [], "outside": []}
        by_path = {p["path"]: p for p in (lib, core, other)}
        folders, outside = self.train.watched(lib, by_path)
        self.assertEqual((folders, outside), ({"src/Lib", "src/Core"}, {"shared/Common"}))
        files = ["src/Lib/A.cs", "src/Core/B.cs", "src/Other/C.cs", "src/LibX/D.cs", "shared/Common/E.cs",
                 "shared/Other/F.cs", "Directory.Build.props", "src/Directory.Packages.props", "src/Other/nuget.config",
                 "README.md", "docs/Directory.Build.props", ".github/workflows/ci.yml"]
        self.assertEqual(self.train.touched(files, folders, outside),
                         ["src/Lib/A.cs", "src/Core/B.cs", "shared/Common/E.cs", "Directory.Build.props",
                          "src/Directory.Packages.props"])
        self.assertEqual(self.train.touched(["README.md", "docs/x.md"], *self.train.watched(other, by_path)), [])
        root = {"path": "Root.csproj", "projects": [], "outside": []}             # a project at the repository root
        self.assertEqual(self.train.touched(["README.md"], *self.train.watched(root, {})), ["README.md"])

    def test_outside_paths_are_the_static_prefixes_of_includes_above_the_project(self):
        repo = Path(self.tmp.name) / "outside"
        (repo / "src" / "Lib").mkdir(parents=True)
        (repo / "src" / "Lib" / "Lib.csproj").write_text(textwrap.dedent("""\
            <Project Sdk="Microsoft.NET.Sdk">
              <Import Project="../../build/Common.targets" />
              <ItemGroup>
                <Compile Include="../../shared/Code/**/*.cs" />
                <None Include="$(MSBuildThisFileDirectory)../../assets/logo.png" Pack="true" />
                <Compile Include="Local/*.cs" />
                <Compile Include="../../../Elsewhere/X.cs" />
                <ProjectReference Include="../Core/Core.csproj" />
              </ItemGroup>
            </Project>
            """))
        self.assertEqual(self.train.outside_paths(repo, repo / "src" / "Lib" / "Lib.csproj"),
                         ["assets/logo.png", "build/Common.targets", "shared/Code"])

    def test_editorconfig_and_build_rsp_above_a_project_touch_it(self):
        folders, outside = self.train.watched({"path": "src/Lib/Lib.csproj", "projects": [], "outside": []}, {})
        files = [".editorconfig", "src/.editorconfig", "Directory.Build.rsp", "docs/.editorconfig",
                 "src/Other/Directory.Build.rsp"]
        self.assertEqual(self.train.touched(files, folders, outside),
                         [".editorconfig", "src/.editorconfig", "Directory.Build.rsp"])

    def test_files_the_directory_build_props_above_a_project_import_are_followed(self):
        repo = Path(self.tmp.name) / "imports"
        for folder in ("src/Lib", "build", "eng", "tools", "docs"):
            (repo / folder).mkdir(parents=True, exist_ok=True)
        (repo / "Directory.Build.props").write_text(textwrap.dedent("""\
            <Project>
              <Import Project="build/Common.props" />
              <Import Project="$(MSBuildThisFileDirectory)eng/Version.targets" Condition="Exists('eng/Version.targets')" />
              <Import Project="$(RepoRoot)/elsewhere.props" />
            </Project>
            """))
        (repo / "build" / "Common.props").write_text(
            '<Project><Import Project="../tools/Analyzers.props" /><Import Project="../build/Common.props" /></Project>')
        (repo / "eng" / "Version.targets").write_text("<Project />")
        (repo / "tools" / "Analyzers.props").write_text("<Project />")
        (repo / "src" / "Directory.Build.props").write_text(textwrap.dedent("""\
            <Project>
              <Import Project="$([MSBuild]::GetPathOfFileAbove('Directory.Build.props', '$(MSBuildThisFileDirectory)../'))" />
              <Import Project="../shared/*.props" />
            </Project>
            """))
        (repo / "docs" / "Directory.Build.props").write_text('<Project><Import Project="docs.props" /></Project>')
        (repo / "src" / "Lib" / "Lib.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk" />')
        found = self.train.props_imports(repo, repo / "src" / "Lib" / "Lib.csproj")
        self.assertEqual(found, ["build/Common.props", "eng/Version.targets", "shared", "tools/Analyzers.props"])
        # And a change there touches the project.
        lib = {"path": "src/Lib/Lib.csproj", "projects": [], "outside": found}
        folders, outside = self.train.watched(lib, {lib["path"]: lib})
        self.assertEqual(self.train.touched(["tools/Analyzers.props", "docs/docs.props", "shared/a.props"], folders, outside),
                         ["tools/Analyzers.props", "shared/a.props"])

    def test_a_package_that_did_not_take_the_stamp_fails(self):
        self._nupkg("A", "1.0.0", [])
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.check_package("A", "0.0.9.1", {"A": "0.0.9.1"})
        self.assertIn("did not take the train stamp", str(raised.exception))


    # --- Each project's own major.minor (the train stamps only build and revision) --------------------------------

    def test_a_version_on_another_line_is_named_the_way_nuget_normalizes_it(self):
        self.assertEqual(self.train.normalized_version(2520, 2169, (0, 1)), "0.1.2520.2169")
        self.assertEqual(self.train.normalized_version(2520, 0, (0, 1)), "0.1.2520")           # revision 0 dropped
        self.assertEqual(self.train.nuget_normalized("0.1.2520.0"), "0.1.2520")
        self.assertEqual(self.train.nuget_normalized("01.1.2520.07"), "1.1.2520.7")
        self.assertEqual(self.train.nuget_normalized("1.2"), "1.2.0")
        self.assertEqual(self.train.nuget_normalized("0.1.2520.1-beta"), "0.1.2520.1-beta")   # a prerelease as written

    def test_stamp_time_and_version_order_work_on_any_line(self):
        moment = datetime(2026, 11, 25, 1, 12, 18, tzinfo=timezone.utc)
        build, revision = self.train.stamp(moment)
        on_01 = self.train.normalized_version(build, revision, (0, 1))
        self.assertEqual(self.train.stamp_time(on_01), moment)
        self.assertEqual(self.train.stamp_time("0.1.2520"), datetime(2026, 11, 25, tzinfo=timezone.utc))
        self.assertEqual(self.train.stamp_of(on_01), (build, revision))
        self.assertEqual(self.train.stamp_of("0.1.2520"), (2520, 0))
        self.assertEqual(self.train.line_of(on_01), (0, 1))
        # A tuple order: every 0.1 version sorts above every 0.0 one, whatever their stamps.
        versions = ["0.1.2520.5", "0.0.2530.1", "0.1.2519.40000", "0.0.2520.5", "0.1.2520"]
        self.assertEqual(sorted(versions, key=self.train.version_key),
                         ["0.0.2520.5", "0.0.2530.1", "0.1.2519.40000", "0.1.2520", "0.1.2520.5"])

    def test_the_latest_train_tag_orders_a_0_1_label_above_every_0_0_one(self):
        repo = Path(self.tmp.name) / "tags"
        repo.mkdir()
        for args in (["init", "-q", "-b", "main"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                                                     "--allow-empty", "-m", "x"]):
            subprocess.run(["git", *args], cwd=repo, check=True)
        for tag in ("train/0.0.2530.1", "train/0.1.2520.5", "train/0.0.2520.9", "train/not-a-version"):
            subprocess.run(["git", "tag", tag], cwd=repo, check=True)
        self.assertEqual(self.train.latest_train_tag(repo)["tag"], "train/0.1.2520.5")
        # The tag a plan for train 0.1.2520.5 saw: the highest one below it.
        self.assertEqual(self.train.latest_train_tag(repo, before="0.1.2520.5")["tag"], "train/0.0.2530.1")

    def test_the_train_label_takes_the_highest_line_of_its_packages_and_never_sorts_below_a_tag(self):
        label = self.train.train_label
        # Mixed train: the highest line among the packages it ships.
        self.assertEqual(label(2520, 2169, ["0.0.2520.2169", "0.1.2520.2169"], ["train/0.0.2519.7"]), "0.1.2520.2169")
        # Only 0.0 packages ship after a 0.1 train: the label keeps 0.1, so it sorts above that tag.
        after = label(2521, 3, ["0.0.2521.3"], ["train/0.1.2520.2169", "train/0.0.2519.7"])
        self.assertEqual(after, "0.1.2521.3")
        self.assertGreater(self.train.version_key(after), self.train.version_key("0.1.2520.2169"))
        # Host-only train: nothing ships, so it reuses the line of the latest train/* tag.
        self.assertEqual(label(2521, 0, [], ["train/0.1.2520.2169", "train/0.0.2519.7"]), "0.1.2521")
        # A first train with no tag and no package: the documented fallback.
        self.assertEqual(label(2521, 9, [], []), "0.0.2521.9")
        # A repository still on 0.0 with 0.0 tags only: exactly what the train named before.
        self.assertEqual(label(2521, 9, ["0.0.2521.9"], ["train/0.0.2520.1"]), "0.0.2521.9")

    def test_a_package_on_0_1_is_published_ahead_of_a_train_by_its_stamp_not_its_line(self):
        from unittest.mock import patch
        feed = Path(self.tmp.name) / "orgfeed01"
        feed.mkdir()
        for name in ("meshNet.Common.0.0.2519.1", "meshNet.Common.0.1.2520.5", "meshNet.Common.0.1.2530.1",
                     "meshNet.Users.0.0.2510.1", "meshNet.Users.0.1.2526.1"):
            (feed / f"{name}.nupkg").write_bytes(b"")
        with patch.dict(os.environ, TRAIN_FEED=str(feed)):
            # A train labelled 0.0 (only 0.0 packages in it) still sees the 0.1 release published before it.
            self.assertEqual(self.train.published_versions("o", {"meshNet.Common", "meshNet.Users"}, "0.0.2525.1"),
                             {"meshNet.Common": "0.1.2520.5", "meshNet.Users": "0.0.2510.1"})
            self.assertEqual(self.train.published_versions("o", {"meshNet.Common"}, "0.1.2525.1"),
                             {"meshNet.Common": "0.1.2520.5"})

    def test_a_mixed_train_checks_each_package_and_dependency_against_its_own_train_version(self):
        train = {"Api": "0.1.9.1", "Types": "0.0.9.1", "Common": "0.1.9"}
        self._nupkg("Api", "0.1.9.1", [("Types", "0.0.9.1"), ("Common", "[0.1.9, )")])
        self.assertEqual(self.train.check_package("Api", "0.1.9.1", train)["dependencies"],
                         ["Types 0.0.9.1", "Common [0.1.9, )"])
        self._nupkg("Bad", "0.1.9.1", [("Types", "0.1.9.1")])
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.check_package("Bad", "0.1.9.1", {**train, "Bad": "0.1.9.1"})
        self.assertIn("Types 0.1.9.1 (its train version is 0.0.9.1)", str(raised.exception))
        # A package that packed on another line than it evaluated to names both.
        self._nupkg("Moved", "0.2.9.1", [])
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.check_package("Moved", "0.1.9.1", {"Moved": "0.1.9.1"})
        self.assertIn("evaluated to 0.1.9.1; the feed has Moved.0.2.9.1.nupkg", str(raised.exception))
        self.assertIn("did not take the train stamp", str(raised.exception))

    def test_exact_pins_move_to_each_in_train_package_s_own_train_version(self):
        repo = Path(self.tmp.name) / "mixedpins"
        (repo / "Host").mkdir(parents=True)
        (repo / "Host" / "Host.csproj").write_text(self.pinned_csproj(
            ("meshNet.Common", "0.0.2510.1"), ("meshNet.Common.Api", "0.0.2510.1"), ("meshNet.Old", "0.0.2510.1")))
        train = {"meshNet.Common": "0.1.2520.2169", "meshNet.Common.Api": "0.1.2520.2169", "meshNet.Old": "0.0.2520.2169"}
        changed = self.train.pin_train_versions(repo, train)
        self.assertEqual({(c[1], c[3]) for c in changed}, set(train.items()))
        text = (repo / "Host" / "Host.csproj").read_text()
        self.assertIn('Include="meshNet.Common.Api" Version="0.1.2520.2169"', text)
        self.assertIn('Include="meshNet.Old" Version="0.0.2520.2169"', text)

    @staticmethod
    def pinned_csproj(*pins):
        refs = "".join(f'<PackageReference Include="{p}" Version="{v}" />' for p, v in pins)
        return f'<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>{refs}</ItemGroup></Project>\n'


PROPS = """<Project>
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <VersionMajor Condition=" '$(VersionMajor)' == '' ">0</VersionMajor>
    <VersionMinor Condition=" '$(VersionMinor)' == '' ">0</VersionMinor>
    <VersionBuild Condition=" '$(VersionBuild)' == '' ">1</VersionBuild>
    <VersionRevision Condition=" '$(VersionRevision)' == '' ">1</VersionRevision>
    <VersionPrefix>$(VersionMajor).$(VersionMinor).$(VersionBuild).$(VersionRevision)</VersionPrefix>
  </PropertyGroup>
</Project>
"""


# A package repository's props after the move to its own line: the same formula, VersionMinor declared by the project.
PROPS_LINE = PROPS.replace(">0</VersionMinor>", ">{minor}</VersionMinor>")


def csproj(references):
    refs = "".join(f'<PackageReference Include="{r}" Version="*" />' for r in references)
    return f'<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>{refs}</ItemGroup></Project>\n'


TEST_CSPROJ = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><IsPackable>false</IsPackable><IsTestProject>true</IsTestProject></PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.11.1" />
    <PackageReference Include="xunit" Version="2.9.2" />
    <PackageReference Include="xunit.runner.visualstudio" Version="2.8.2" />
    {refs}
  </ItemGroup>
</Project>
"""


class Fixture(unittest.TestCase):
    """Throwaway git repositories served from file://, so the real plan/build path runs with no network for git."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.module, self.script = load_train(self.tmp.name)
        self.server = self.root / "server"
        self.feed_env = dict(os.environ, GITHUB_SERVER_URL=f"file://{self.server}", TRAIN_WORK=str(self.root / "train"),
                             TRAIN_REF="main", TRAIN_DRY_RUN="true", PYTHONUTF8="1",
                             TRAIN_FEED=str(self.root / "orgfeed"),  # promote-only reads the 'org' feed folder
                             # The stage boundary (coordinator:C155): the source stage's handoff and frontend archives, and
                             # the package registry's links (package_registry) as a file this fixture keeps.
                             TRAIN_HANDOFF=str(self.root / "handoff"), TRAIN_FRONTENDS=str(self.root / "frontends"),
                             TRAIN_PACKAGE_OWNERS=str(self.root / "owners.json"))
        # Every project a fixture repository holds is linked to it in the registry, as GitHub Packages links a package to
        # the repository it was published from. A test that needs a package the registry has never seen sets this off.
        self.link_packages = True

    def tearDown(self):
        self.tmp.cleanup()

    def repo(self, name, files, org_feed=False):
        work = self.root / "make" / name
        work.mkdir(parents=True)
        (work / "Directory.Build.props").write_text(PROPS)
        # org_feed: a folder standing in for the org's package feed, which publish() below copies the local feed into.
        org = f'<add key="org" value="{self.root / "orgfeed"}" />' if org_feed else ""
        (self.root / "orgfeed").mkdir(exist_ok=True)
        (work / "nuget.config").write_text('<?xml version="1.0" encoding="utf-8"?><configuration><packageSources>'
                                           '<add key="nuget.org" value="https://api.nuget.org/v3/index.json" />'
                                           f'{org}</packageSources></configuration>')
        for rel, text in files.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(text)
        self.link(name, files)
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"{name} (test:T1)"]):
            subprocess.run(["git", *args], cwd=work, check=True)
        bare = self.server / "o" / f"{name}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", work, bare], check=True)

    def commit_to(self, name, branch, files, new=False):
        """Commit files on a branch of a throwaway repo (creating it from the current branch with new=True) and push it."""
        work = self.root / "make" / name
        subprocess.run(["git", "checkout", "-q", *(["-b"] if new else []), branch], cwd=work, check=True)
        for rel, text in files.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(text)
        self.link(name, files)
        subprocess.run(["git", "add", "-A"], cwd=work, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"{name} on {branch}"],
                       cwd=work, check=True)
        subprocess.run(["git", "push", "-q", str(self.server / "o" / f"{name}.git"), branch], cwd=work, check=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True).stdout.strip()

    def link(self, name, files):
        """The registry's link for each project in files: its package id (the project's file name here) to o/<name>."""
        if not self.link_packages:
            return
        owners = self.root / "owners.json"
        links = json.loads(owners.read_text()) if owners.exists() else {}
        links.update({Path(rel).stem: f"o/{name}" for rel in files if rel.endswith(".csproj")})
        owners.write_text(json.dumps(links))

    def bare(self, name):
        return self.server / "o" / f"{name}.git"

    def rev(self, name, ref):
        return subprocess.run(["git", "rev-parse", ref], cwd=self.bare(name), capture_output=True, text=True,
                              check=True).stdout.strip()

    def file_at(self, name, ref, path):
        return subprocess.run(["git", "show", f"{ref}:{path}"], cwd=self.bare(name), capture_output=True, text=True,
                              check=True).stdout

    def is_ancestor(self, name, a, b):
        return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=self.bare(name)).returncode == 0

    def release_branches(self, *names):
        for name in names:
            subprocess.run(["git", "branch", "release", "main"], cwd=self.bare(name), check=True)
            subprocess.run(["git", "branch", "release", "main"], cwd=self.root / "make" / name, check=True)

    def publish(self):
        """Stands in for the publish step: the local feed's packages land on the 'org' feed folder."""
        for nupkg in (self.root / "train" / "feed").glob("*.nupkg"):
            (self.root / "orgfeed" / nupkg.name).write_bytes(nupkg.read_bytes())

    def feed_package(self, package_id, version, commit):
        """A package on the 'org' feed folder whose nuspec names the commit it was packed from, as Source Link writes it."""
        (self.root / "orgfeed").mkdir(exist_ok=True)
        repository = f'<repository type="git" commit="{commit}" />' if commit else ""
        nuspec = (f'<?xml version="1.0"?><package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">'
                  f'<metadata><id>{package_id}</id><version>{version}</version>{repository}</metadata></package>')
        with zipfile.ZipFile(self.root / "orgfeed" / f"{package_id}.{version}.nupkg", "w") as z:
            z.writestr(f"{package_id}.nuspec", nuspec)

    def live(self, ref="release"):
        self.feed_env.update(TRAIN_REF=ref, TRAIN_DRY_RUN="false")

    @staticmethod
    def pinned_lib(*pins):
        refs = "".join(f'<PackageReference Include="{package}" Version="{version}" />' for package, version in pins)
        return f'<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>{refs}</ItemGroup></Project>\n'

    def pinned_repo(self, name, up, version="0.0.1.1"):
        lib = self.pinned_lib((f"{up}.Lib", version))
        self.repo(name, {f"{name}.Lib/{name}.Lib.csproj": lib,
                         f"{name}.Lib/Class.cs": f"namespace {name}; public class B : {up}.A {{}}"}, org_feed=True)

    def two_repos(self):
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}",
                         "Up.slnx": '<Solution><Project Path="Up.Lib/Up.Lib.csproj" /></Solution>'})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": csproj(["Up.Lib"]),
                           "Down.Lib/Class.cs": "namespace Down; public class B : Up.A {}",
                           "Down.slnx": '<Solution><Project Path="Down.Lib/Down.Lib.csproj" /></Solution>'})

    def manifest(self, repos, hosts=(), frontends=()):
        path = self.root / "manifest.json"
        path.write_text(json.dumps({"org": "o", "repos": repos, "hosts": list(hosts), "frontends": list(frontends)}))
        self.feed_env["TRAIN_MANIFEST"] = str(path)

    def train(self, command):
        """Run one command of the script, as the workflow's jobs do: a plan is preceded by the source stage (which
        fetches, stamps and hands the build its bundles), and promote-only by the source stage and the build stage's
        discovery. A stage that fails stops there and is what this returns."""
        # Git creates read-only pack files on Windows. Make this throwaway fixture writable before
        # a second plan removes it; production Actions runs on Linux. Do not change train behavior.
        if os.name == "nt" and command in ("plan", "promote-only"):
            for path in (self.root / "train").rglob("*"):
                if path.is_file():
                    path.chmod(path.stat().st_mode | stat.S_IWRITE)
        stages = {"plan": ["source", "plan"], "promote-only": ["source", "discover", "promote-only"]}.get(command, [command])
        # A stage this copy of the script does not have is skipped, so a test still runs (and fails on what it checks)
        # against a script from before the stage boundary.
        for stage in [st for st in stages if st == command or st in self.module.COMMANDS]:
            done = subprocess.run([sys.executable, self.script, stage], env=self.feed_env, text=True,
                                  encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if done.returncode != 0:
                break
        return done


class Split(Fixture):
    """The split command needs git only, so these run without dotnet."""

    def split(self, name, ref="release"):
        self.feed_env.update(TRAIN_REF=ref, TRAIN_SPLIT=name)
        return self.train("split")

    def branches(self, name):
        out = subprocess.run(["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"], cwd=self.bare(name),
                             capture_output=True, text=True, check=True).stdout
        return sorted(out.split())

    def test_a_split_creates_the_branch_at_the_ref_s_tip_in_every_repository_and_host(self):
        self.two_repos()
        self.repo("Host", {"Host.App/Host.App.csproj": csproj(["Up.Lib"])})
        self.release_branches("Up", "Down", "Host")
        on_release = self.commit_to("Up", "release", {"Up.Lib/More.cs": "namespace Up; public class C {}"})
        self.manifest(["Down", "Up"], hosts=[{"repo": "Host"}])
        summary = self.root / "summary.md"
        self.feed_env["GITHUB_STEP_SUMMARY"] = str(summary)
        done = self.split("release-1")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.rev("Up", "release-1"), on_release)            # the ref's tip, not main's
        for name in ("Down", "Host"):
            self.assertEqual(self.rev(name, "release-1"), self.rev(name, "release"))
        for name in ("Up", "Down", "Host"):
            self.assertEqual(self.branches(name), ["main", "release", "release-1"])
        self.assertEqual(self.rev("Up", "release"), on_release)                # the ref itself did not move
        self.assertIn("3 created, 0 already there", done.stdout)
        self.assertIn("## Split `release-1` off `release`", summary.read_text())

    def test_a_second_split_of_the_same_name_keeps_the_release_and_never_takes_what_lanes_merged_since(self):
        self.two_repos()
        self.release_branches("Up", "Down")
        self.manifest(["Down", "Up"])
        self.assertEqual(self.split("release-1").returncode, 0)
        cut = self.rev("Up", "release-1")
        lane = self.commit_to("Up", "release", {"Up.Lib/Lane.cs": "namespace Up; public class Lane {}"})
        self.assertNotEqual(lane, cut)
        again = self.split("release-1")
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assertEqual(self.rev("Up", "release-1"), cut)                    # the lane's merge stays on release
        self.assertEqual(self.rev("Up", "release"), lane)
        self.assertIn("0 created, 2 already there", again.stdout)
        # A fix merged into the split branch is kept too: the split is left exactly as it is.
        subprocess.run(["git", "checkout", "-q", "-b", "release-1", cut], cwd=self.root / "make" / "Up", check=True)
        fix = self.commit_to("Up", "release-1", {"Up.Lib/Fix.cs": "namespace Up; public class Fix {}"})
        self.assertEqual(self.split("release-1").returncode, 0)
        self.assertEqual(self.rev("Up", "release-1"), fix)

    def test_a_split_that_stopped_half_way_is_finished_by_the_next_run(self):
        self.two_repos()
        self.release_branches("Up", "Down")
        self.manifest(["Down", "Up"])
        subprocess.run(["git", "branch", "release-1", "release"], cwd=self.bare("Down"), check=True)
        done = self.split("release-1")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("1 created, 1 already there", done.stdout)
        self.assertEqual(self.rev("Up", "release-1"), self.rev("Up", "release"))

    def test_a_repository_with_neither_branch_fails_the_split_before_anything_is_created(self):
        self.two_repos()
        self.release_branches("Down")                                         # Up has no release branch
        self.manifest(["Down", "Up"])
        refused = self.split("release-1")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("Up has neither branch. Nothing was created.", refused.stdout)
        self.assertEqual(self.branches("Down"), ["main", "release"])
        self.assertEqual(self.branches("Up"), ["main"])

    def test_a_split_name_that_is_main_the_ref_or_cannot_exist_beside_the_ref_is_refused_before_any_read(self):
        self.two_repos()
        self.release_branches("Up", "Down")
        self.manifest(["Down", "Up"])
        for name, why in (("main", "must be a branch of its own, not main"),
                          ("release", "must be a branch of its own, not the ref it splits off"),
                          ("release/1", "cannot exist beside 'release'"),
                          ("has space", "is not a branch name"), ("-x", "is not a branch name"),
                          ("a..b", "is not a branch name")):
            with self.subTest(name=name):
                refused = self.split(name)
                self.assertNotEqual(refused.returncode, 0, refused.stdout)
                self.assertIn(why, refused.stdout)
                self.assertNotIn("ls-remote", refused.stdout)
        for name in ("Up", "Down"):
            self.assertEqual(self.branches(name), ["main", "release"])

    def test_without_a_split_the_command_does_nothing_and_every_command_keeps_the_ref(self):
        self.two_repos()
        self.release_branches("Up", "Down")
        self.manifest(["Down", "Up"])
        self.feed_env.update(TRAIN_REF="release", TRAIN_SPLIT="  ")
        done = self.train("split")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("No split was asked for.", done.stdout)
        self.assertEqual(self.branches("Up"), ["main", "release"])
        from unittest.mock import patch
        with patch.dict(os.environ, TRAIN_REF="release", TRAIN_SPLIT=""):
            self.assertEqual(self.module.train_ref(), "release")
        with patch.dict(os.environ, TRAIN_REF="release", TRAIN_SPLIT="release-1"):
            self.assertEqual(self.module.train_ref(), "release-1")


class Frontends(Fixture):
    """A frontend has no .csproj, so these run with git and node only (no dotnet): a package repository with no project
    stands beside it, as the manifest needs one."""

    GATE = ["node --test test/*.test.mjs", "mkdir -p dist && cp src/index.html dist/"]

    def setUp(self):
        super().setUp()
        self.repo("Lib", {"README.md": "no project"})
        self.repo("Web", {"src/index.html": "<p>v1</p>", "package.json": '{"type": "module"}',
                          "test/a.test.mjs": "import test from 'node:test'; test('ok', () => {});"})
        self.release_branches("Lib", "Web")
        self.manifest([{"repo": "Lib", "test": False}], frontends=[{"repo": "Web", "gate": self.GATE}])
        self.feed_env["TRAIN_REF"] = "release"
        self.out = self.root / "github_output"
        self.feed_env["GITHUB_OUTPUT"] = str(self.out)

    def state(self):
        return json.loads((self.root / "train/plan.json").read_text())

    def outputs(self):
        lines = self.out.read_text().splitlines() if self.out.exists() else []
        return dict(line.split("=", 1) for line in lines)

    def gate(self, row):
        """Run the frontend-gates job's Gate step, as the workflow ships it, on the archive the plan made."""
        steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["frontend-gates"]["steps"]
        workspace = self.root / "workspace"
        if workspace.exists():
            shutil.rmtree(workspace)
        workspace.mkdir()
        self.gate_summary = self.root / "gate-summary.md"
        # The job's and each step's env as the workflow declares them, with the contexts a runner would fill in.
        job_env = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["frontend-gates"].get("env", {})
        contexts = {"${{ matrix.frontend.repo }}": row["repo"], "${{ matrix.frontend.sha }}": row["sha"],
                    "${{ matrix.frontend.digest }}": row["digest"], "${{ toJSON(matrix.frontend.gate) }}": json.dumps(row["gate"]),
                    "${{ matrix.frontend.shard }}": row["shard"],
                    "${{ github.workspace }}/_frontends": str(self.root / "frontends")}

        def fill(value):
            for expression, actual in contexts.items():
                value = value.replace(expression, actual)
            self.assertNotIn("${{", value)
            return value

        # The source stage wrote the archives to TRAIN_FRONTENDS, root/frontends here; the job restores that same folder
        # into its own workspace.
        base = {"PATH": os.environ["PATH"], "GITHUB_WORKSPACE": str(workspace), "GITHUB_STEP_SUMMARY": str(self.gate_summary),
                "RUNNER_TEMP": str(self.root), **{k: fill(str(v)) for k, v in job_env.items()}}
        output = ""
        for name in ("Extract the archived tree", "Gate"):
            step = next(s for s in steps if s.get("name") == name)
            env = {**base, **{k: fill(str(v)) for k, v in step.get("env", {}).items()}}
            done = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT)
            output += done.stdout
            if done.returncode != 0:
                break
        done.stdout = output
        return done, workspace / "frontend"

    def test_a_frontend_rides_once_its_release_is_ahead_and_the_plan_archives_it_for_the_gate_job(self):
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        self.assertEqual((self.state()["frontends"], self.state()["frontends_selected"]), (["Web"], []))
        self.assertEqual(self.outputs()["frontends-matrix"], "[]")
        self.assertIn("Nothing changed since the last train", plan.stdout)
        sha = self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = self.state()
        self.assertEqual((state["selected"], state["frontends_selected"]), ([], ["Web"]))
        self.assertEqual(state["repos"]["Web"]["items"], [])                     # main..sha only: not main's own (test:T1)
        rows = json.loads(self.outputs()["frontends-matrix"])
        archive = self.root / "frontends" / "Web.tar"
        self.assertEqual(rows, [{"repo": "Web", "sha": sha, "gate": self.GATE,
                                 "digest": self.module.sha256_of(archive), "shard": "1/1"}])
        with tarfile.open(archive) as tar:
            self.assertEqual(tar.extractfile("src/index.html").read(), b"<p>v2</p>")
            self.assertFalse(any(n.startswith(".git/") for n in tar.getnames()))
        # The build step never runs a frontend's gate: a failing frontend test cannot fail (or reach) the train job.
        self.commit_to("Web", "release", {"test/b.test.mjs": "import test from 'node:test'; test('no', () => { throw 1; });"})
        self.assertEqual(self.train("plan").returncode, 0)
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        self.assertNotIn("node --test", build.stdout)

    def test_the_gate_step_runs_every_command_in_the_archived_tree_and_fails_on_the_first_that_fails(self):
        self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        self.assertEqual(self.train("plan").returncode, 0)
        row = json.loads(self.outputs()["frontends-matrix"])[0]
        done, tree = self.gate(row)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("Web: gate passed at", done.stdout)
        self.assertEqual((tree / "dist" / "index.html").read_text(), "<p>v2</p>")   # the glob expanded, steps ran in order
        self.assertIn(f"✅ Frontend Web at `{row['sha'][:12]}`: gate passed", self.gate_summary.read_text())
        self.commit_to("Web", "release", {"test/b.test.mjs": "import test from 'node:test'; test('no', () => { throw 1; });"})
        self.out.unlink()
        self.assertEqual(self.train("plan").returncode, 0)
        done, tree = self.gate(json.loads(self.outputs()["frontends-matrix"])[0])
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("::error::Web: gate command failed", done.stdout)
        self.assertFalse((tree / "dist").exists())                                  # stopped at the first failure
        self.assertIn("❌ Frontend Web", self.gate_summary.read_text())

    def test_shards_give_one_row_each_and_together_run_every_test_once(self):
        note = self.root / "ran.txt"
        gate = ["node --test --test-shard=$GATE_SHARD test/*.test.mjs"]
        self.manifest([{"repo": "Lib", "test": False}], frontends=[{"repo": "Web", "gate": gate, "shards": 3}])
        self.commit_to("Web", "release", {f"test/{n}.test.mjs":
                       f"import test from 'node:test'; import {{appendFileSync}} from 'node:fs'; "
                       f"test('t', () => appendFileSync({json.dumps(str(note))}, '{n} '));" for n in "abcde"})
        self.assertEqual(self.train("plan").returncode, 0)
        rows = json.loads(self.outputs()["frontends-matrix"])
        self.assertEqual([r["shard"] for r in rows], ["1/3", "2/3", "3/3"])
        self.assertEqual(len({(r["repo"], r["sha"], r["digest"]) for r in rows}), 1)
        self.assertEqual(json.loads((self.root / "handoff/source.json").read_text())["frontends"],
                         [{"repo": "Web", "sha": rows[0]["sha"]}])                 # one frontend, not three
        for row in rows:
            done, _ = self.gate(row)
            self.assertEqual(done.returncode, 0, done.stdout)
            self.assertIn(f"(part {row['shard']})", self.gate_summary.read_text())
        self.assertEqual(sorted(note.read_text().split()), list("abcde"))

    def recorded(self, result="success", rows=None):
        self.feed_env.update(TRAIN_GATED_ROWS=rows or self.outputs()["frontends-matrix"], TRAIN_GATES_RESULT=result)
        done = self.train("record-gates")
        self.assertEqual(done.returncode, 0, done.stdout)
        return done.stdout

    def marked(self, ref):
        return subprocess.run(["git", "show-ref", "--verify", "--quiet", ref], cwd=self.bare("Web")).returncode == 0

    def rows(self):
        self.out.unlink(missing_ok=True)
        done = self.train("plan")
        self.assertEqual(done.returncode, 0, done.stdout)
        return json.loads(self.outputs()["frontends-matrix"])

    def test_a_gate_that_passed_on_the_same_commit_is_not_run_again_and_still_promotes(self):
        self.feed_env.update(TRAIN_REUSE_TESTS="true", REPOS_TOKEN="secret", GITHUB_REPOSITORY="o/Lib", GITHUB_RUN_ID="7")
        sha = self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        self.assertEqual(len(self.rows()), 1)
        self.assertIn("Recorded passed gates for Web", self.recorded())
        self.assertEqual(self.rev("Web", f"refs/train-gates/{sha}"), sha)
        self.live()
        self.assertEqual(self.rows(), [])                                       # the live run on the same commit
        for command in ("build", "publish", "promote"):
            done = self.train(command)
            self.assertEqual(done.returncode, 0, f"{command}: {done.stdout}")
        self.assertEqual(self.outputs()["frontends-promotable"], f"Web={sha}")     # it still rides

    def test_what_makes_a_passed_gate_run_again(self):
        self.feed_env.update(TRAIN_REUSE_TESTS="true", REPOS_TOKEN="secret", GITHUB_REPOSITORY="o/Lib")
        self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        ran = json.dumps(self.rows())
        mark = f"refs/train-gates/{self.rev('Web', 'release')}"
        self.recorded()
        self.assertEqual(self.rows(), [])
        for name, value in (("TRAIN_REUSE_TESTS", "false"), ("REPOS_TOKEN", "another"), ("TRAIN_GATE_RUNNER", "big"),
                            ("TRAIN_GATE_NODE", "24")):
            before = self.feed_env.get(name)
            self.feed_env[name] = value
            self.assertEqual(len(self.rows()), 1, name)
            self.feed_env[name] = before if before is not None else ""
            self.assertEqual(self.rows(), [], name)
        self.manifest([{"repo": "Lib", "test": False}], frontends=[{"repo": "Web", "gate": [*self.GATE, "true"]}])
        self.assertEqual(len(self.rows()), 1)                                   # another gate
        self.manifest([{"repo": "Lib", "test": False}], frontends=[{"repo": "Web", "gate": self.GATE}])
        self.assertTrue(self.marked(mark))
        self.assertIn("Dropped any earlier passed gate of Web", self.recorded("failure", ran))
        self.assertEqual(len(self.rows()), 1)                                   # it failed since
        self.assertFalse(self.marked(mark))                                     # and Web's own CI must run its suite again
        self.assertNotIn("::warning::", self.recorded("failure", ran))          # a mark already gone is fine
        self.recorded("success", ran)
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.marked(mark))
        sha = self.commit_to("Web", "release", {"src/index.html": "<p>v3</p>"})
        self.assertEqual([r["sha"] for r in self.rows()], [sha])                # another commit

    def test_a_failed_gate_loses_its_mark_even_when_the_record_cannot_be_written(self):
        self.feed_env.update(TRAIN_REUSE_TESTS="true", REPOS_TOKEN="secret", GITHUB_REPOSITORY="o/Lib")
        sha = self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        ran = json.dumps(self.rows())
        self.recorded()
        self.assertTrue(self.marked(f"refs/train-gates/{sha}"))
        hook = self.bare("Lib") / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.assertIn("::warning::This run's gates were not recorded", self.recorded("failure", ran))
        self.assertFalse(self.marked(f"refs/train-gates/{sha}"))
        self.recorded("success", ran)                                           # and no mark without its record
        self.assertFalse(self.marked(f"refs/train-gates/{sha}"))

    def test_a_gate_at_an_overridden_ref_is_not_recorded(self):
        self.feed_env.update(TRAIN_REUSE_TESTS="true", REPOS_TOKEN="secret", GITHUB_REPOSITORY="o/Lib")
        sha = self.commit_to("Web", "lane", {"src/index.html": "<p>lane</p>"}, new=True)
        self.feed_env["TRAIN_REF_OVERRIDES"] = "Web=lane"
        self.assertEqual([r["sha"] for r in self.rows()], [sha])
        self.assertNotIn("Recorded", self.recorded())
        self.assertEqual(len(self.rows()), 1)

    def test_a_live_train_leaves_a_frontend_s_main_to_the_caller_s_promote_only(self):
        sha = self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        main = self.rev("Web", "main")
        self.live()
        for command in ("plan", "build", "publish", "promote"):
            done = self.train(command)
            self.assertEqual(done.returncode, 0, f"{command}: {done.stdout}")
        self.assertEqual(self.rev("Web", "main"), main)                           # the train never moves a frontend
        version = self.state()["version"]
        self.assertEqual(self.outputs()["frontends-promotable"], f"Web={sha}")
        self.assertEqual(self.outputs()["hosts-promoted"], "")
        # The caller's after-deploy job: promote-only with frontends-ready and the train version.
        self.feed_env.update(TRAIN_PROMOTE=self.outputs()["frontends-promotable"], TRAIN_VERSION=version)
        done = self.train("promote-only")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("Web (frontend): main moves to the sha train", done.stdout)
        self.assertEqual(self.rev("Web", "main"), sha)
        self.assertEqual(self.rev("Web", f"train/{version}^{{commit}}"), sha)
        again = self.train("promote-only")                                        # a repeat is refused, nothing moves
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already exists", again.stdout)

    def test_promote_only_refuses_a_frontend_beside_a_repository_or_host_and_moves_nothing(self):
        web = self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        lib = self.commit_to("Lib", "release", {"README.md": "changed"})
        mains = (self.rev("Web", "main"), self.rev("Lib", "main"))
        self.live()
        self.feed_env.update(TRAIN_PROMOTE=f"Lib={lib},Web={web}", TRAIN_VERSION="0.0.1.1")
        done = self.train("promote-only")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("promote-only promotes frontends in a call of their own", done.stdout)
        self.assertEqual((self.rev("Web", "main"), self.rev("Lib", "main")), mains)

    def test_after_a_split_train_the_frontends_promote_only_takes_the_same_split(self):
        # The README's after-deploy call passes the train's split: the gated sha is on the split branch, not on release.
        self.feed_env.update(TRAIN_SPLIT="release-1")
        self.assertEqual(self.train("split").returncode, 0)
        sha = self.commit_to("Web", "release-1", {"src/index.html": "<p>split</p>"}, new=True)
        self.live()
        for command in ("plan", "build", "publish", "promote"):
            done = self.train(command)
            self.assertEqual(done.returncode, 0, f"{command}: {done.stdout}")
        self.assertEqual(self.outputs()["frontends-promotable"], f"Web={sha}")
        self.feed_env.update(TRAIN_PROMOTE=f"Web={sha}", TRAIN_VERSION=self.state()["version"])
        without = dict(self.feed_env); without.pop("TRAIN_SPLIT")
        refused = subprocess.run([sys.executable, self.script, "promote-only"], env=without, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)                # without the split: not on release
        done = self.train("promote-only")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.rev("Web", "main"), sha)

    def test_a_split_creates_the_branch_in_a_frontend_and_the_plan_reads_it_there(self):
        sha = self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        self.feed_env.update(TRAIN_SPLIT="release-1")
        done = self.train("split")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.rev("Web", "release-1"), sha)
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        self.assertEqual((self.state()["repos"]["Web"]["ref"], self.state()["frontends_selected"]), ("release-1", ["Web"]))

    def test_a_live_train_leaves_out_a_frontend_whose_main_has_a_merge_commit_release_lacks_and_still_ships(self):
        # A hand promotion through a merge PR leaves main with a merge commit release never got.
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.root / "make" / "Web", check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m",
                        "Merge pull request #1 from o/release"], cwd=self.root / "make" / "Web", check=True)
        subprocess.run(["git", "push", "-q", str(self.bare("Web")), "main"], cwd=self.root / "make" / "Web", check=True)
        self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        self.commit_to("Lib", "release", {"README.md": "a docs change still ships"})
        self.live()
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)                         # the rest of the train is not held
        state = self.state()
        self.assertEqual((state["selected"], state["frontends_selected"]), (["Lib"], []))
        self.assertEqual(state["repos"]["Web"]["reason"], "left out: main is not an ancestor of release; merge main into it")
        self.assertTrue(any("Merge main into release first" in w and "leaves this frontend out" in w for w in state["warnings"]))
        self.assertEqual(self.outputs()["frontends-matrix"], "[]")

    def test_promote_only_refuses_a_frontend_sha_that_is_not_on_release(self):
        self.commit_to("Web", "release", {"src/index.html": "<p>v2</p>"})
        lane = self.commit_to("Web", "lane", {"src/index.html": "<p>unreviewed</p>"}, new=True)
        self.live()
        self.feed_env.update(TRAIN_PROMOTE=f"Web={lane}", TRAIN_VERSION="0.0.1.1")
        done = self.train("promote-only")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("is not on release", done.stdout)
        self.assertNotEqual(self.rev("Web", "main"), lane)


@unittest.skipUnless(os.environ.get("TRAIN_DOTNET"), "set TRAIN_DOTNET=1 to run the dotnet end-to-end tests")
class EndToEnd(Fixture):
    def test_two_repos_pack_in_order_with_one_version_and_downstream_depends_on_the_train_version(self):
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}",
                         "Up.slnx": '<Solution><Project Path="Up.Lib/Up.Lib.csproj" /></Solution>'})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": csproj(["Up.Lib"]),
                           "Down.Lib/Class.cs": "namespace Down; public class B : Up.A {}",
                           "Down.slnx": '<Solution><Project Path="Down.Lib/Down.Lib.csproj" /></Solution>'})
        self.manifest(["Down", "Up"])
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        self.assertIn("Repository order: Up -> Down", plan.stdout)
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        result = json.loads((self.root / "train/plan.json").read_text())
        version = result["version"]
        self.assertEqual([p["id"] for p in result["packages"]], ["Up.Lib", "Down.Lib"])
        self.assertTrue(all(p["version"] == version for p in result["packages"]))
        self.assertEqual(result["packages"][1]["dependencies"], [f"Up.Lib {version}"])
        self.assertEqual(result["repos"]["Down"]["items"], ["test:T1"])

    def test_an_exact_pin_on_an_in_train_package_is_bumped_before_packing(self):
        # Down pins Up.Lib to a version that exists on no feed at all: the build can only succeed if the train moved
        # the pin to the train version before packing, so the nuspec names the train version and the source tree
        # carries the bumped pin (the commit it would make on a live train).
        pinned = csproj([]).replace("<ItemGroup></ItemGroup>",
                                   '<ItemGroup><PackageReference Include="Up.Lib" Version="0.0.1.1" /></ItemGroup>')
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}",
                         "Up.slnx": '<Solution><Project Path="Up.Lib/Up.Lib.csproj" /></Solution>'})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": pinned,
                           "Down.Lib/Class.cs": "namespace Down; public class B : Up.A {}",
                           "Down.slnx": '<Solution><Project Path="Down.Lib/Down.Lib.csproj" /></Solution>'})
        self.manifest(["Down", "Up"])
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        state = json.loads((self.root / "train" / "plan.json").read_text())
        version = state["version"]
        self.assertIn(f"Down: pinned 1 reference(s): Up.Lib (0.0.1.1 -> {version})", build.stdout)
        pins = [[Path(path).as_posix(), package, old, new] for path, package, old, new in state["repos"]["Down"]["pins"]]
        self.assertEqual(pins, [["Down.Lib/Down.Lib.csproj", "Up.Lib", "0.0.1.1", version]])
        down = next(p for p in state["packages"] if p["id"] == "Down.Lib")
        self.assertEqual(down["dependencies"], [f"Up.Lib {version}"])
        self.assertIn(f'Include="Up.Lib" Version="{version}"',
                      (self.root / "train" / "src" / "Down" / "Down" / "Down.Lib" / "Down.Lib.csproj").read_text())
        self.assertNotIn("train_commits", state["repos"]["Down"])  # a dry run commits nothing

    def test_a_sibling_checkout_switch_never_sees_the_other_train_repos(self):
        # Like meshNet.Commerce: a project that builds against a sibling checkout when one sits next to it must build
        # and pack in the train exactly as it does alone, against the package.
        probe = "$(MSBuildThisFileDirectory)../../Up/Up.Lib/Up.Lib.csproj"
        down = (f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup Condition="Exists(\'{probe}\')">'
                f'<DefineConstants>$(DefineConstants);SIBLING</DefineConstants></PropertyGroup><ItemGroup>'
                f'<PackageReference Include="Up.Lib" Version="*" /></ItemGroup></Project>\n')
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}",
                         "Up.slnx": '<Solution><Project Path="Up.Lib/Up.Lib.csproj" /></Solution>'})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": down,
                           "Down.Lib/Class.cs": "#if SIBLING\n#error the train exposed a sibling checkout\n#endif\n"
                                                "namespace Down; public class B : Up.A {}",
                           "Down.slnx": '<Solution><Project Path="Down.Lib/Down.Lib.csproj" /></Solution>'})
        self.manifest(["Up", "Down"])
        self.assertEqual(self.train("plan").returncode, 0)
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        self.assertNotIn("the train exposed a sibling checkout", build.stdout)

    def test_a_repo_unchanged_since_its_train_tag_is_not_selected(self):
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.slnx": "<Solution />"})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": csproj(["Up.Lib"]), "Down.slnx": "<Solution />"})
        bare = self.server / "o" / "Up.git"
        subprocess.run(["git", "tag", "train/0.0.1.1", "main"], cwd=bare, check=True)
        self.feed_package("Up.Lib", "0.0.1.1", self.rev("Up", "main"))  # published by that train
        self.manifest(["Up", "Down"])
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        result = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(result["selected"], ["Down"])
        self.assertEqual(result["repos"]["Up"]["reason"], "unchanged since train/0.0.1.1")
        self.assertEqual(result["train_ids"], ["Down.Lib"])

    # --- coordinator:C47: only packages whose project changed since their last publication ----------------------------

    def test_a_train_publishes_only_the_packages_that_changed_and_still_promotes_a_docs_only_change(self):
        """The owner's correction on Release 1: "We only deploy packages when the corresponding project has a change." After
        a first train published everything, the second packs and pushes only a changed package, a never-published one and
        a dependent of a changed one; a repository with only a docs change is promoted and tagged with nothing published;
        unchanged repositories are skipped entirely."""
        lib = lambda ns: f"namespace {ns}; public class A {{}}"
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": lib("Up"),
                         "Up.Extra/Up.Extra.csproj": csproj([]), "Up.Extra/Class.cs": lib("UpExtra")})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": csproj(["Up.Lib"]), "Down.Lib/Class.cs": lib("Down")})
        self.repo("Side", {"Side.Lib/Side.Lib.csproj": csproj(["Up.Extra"]), "Side.Lib/Class.cs": lib("Side")})
        self.repo("Docs", {"Docs.Lib/Docs.Lib.csproj": csproj([]), "Docs.Lib/Class.cs": lib("Docs"), "README.md": "v1"})
        self.repo("Quiet", {"Quiet.Lib/Quiet.Lib.csproj": csproj([]), "Quiet.Lib/Class.cs": lib("Quiet")})
        names = ["Up", "Down", "Side", "Docs", "Quiet"]
        self.release_branches(*names)
        self.manifest([{"repo": n, "test": False} for n in names])
        self.live()
        for step in ("plan", "build"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        first = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(len(first["packages"]), 6)                            # nothing was published yet: all of it
        self.assertTrue(all(reason == "never published" for reason in first["ship"].values()), first["ship"])
        self.publish()
        self.assertEqual(self.train("promote").returncode, 0)
        # Lanes merge into release: Up.Lib's code, a new package in Up, and a README in Docs.
        self.commit_to("Up", "release", {"Up.Lib/Class.cs": "namespace Up; public class A { public int B; }",
                                         "Up.New/Up.New.csproj": csproj([]), "Up.New/Class.cs": lib("UpNew")})
        self.commit_to("Docs", "release", {"README.md": "v2"})
        for step in ("plan", "build"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        second = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(sorted(second["ship"]), ["Down.Lib", "Up.Lib", "Up.New"])
        self.assertEqual(second["ship"]["Up.Lib"], f"changed since train/{first['version']}: Up.Lib/Class.cs")
        self.assertEqual(second["ship"]["Up.New"], "never published")
        self.assertEqual(second["ship"]["Down.Lib"], "depends on Up.Lib, in this train")
        self.assertEqual(second["selected"], ["Up", "Down", "Docs"])
        self.assertEqual(second["repos"]["Docs"]["reason"], "release is ahead of main; no package changed, nothing to publish")
        self.assertEqual(second["repos"]["Quiet"]["reason"], f"unchanged since train/{first['version']}")
        self.assertEqual(sorted(p["id"] for p in second["packages"]), ["Down.Lib", "Up.Lib", "Up.New"])
        packed = sorted(p.name for p in (self.root / "train" / "feed").glob("*.nupkg"))
        self.assertEqual(packed, sorted(f"{i}.{second['version']}.nupkg" for i in ("Down.Lib", "Up.Lib", "Up.New")))
        self.publish()
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        tag = f"train/{second['version']}"
        self.assertEqual(self.rev("Docs", "main"), self.rev("Docs", "release"))    # the docs change reached main ...
        self.assertEqual(self.rev("Docs", f"{tag}^{{commit}}"), self.rev("Docs", "main"))  # ... tagged, nothing published
        for name in ("Side", "Quiet"):
            self.assertNotEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", tag], cwd=self.bare(name),
                                               capture_output=True).returncode, 0, name)
        record = self.train("record")
        self.assertIn("Packages: 7 considered, 3 in this train;", record.stdout)
        self.assertIn("| Down.Lib | depends on Up.Lib, in this train |", record.stdout)

    def test_without_a_train_tag_the_baseline_is_the_commit_the_feed_s_newest_version_was_packed_from(self):
        """A repository no train has tagged yet (the six the first train stranded): each package counts from the commit its
        newest feed version names. When the repository never received that commit (an early train's pin commit), the ref
        as it stood 30 minutes before that version's stamp stands in; with nothing that old, the package counts as
        changed."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}",
                         "Up.Two/Up.Two.csproj": csproj([]), "Up.Two/Class.cs": "namespace UpTwo; public class A {}",
                         "Up.Three/Up.Three.csproj": csproj([]), "Up.Three/Class.cs": "namespace Up3; public class A {}"})
        built = self.rev("Up", "main")
        self.commit_to("Up", "main", {"Up.Two/More.cs": "namespace UpTwo; public class More {}"})
        self.manifest([{"repo": "Up", "test": False}])
        tomorrow = self.module.normalized_version(*self.module.stamp(datetime.now(timezone.utc) + timedelta(days=1)), (0, 0))
        self.feed_package("Up.Lib", "0.0.2000.1", "e" * 40)                       # older, ignored
        self.feed_package("Up.Lib", "0.0.2474.11566", built)                      # packed from a commit Up has
        self.feed_package("Up.Two", tomorrow, "f" * 40)                           # an unpushed commit, stamped later
        self.feed_package("Up.Three", "0.0.2000.1", "f" * 40)                     # an unpushed commit, before Up existed
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        decisions = state["decisions"]
        self.assertEqual((decisions["Up.Lib"]["baseline"], decisions["Up.Lib"]["how"]),
                         (built, f"since 0.0.2474.11566 ({built[:12]})"))
        self.assertNotIn("Up.Lib", state["ship"])                                 # Up.Two's change is not Up.Lib's
        self.assertEqual(decisions["Up.Two"]["baseline"], self.rev("Up", "main"))  # the ref before the stamp: no change
        self.assertIn("which Up does not have, so main as of", decisions["Up.Two"]["how"])
        self.assertNotIn("Up.Two", state["ship"])
        self.assertIsNone(decisions["Up.Three"]["baseline"])
        self.assertEqual(state["ship"]["Up.Three"], "0.0.2000.1 was packed from ffffffffffff, which Up does not have")
        self.assertEqual(state["selected"], ["Up"])

    def test_a_package_outside_the_train_whose_stale_pin_a_sibling_s_dependency_outpaces_still_packs(self):
        """Run 38710323286's NU1605, end to end: Up.Lib is not in the train (unchanged since its newest release, 0.0.2.1),
        Down.Types is not either and its published 0.0.2.1 names Up.Lib >= 0.0.2.1, and the never-published Down.Models
        floats Down.Types while its csproj still pins Up.Lib 0.0.1.1. The train packs Down.Models against Up.Lib 0.0.2.1,
        the newest release published ahead of it, and moves the stale pins forward in Down's tree, never back."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"},
                  org_feed=True)
        types = self.pinned_lib(("Up.Lib", "0.0.1.1"))
        models = self.pinned_lib(("Down.Types", "*"), ("Up.Lib", "0.0.1.1"))
        self.repo("Down", {"Down.Types/Down.Types.csproj": types, "Down.Types/Class.cs": "namespace DownTypes; class T {}",
                           "Down.Models/Down.Models.csproj": models,
                           "Down.Models/Class.cs": "namespace DownModels; class M {}"}, org_feed=True)

        def released(package_id, version, commit, deps=()):
            dependencies = "".join(f'<dependency id="{d}" version="{v}" />' for d, v in deps)
            nuspec = (f'<?xml version="1.0"?><package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">'
                      f'<metadata><id>{package_id}</id><version>{version}</version><authors>t</authors>'
                      f'<description>t</description><repository type="git" commit="{commit}" />'
                      f'<dependencies><group>{dependencies}</group></dependencies></metadata></package>')
            with zipfile.ZipFile(self.root / "orgfeed" / f"{package_id}.{version}.nupkg", "w") as z:
                z.writestr(f"{package_id}.nuspec", nuspec)

        up, down = self.rev("Up", "main"), self.rev("Down", "main")
        released("Up.Lib", "0.0.1.1", up)
        released("Up.Lib", "0.0.2.1", up)                                       # published ahead, by an earlier train
        released("Down.Types", "0.0.2.1", down, [("Up.Lib", "[0.0.2.1, )")])    # packed with the pin that train set
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(state["train_ids"], ["Down.Models"])
        self.assertEqual(state["published"], {"Down.Types": "0.0.2.1", "Up.Lib": "0.0.2.1"})
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        self.assertNotIn("NU1605", build.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        pins = sorted((Path(path).as_posix(), package, old, new) for path, package, old, new in state["repos"]["Down"]["pins"])
        self.assertEqual(pins, [("Down.Models/Down.Models.csproj", "Up.Lib", "0.0.1.1", "0.0.2.1"),
                                ("Down.Types/Down.Types.csproj", "Up.Lib", "0.0.1.1", "0.0.2.1")])
        _, _, deps = self.module.nuspec_of(self.module.find_package("Down.Models", state["version"]))
        self.assertIn(("Up.Lib", "0.0.2.1"), deps)

    def test_a_repo_cycle_fails_the_plan_naming_it(self):
        self.repo("A", {"A.Lib/A.Lib.csproj": csproj(["B.Lib"])})
        self.repo("B", {"B.Lib/B.Lib.csproj": csproj(["A.Lib"])})
        self.manifest(["A", "B"])
        plan = self.train("plan")
        self.assertNotEqual(plan.returncode, 0)
        self.assertIn("repository dependency cycle: A -> B -> A", plan.stdout)

    def test_a_failing_test_leaves_nothing_to_publish(self):
        failing = "namespace T; public class F { [Xunit.Fact] public void Fails() => Xunit.Assert.True(false); }"
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}",
                         "Up.slnx": '<Solution><Project Path="Up.Lib/Up.Lib.csproj" /></Solution>'})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": csproj(["Up.Lib"]),
                           "Tests/Down.Tests.csproj": TEST_CSPROJ.format(refs='<ProjectReference Include="../Down.Lib/Down.Lib.csproj" />'),
                           "Tests/F.cs": failing,
                           "Down.slnx": '<Solution><Project Path="Down.Lib/Down.Lib.csproj" />'
                                        '<Project Path="Tests/Down.Tests.csproj" /></Solution>'})
        self.manifest(["Up", "Down"])
        self.assertEqual(self.train("plan").returncode, 0)
        build = self.train("build")
        self.assertNotEqual(build.returncode, 0, build.stdout)
        self.assertIn("Failed!", build.stdout)  # the test gate failed, not a restore
        # publish reads the package list build writes only after EVERY repo passed: it is still empty.
        self.assertEqual(json.loads((self.root / "train/plan.json").read_text())["packages"], [])

    def test_a_dry_run_ref_override_takes_that_repository_at_its_branch_and_warns_once_main_moves_past_it(self):
        self.two_repos()
        lane = self.commit_to("Down", "lane", {"Down.Lib/Lane.cs": "namespace Down; public class Lane {}"}, new=True)
        self.manifest(["Down", "Up"])
        self.feed_env["TRAIN_REF_OVERRIDES"] = "Down=lane"
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["repos"]["Down"]["ref"], state["repos"]["Down"]["sha"]), ("lane", lane))
        self.assertEqual(state["repos"]["Up"]["ref"], "main")
        self.assertEqual((state["overrides"], state["warnings"]), ({"Down": "lane"}, []))
        self.assertIn("Down: lane " + lane[:12] + " (override)", plan.stdout)
        # main moves past the lane branch: a dry run warns, still builds the branch, and the summary carries both facts.
        self.commit_to("Down", "main", {"Down.Lib/Main.cs": "namespace Down; public class M {}"})
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(len(state["warnings"]), 1, state["warnings"])
        self.assertIn("Down: main (", state["warnings"][0])
        self.assertIn("is not an ancestor of lane", state["warnings"][0])
        self.assertIn("A live train refuses this repository.", state["warnings"][0])
        self.assertIn("WARNING Down: main (", plan.stdout)
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        verify = self.train("verify")                                 # the release job verifies a dry run too
        self.assertEqual(verify.returncode, 0, verify.stdout)
        record = self.train("record")
        self.assertEqual(record.returncode, 0, record.stdout)
        self.assertIn("Overrides (dry run only): `Down=lane`.", record.stdout)
        self.assertIn("- ⚠️ Down: main (", record.stdout)

    def test_ref_overrides_are_refused_on_a_live_train_and_for_a_repository_outside_the_manifest(self):
        self.two_repos()
        self.manifest(["Down", "Up"])
        self.feed_env["TRAIN_REF_OVERRIDES"] = "Down=lane"
        self.feed_env["TRAIN_DRY_RUN"] = "false"
        plan = self.train("plan")
        self.assertNotEqual(plan.returncode, 0, plan.stdout)
        self.assertIn("ref overrides are for dry runs only", plan.stdout)
        work = self.root / "train"
        self.assertEqual(list(work.rglob(".git")) if work.exists() else [], [], "a refused plan must clone nothing")
        self.feed_env["TRAIN_DRY_RUN"] = "true"
        self.feed_env["TRAIN_REF_OVERRIDES"] = "Nope=lane"
        plan = self.train("plan")
        self.assertNotEqual(plan.returncode, 0, plan.stdout)
        self.assertIn("not in the manifest: Nope", plan.stdout)

    def test_conflicting_ref_overrides_fail_before_any_checkout_or_existing_work_deletion(self):
        self.two_repos()
        self.manifest(["Down", "Up"])
        work = self.root / "train"
        work.mkdir()
        sentinel = work / "keep.txt"
        sentinel.write_text("existing work")
        for entries in ("Down=lane,Down=main", "Down=main\nDown=lane"):
            self.feed_env["TRAIN_REF_OVERRIDES"] = entries
            plan = self.train("plan")
            self.assertNotEqual(plan.returncode, 0, plan.stdout)
            self.assertIn("conflicting ref overrides for Down", plan.stdout)
            self.assertEqual(sentinel.read_text(), "existing work")
            self.assertEqual(list(work.rglob(".git")), [], "conflicting overrides must clone nothing")
            self.assertNotIn("git clone", plan.stdout)

    def test_identical_ref_override_repeats_plan_the_requested_ref_once(self):
        self.two_repos()
        self.manifest(["Down", "Up"])
        self.feed_env["TRAIN_REF_OVERRIDES"] = " Down = main,\nDown=main"
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(state["overrides"], {"Down": "main"})
        self.assertEqual(state["repos"]["Down"]["ref"], "main")
        self.assertEqual(plan.stdout.count("Down: main "), 1)

    def test_a_live_train_still_refuses_a_repository_whose_main_is_not_an_ancestor_of_the_ref(self):
        self.two_repos()
        for name in ("Up", "Down"):
            self.commit_to(name, "lane", {f"{name}.Lib/Lane.cs": f"namespace {name}; public class Lane {{}}"}, new=True)
        self.commit_to("Down", "main", {"Down.Lib/Main.cs": "namespace Down; public class M {}"})
        self.manifest(["Down", "Up"])
        self.feed_env["TRAIN_REF"] = "lane"
        self.feed_env["TRAIN_DRY_RUN"] = "false"
        plan = self.train("plan")
        self.assertNotEqual(plan.returncode, 0, plan.stdout)
        self.assertIn("Down: main (", plan.stdout)
        self.assertIn("is not an ancestor of lane", plan.stdout)
        self.assertNotIn("WARNING", plan.stdout)

    # --- coordinator:C44: a ref that moves between plan and promote, stranding, reconciling, promote-only -----------------

    def test_a_ref_that_moves_during_the_train_keeps_the_lane_s_work_and_strands_nothing_else(self):
        """The first live train (0.0.2474.11566): Commerce's release moved between plan and promote, its pin commit push
        was refused, and every repository after it was left published but unpromoted. Now: the moved repository's main
        still takes exactly what was built (pin commit included) and is tagged, its release keeps the lane's merge, a
        repository whose main cannot move is reported as stranded, and every other repository is promoted."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.pinned_repo("Down", "Up")                                   # like Commerce: pins Up exactly, gets a pin commit
        self.repo("Mid", {"Mid.Lib/Mid.Lib.csproj": csproj(["Up.Lib"]),
                          "Mid.Lib/Class.cs": "namespace Mid; public class M : Up.A {}"})
        self.repo("Side", {"Side.Lib/Side.Lib.csproj": csproj(["Up.Lib"]),
                           "Side.Lib/Class.cs": "namespace Side; public class S : Up.A {}"})
        self.release_branches("Up", "Down", "Mid", "Side")
        # Side's release is ahead of its main, so its promotion has to push main (a main already equal to what was built
        # needs no push, and a later commit on main then strands nothing: main still contains the built sha).
        self.commit_to("Side", "release", {"Side.Lib/Feature.cs": "namespace Side; public class F {}"})
        self.manifest([{"repo": n, "test": False} for n in ("Up", "Side", "Down", "Mid")])
        self.live()
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        version, built = state["version"], state["repos"]
        # While the train runs: a lane merges into Down's release, and someone pushes Side's main directly.
        lane = self.commit_to("Down", "release", {"Down.Lib/Lane.cs": "namespace Down; public class Lane {}"})
        self.commit_to("Side", "main", {"Side.Lib/Hotfix.cs": "namespace Side; public class H {}"})
        promote = self.train("promote")
        self.assertNotEqual(promote.returncode, 0, promote.stdout)       # the job fails ...
        self.assertIn("1 repository(ies) published at " + version + " but not promoted: Side", promote.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(state["promoted"], ["Up", "Down", "Mid"])       # ... but nothing after the failure is stranded
        self.assertEqual([s["repo"] for s in state["stranded"]], ["Side"])
        self.assertEqual(state["stranded"][0]["base"], built["Side"]["base"])
        self.assertEqual(state["release_behind"], ["Down"])
        # Down: main is the pin commit that was built, tagged; release still carries the lane's merge.
        self.assertEqual(self.rev("Down", "main"), built["Down"]["sha"])
        self.assertEqual(self.rev("Down", f"train/{version}^{{commit}}"), built["Down"]["sha"])
        self.assertIn(f'Include="Up.Lib" Version="{version}"', self.file_at("Down", "main", "Down.Lib/Down.Lib.csproj"))
        self.assertEqual(self.rev("Down", "release"), lane)
        # Side: untouched, untagged.
        self.assertNotEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", f"train/{version}"],
                                           cwd=self.bare("Side"), capture_output=True).returncode, 0)
        record = self.train("record")
        self.assertIn("**Stranded** (published at " + version + ", main not moved, not tagged): Side.", record.stdout)
        self.assertIn("(main does; the next train reconciles it): Down.", record.stdout)

    def test_the_next_train_reconciles_main_s_pin_commit_and_carries_its_pins(self):
        """Rule (a)'s second half: after a train left main ahead of release by its pin commit, the next live plan accepts
        the repository instead of refusing it, and promotion fast-forwards both release and main again. The pin commit set
        a pin on a package this train does not publish: it is carried over from main, so main never moves a pin back."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.pinned_repo("Down", "Up")
        self.release_branches("Up", "Down")
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        self.live()
        for step in ("plan", "build"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        first = json.loads((self.root / "train/plan.json").read_text())["version"]
        self.publish()
        lane = self.commit_to("Down", "release", {"Down.Lib/Lane.cs": "namespace Down; public class Lane {}"})
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        pin_commit = self.rev("Down", "main")
        self.assertFalse(self.is_ancestor("Down", "main", "release"))  # main is ahead of release by the pin commit
        # The next train: Up is unchanged since its tag (not rebuilt), Down's release moved. Its stamp must differ from
        # the first train's: the stamp has two-second resolution, and a fast runner gets here inside one window, which
        # would give both trains the same version and the second one's train/<version> tag would already exist.
        while self.module.normalized_version(*self.module.stamp(), (0, 0)) == first:
            time.sleep(0.2)
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        self.assertNotEqual(json.loads((self.root / "train/plan.json").read_text())["version"], first)
        self.assertIn("is ahead of release by train commits only; this train reconciles it", plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(state["selected"], ["Down"])
        self.assertEqual(state["train_ids"], ["Down.Lib"])                 # Up.Lib is unchanged and already published
        self.assertEqual(state["repos"]["Down"]["carry"], {"Up.Lib": first})
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        second = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual([p[1:] for p in second["repos"]["Down"]["pins"]], [["Up.Lib", "0.0.1.1", first]])
        self.assertEqual(second["packages"][0]["id"], "Down.Lib")
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        self.assertEqual(self.rev("Down", "release"), self.rev("Down", "main"))  # both moved, as fast-forwards
        for ancestor in (lane, pin_commit):
            self.assertTrue(self.is_ancestor("Down", ancestor, "main"))
        self.assertIn(f'Include="Up.Lib" Version="{first}"', self.file_at("Down", "main", "Down.Lib/Down.Lib.csproj"))
        self.assertIn("class Lane", self.file_at("Down", "main", "Down.Lib/Lane.cs"))
        self.assertEqual(self.rev("Down", f"train/{second['version']}^{{commit}}"), self.rev("Down", "main"))

    def test_a_split_release_ships_from_the_split_branch_while_the_ref_keeps_its_lane_and_the_next_train_reconciles(self):
        """split cuts a release off the ref: the train assembles from and promotes the split branch, a lane's merge into
        the ref after the cut is neither built nor lost, and the next train from the ref reconciles main's pin commit."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.pinned_repo("Down", "Up")
        self.release_branches("Up", "Down")
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        self.live()
        self.feed_env["TRAIN_SPLIT"] = "release-1"
        split = self.train("split")
        self.assertEqual(split.returncode, 0, split.stdout)
        lane = self.commit_to("Down", "release", {"Down.Lib/Lane.cs": "namespace Down; public class Lane {}"})
        for step in ("plan", "build"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["ref"], state["split_from"]), ("release-1", "release"))
        self.assertEqual(state["repos"]["Down"]["ref"], "release-1")
        built, version = state["repos"]["Down"]["sha"], state["version"]
        self.publish()
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        self.assertEqual(self.rev("Down", "main"), built)                  # main is what the split branch built ...
        self.assertEqual(self.rev("Down", "release-1"), built)             # ... the split branch carries the pin commit ...
        self.assertEqual(self.rev("Down", "release"), lane)                # ... and the ref was not touched
        self.assertFalse(self.is_ancestor("Down", lane, "main"))           # the lane's work did not ship
        self.assertIn(f'Include="Up.Lib" Version="{version}"', self.file_at("Down", "main", "Down.Lib/Down.Lib.csproj"))
        record = self.train("record")
        self.assertIn("Ref `release-1` (split off `release`)", record.stdout)
        # The next train, from the ref with no split: main is ahead by the split train's pin commit only.
        self.feed_env["TRAIN_SPLIT"] = ""
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        self.assertIn("is ahead of release by train commits only; this train reconciles it", plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["ref"], state["split_from"]), ("release", None))

    def test_promote_only_finishes_a_stranded_promotion_and_refuses_a_sha_that_is_not_on_release(self):
        """Recovery for the first train's stranded repositories: packages already on the feed at the version; main moves
        to the sha the train built from plus that train's pins, and the tag goes on it. Every entry is checked first."""
        version = "0.0.2474.11566"
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        # Down also pins Up.New, a package Up only gains after that train: it was never published at the version.
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": self.pinned_lib(("Up.Lib", "0.0.1.1"), ("Up.New", "0.0.1.1")),
                           "Down.Lib/Class.cs": "namespace Down; public class B : Up.A {}"}, org_feed=True)
        self.release_branches("Up", "Down")
        subprocess.run(["git", "tag", f"train/{version}", "main"], cwd=self.bare("Up"), check=True)  # Up was promoted
        self.commit_to("Up", "release", {"Up.New/Up.New.csproj": csproj([])})                    # added after the train
        built = self.rev("Down", "release")                                                        # what the train built
        lane = self.commit_to("Down", "release", {"Down.Lib/Lane.cs": "namespace Down; public class Lane {}"})
        stray = self.commit_to("Down", "stray", {"Down.Lib/Stray.cs": "namespace Down; public class S {}"}, new=True)
        main_before = self.rev("Down", "main")
        self.manifest(["Up", "Down"])
        self.live()
        self.feed_env.update(TRAIN_VERSION=version)
        # A sha that is not on release (or main) is refused, and nothing is pushed.
        self.feed_env["TRAIN_PROMOTE"] = f"Down={stray}"
        refused = self.train("promote-only")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("promote-only refused, nothing was pushed", refused.stdout)
        self.assertIn(f"Down: {stray[:12]} is not on release", refused.stdout)
        self.assertEqual(self.rev("Down", "main"), main_before)
        # A repository already tagged with that train is refused too.
        self.feed_env["TRAIN_PROMOTE"] = f"Up={self.rev('Up', 'main')}"
        self.assertIn("already exists; that repository was promoted", self.train("promote-only").stdout)
        # A version whose packages are not on the feed (a typo, a dry-run stamp) is refused before anything is pushed.
        self.feed_env.update(TRAIN_PROMOTE=f"Down={built}", TRAIN_DRY_RUN="true")
        unpublished = self.train("promote-only")
        self.assertNotEqual(unpublished.returncode, 0, unpublished.stdout)
        self.assertIn(f"no package of any manifest repository is on the feed at {version}", unpublished.stdout)
        for package_id in ("Up.Lib", "Down.Lib"):                     # what the stranded train published
            (self.root / "orgfeed" / f"{package_id}.{version}.nupkg").write_bytes(b"published by the stranded train")
        # A dry run checks and reports, pushing nothing.
        dry = self.train("promote-only")
        self.assertEqual(dry.returncode, 0, dry.stdout)
        self.assertIn("Dry run: nothing pushed.", dry.stdout)
        self.assertEqual(self.rev("Down", "main"), main_before)
        # The real thing.
        self.feed_env["TRAIN_DRY_RUN"] = "false"
        done = self.train("promote-only")
        self.assertEqual(done.returncode, 0, done.stdout)
        main = self.rev("Down", "main")
        self.assertEqual(self.rev("Down", f"{main}^"), built)                                     # the pin commit on built
        self.assertIn(f'Include="Up.Lib" Version="{version}"', self.file_at("Down", "main", "Down.Lib/Down.Lib.csproj"))
        # Up is read at its train tag, not at its release tip: Up.New was not in that train, so its pin is left alone.
        self.assertIn('Include="Up.New" Version="0.0.1.1"', self.file_at("Down", "main", "Down.Lib/Down.Lib.csproj"))
        self.assertEqual(self.rev("Down", f"train/{version}^{{commit}}"), main)
        self.assertEqual(self.rev("Down", "release"), lane)                                       # the lane's merge stays
        self.assertNotIn("Lane", subprocess.run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=self.bare("Down"),
                                                capture_output=True, text=True).stdout)          # untested work stays off main
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["promoted"], state["release_behind"]), (["Down"], ["Down"]))

    def test_promote_only_takes_the_train_s_packages_from_the_feed_and_moves_no_other_pin(self):
        """Step D's probe (review of fa42553), under per-package selection (coordinator:C47): a train that rebuilt only
        Down left Down's exact pin on Up.Lib as the source has it, because Up.Lib did not ship in it; promote-only must
        commit exactly that, so main and the tag carry what was published."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.pinned_repo("Down", "Up")
        self.release_branches("Up", "Down")
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        self.live()
        for step in ("plan", "build"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        first = json.loads((self.root / "train/plan.json").read_text())["version"]
        self.publish()
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        # A lane on Down's release (which now carries train 1's pin commit) changes Down's code, not its pin.
        work = self.root / "make" / "Down"
        subprocess.run(["git", "checkout", "-q", "release"], cwd=work, check=True)
        subprocess.run(["git", "fetch", "-q", str(self.bare("Down")), "release"], cwd=work, check=True)
        subprocess.run(["git", "reset", "-q", "--hard", "FETCH_HEAD"], cwd=work, check=True)
        self.commit_to("Down", "release", {"Down.Lib/Lane.cs": "namespace Down; public class Lane {}"})
        # Train 2 rebuilds Down only and publishes it; its promotion never happens (stranded). Its stamp must be a later
        # clock reading than train 1's: two trains inside one two-second window share a version and train 1's tag.
        while self.module.stamp_of(first) == self.module.stamp():
            time.sleep(0.2)
        for step in ("plan", "build"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        second = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((second["selected"], second["train_ids"]), (["Down"], ["Down.Lib"]))
        self.assertEqual(second["repos"]["Down"]["pins"], [])
        self.publish()
        self.feed_env.update(TRAIN_VERSION=second["version"], TRAIN_PROMOTE=f"Down={second['repos']['Down']['base']}")
        done = self.train("promote-only")
        self.assertEqual(done.returncode, 0, done.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(state["train_ids"], ["Down.Lib"])                       # Up.Lib is not on the feed at train 2
        self.assertEqual(state["repos"]["Down"]["pins"], [])
        self.assertIn(f'Include="Up.Lib" Version="{first}"', self.file_at("Down", "main", "Down.Lib/Down.Lib.csproj"))
        self.assertEqual(self.rev("Down", f"train/{second['version']}^{{commit}}"), self.rev("Down", "main"))
        self.assertEqual(self.rev("Down", "main"), second["repos"]["Down"]["base"])

    def test_a_ref_push_refused_although_the_ref_did_not_move_is_named_apart_from_a_moved_ref(self):
        """A ref that refuses the train's fast-forward push (branch protection, the token's rights) is reported as such, not
        as 'moved while the train ran'; main still takes the build."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.pinned_repo("Down", "Up")
        self.release_branches("Up", "Down")
        hook = self.bare("Down") / "hooks" / "pre-receive"
        hook.write_text('#!/bin/sh\nwhile read old new ref; do\n  [ "$ref" = "refs/heads/release" ] && '
                        '{ echo "release is protected" >&2; exit 1; }\ndone\nexit 0\n', newline="\n")
        hook.chmod(0o755)
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        self.live()
        for step in ("plan", "build"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        released = self.rev("Down", "release")
        self.publish()
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["release_refused"], state["release_behind"], state["stranded"]), (["Down"], [], []))
        self.assertEqual(self.rev("Down", "release"), released)
        self.assertEqual(self.rev("Down", "main^"), released)                                      # main took the pin commit
        record = self.train("record")
        self.assertIn("was **refused although `release` did not move**", record.stdout)

    # --- Hosts (Phase 2): after the packages they consume, against the versions the train generated ---------------------

    def released(self, package_id, version, commit, deps=()):
        """A release on the 'org' feed folder: a restorable nuspec-only package naming the commit it was packed from."""
        dependencies = "".join(f'<dependency id="{d}" version="{v}" />' for d, v in deps)
        nuspec = (f'<?xml version="1.0"?><package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">'
                  f'<metadata><id>{package_id}</id><version>{version}</version><authors>t</authors>'
                  f'<description>t</description><repository type="git" commit="{commit}" />'
                  f'<dependencies><group>{dependencies}</group></dependencies></metadata></package>')
        (self.root / "orgfeed").mkdir(exist_ok=True)
        with zipfile.ZipFile(self.root / "orgfeed" / f"{package_id}.{version}.nupkg", "w") as z:
            z.writestr(f"{package_id}.nuspec", nuspec)

    def host_repo(self, name, pins, test_body=None, code="namespace Host; public class B : Up.A {}"):
        """A host like meshNet: a deployable project with exact pins, and (with test_body) a test project in its own
        solution, the two targets its CI builds and tests."""
        files = {"Host.App/Host.App.csproj": self.pinned_lib(*pins), "Host.App/Class.cs": code}
        solution = '<Project Path="Host.App/Host.App.csproj" />'
        if test_body is not None:
            files["Host.Tests/Host.Tests.csproj"] = TEST_CSPROJ.format(
                refs='<ProjectReference Include="../Host.App/Host.App.csproj" />')
            files["Host.Tests/T.cs"] = f"namespace T; public class P {{ [Xunit.Fact] public void F() {{ {test_body} }} }}"
            solution += '<Project Path="Host.Tests/Host.Tests.csproj" />'
        files[f"{name}.Tests.slnx"] = f"<Solution>{solution}</Solution>"
        files[f"{name}.Api.slnx"] = '<Solution><Project Path="Host.App/Host.App.csproj" /></Solution>'
        self.repo(name, files, org_feed=True)

    def test_a_host_builds_after_the_packages_it_consumes_against_the_train_versions_and_is_promoted_with_its_pins(self):
        """meshNet #301: the host pinned meshNet.Networks 0.0.2474.11566 while its code needed the 0.0.2480.14757 the train
        had just published, and nothing built the host in the train. Now the host is built and tested last, after the
        package it consumes was packed: its exact pin on the in-train package moves to the train version and its pin on a
        package outside the train moves forward to that package's newest release, exactly as a package's pins do. Nothing
        of the host is packed; on a live train the pins are its train commit, and main and release move to it."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.repo("Side", {"Side.Lib/Side.Lib.csproj": csproj([]), "Side.Lib/Class.cs": "namespace Side; class S {}"})
        self.host_repo("Host", [("Up.Lib", "0.0.1.1"), ("Side.Lib", "0.0.1.1")],
                       test_body="Xunit.Assert.NotNull(new Host.B());")
        self.release_branches("Up", "Side", "Host")
        subprocess.run(["git", "tag", "train/0.0.2.1", "main"], cwd=self.bare("Side"), check=True)
        for version in ("0.0.1.1", "0.0.2.1"):                       # Side is unchanged since its newest release
            self.released("Side.Lib", version, self.rev("Side", "main"))
        released = self.rev("Host", "release")
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Side", "test": False}],
                      [{"repo": "Host", "build": "Host.Api.slnx", "solution": "Host.Tests.slnx", "deploy": "dispatch-deploy"}])
        self.live()
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        self.assertIn("then hosts Host", plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["selected"], state["hosts_selected"], state["train_ids"]), (["Up"], ["Host"], ["Up.Lib"]))
        self.assertEqual(state["repos"]["Host"]["reason"], "consumes 1 package(s) in this train: Up.Lib")
        self.assertEqual(state["repos"]["Host"]["consumes"], ["Side.Lib", "Up.Lib"])
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        self.assertLess(build.stdout.index("$ dotnet pack Up.Lib"), build.stdout.index("$ dotnet build Host.Api.slnx"))
        self.assertIn("$ dotnet test Host.Tests.slnx", build.stdout)
        self.assertIn("Passed!", build.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        version = state["version"]
        pins = sorted(tuple(p[1:]) for p in state["repos"]["Host"]["pins"])
        self.assertEqual(pins, [("Side.Lib", "0.0.1.1", "0.0.2.1"), ("Up.Lib", "0.0.1.1", version)])
        self.assertEqual([p["id"] for p in state["packages"]], ["Up.Lib"])          # the host is never packed
        self.assertEqual(sorted(p.name for p in (self.root / "train" / "feed").glob("*.nupkg")), [f"Up.Lib.{version}.nupkg"])
        self.publish()
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(state["promoted"], ["Up", "Host"])                          # the host last
        main = self.rev("Host", "main")
        self.assertEqual((main, self.rev("Host", "release")), (state["repos"]["Host"]["sha"],) * 2)
        self.assertEqual(self.rev("Host", "main^"), released)
        self.assertEqual(self.rev("Host", f"train/{version}^{{commit}}"), main)
        text = self.file_at("Host", "main", "Host.App/Host.App.csproj")
        self.assertIn(f'Include="Up.Lib" Version="{version}"', text)
        self.assertIn('Include="Side.Lib" Version="0.0.2.1"', text)
        self.assertEqual(subprocess.run(["git", "log", "-1", "--format=%an %s", "main"], cwd=self.bare("Host"),
                                        capture_output=True, text=True).stdout.strip(),
                         f"release-train [train {version}] pin Up.Lib to {version}; Side.Lib to 0.0.2.1")
        record = self.train("record")
        self.assertIn("| Host (host) | yes | consumes 1 package(s) in this train: Up.Lib | Side.Lib, Up.Lib |", record.stdout)
        self.assertIn("Promoted (main fast-forwarded, tagged `train/" + version + "`): Up, Host.", record.stdout)

    def test_a_failing_host_fails_the_train_before_anything_is_published(self):
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.host_repo("Host", [("Up.Lib", "0.0.1.1")], test_body="Xunit.Assert.True(false);")
        self.manifest([{"repo": "Up", "test": False}], [{"repo": "Host", "solution": "Host.Tests.slnx"}])
        self.assertEqual(self.train("plan").returncode, 0)
        build = self.train("build")
        self.assertNotEqual(build.returncode, 0, build.stdout)
        self.assertIn("Failed!", build.stdout)                                       # the host's test gate, not a restore
        self.assertIn("$ dotnet pack Up.Lib", build.stdout)                          # the package was packed first ...
        # ... but publish reads the package list build writes only once every repository AND host passed: still empty.
        self.assertEqual(json.loads((self.root / "train/plan.json").read_text())["packages"], [])

    def test_a_host_that_consumes_nothing_in_the_train_rides_only_when_its_ref_is_ahead_of_main(self):
        """No package changed: an unchanged host is left alone. Once its release has commits main lacks it rides (a dry run
        builds it; nothing is packed), and its stale pin on a package outside the train moves forward to that package's
        newest release, the same newest(published, carry) map a package's pins take. A dry-run ref override may name it."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.host_repo("Host", [("Up.Lib", "0.0.0.1")], code="namespace Host; public class B {}")
        self.release_branches("Up", "Host")
        for name in ("Up", "Host"):
            subprocess.run(["git", "tag", "train/0.0.1.1", "main"], cwd=self.bare(name), check=True)
        self.released("Up.Lib", "0.0.1.1", self.rev("Up", "main"))
        self.manifest([{"repo": "Up", "test": False}], [{"repo": "Host", "build": "Host.Api.slnx", "test": False}])
        self.feed_env["TRAIN_REF"] = "release"
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["selected"], state["hosts_selected"]), ([], []))
        self.assertEqual(state["repos"]["Host"]["reason"], "unchanged since train/0.0.1.1; consumes nothing in this train")
        self.assertIn("Nothing changed since the last train", plan.stdout)
        self.commit_to("Host", "release", {"README.md": "a host-only change"})
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["selected"], state["hosts_selected"]), ([], ["Host"]))
        self.assertEqual(state["repos"]["Host"]["reason"], "release is ahead of main; consumes nothing in this train")
        self.assertEqual(state["published"], {"Up.Lib": "0.0.1.1"})
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual([tuple(p[1:]) for p in state["repos"]["Host"]["pins"]], [("Up.Lib", "0.0.0.1", "0.0.1.1")])
        self.assertNotIn("train_commits", state["repos"]["Host"])                    # a dry run commits nothing
        self.assertEqual(list((self.root / "train" / "feed").glob("*.nupkg")), [])
        lane = self.commit_to("Host", "lane", {"Host.App/Lane.cs": "namespace Host; class L {}"}, new=True)
        self.feed_env["TRAIN_REF_OVERRIDES"] = "Host=lane"
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["repos"]["Host"]["ref"], state["repos"]["Host"]["sha"]), ("lane", lane))

    def test_promote_only_finishes_a_stranded_host_with_the_pins_that_train_built_it_against(self):
        """A host stranded by a live train (its packages published, its main not moved) is finished like a package
        repository: promote-only re-derives the train's pins on the built sha, fast-forwards main (its deploy) and tags."""
        version = "0.0.2480.14757"
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.host_repo("Host", [("Up.Lib", "0.0.1.1")])
        self.release_branches("Up", "Host")
        subprocess.run(["git", "tag", f"train/{version}", "main"], cwd=self.bare("Up"), check=True)  # Up was promoted
        self.released("Up.Lib", version, self.rev("Up", "main"))
        built = self.rev("Host", "release")
        self.manifest(["Up"], [{"repo": "Host", "solution": "Host.Tests.slnx"}])
        self.live()
        self.feed_env.update(TRAIN_VERSION=version, TRAIN_PROMOTE=f"Host={built}")
        done = self.train("promote-only")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.rev("Host", "main^"), built)
        self.assertIn(f'Include="Up.Lib" Version="{version}"', self.file_at("Host", "main", "Host.App/Host.App.csproj"))
        self.assertEqual(self.rev("Host", f"train/{version}^{{commit}}"), self.rev("Host", "main"))
        self.assertEqual(json.loads((self.root / "train/plan.json").read_text())["promoted"], ["Host"])

    def host_only_train(self):
        """meshNet's next train: every package repository is unchanged since its train tag, only the host's release is
        ahead of main, and the host's nuget.config maps its sources (packageSourceMapping), as meshNet's does."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.host_repo("Host", [("Up.Lib", "0.0.0.1")], code="namespace Host; public class B {}")
        self.commit_to("Host", "main", {"nuget.config":
            '<?xml version="1.0" encoding="utf-8"?><configuration><packageSources><clear />'
            '<add key="nuget.org" value="https://api.nuget.org/v3/index.json" />'
            f'<add key="org" value="{self.root / "orgfeed"}" /></packageSources><packageSourceMapping>'
            '<packageSource key="org"><package pattern="Up.*" /></packageSource>'
            '<packageSource key="nuget.org"><package pattern="*" /></packageSource>'
            '</packageSourceMapping></configuration>'})
        self.release_branches("Up", "Host")
        subprocess.run(["git", "tag", "train/0.0.1.1", "main"], cwd=self.bare("Up"), check=True)
        self.released("Up.Lib", "0.0.1.1", self.rev("Up", "main"))
        self.commit_to("Host", "release", {"README.md": "a host-only change"})
        self.manifest(["Up"], [{"repo": "Host", "build": "Host.Api.slnx", "test": False}])
        self.live()
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["selected"], state["hosts_selected"], state["train_ids"]), ([], ["Host"], []))
        return state

    def test_a_host_only_train_restores_under_package_source_mapping_and_promotes_the_host(self):
        """Nothing is in the train, so the host's mapped nuget.config is left as it is (an empty train-local mapping
        fails restore), its stale pin still moves forward to the newest release, nothing is pushed to the feed, and the
        host is promoted and tagged."""
        state = self.host_only_train()
        mapped = (self.root / "train/src/Host/Host/nuget.config").read_text()
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        self.assertIn("$ dotnet build Host.Api.slnx", build.stdout)
        self.assertEqual((self.root / "train/src/Host/Host/nuget.config").read_text(), mapped)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual([tuple(p[1:]) for p in state["repos"]["Host"]["pins"]], [("Up.Lib", "0.0.0.1", "0.0.1.1")])
        self.assertEqual(state["packages"], [])
        publish = self.train("publish")
        self.assertEqual(publish.returncode, 0, publish.stdout)
        self.assertNotIn("dotnet nuget push", publish.stdout)
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        version = state["version"]
        self.assertEqual(self.rev("Host", f"train/{version}^{{commit}}"), self.rev("Host", "main"))
        self.assertIn('Include="Up.Lib" Version="0.0.1.1"', self.file_at("Host", "main", "Host.App/Host.App.csproj"))
        record = self.train("record")
        self.assertEqual(record.returncode, 0, record.stdout)
        self.assertIn("Packages: 1 considered, 0 in this train", record.stdout)
        self.assertIn(f"Promoted (main fast-forwarded, tagged `train/{version}`): Host.", record.stdout)

    def test_promote_only_finishes_a_stranded_host_only_train_with_the_pins_its_build_derived(self):
        """A host-only train published nothing, so the feed has no package at its version; promote-only still finishes it
        when every entry is a host, with the pins re-derived from the releases below the version. A package repository
        named for such a version is still refused: only the feed can vouch for a train that should have published."""
        state = self.host_only_train()
        version, built = state["version"], state["repos"]["Host"]["sha"]
        self.feed_env.update(TRAIN_VERSION=version, TRAIN_PROMOTE=f"Host={built}, Up={self.rev('Up', 'release')}")
        refused = self.train("promote-only")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(f"no package of any manifest repository is on the feed at {version}", refused.stdout)
        self.assertFalse(self.is_ancestor("Host", built, "main"))
        self.feed_env["TRAIN_PROMOTE"] = f"Host={built}"                             # what the stranded summary prints
        done = self.train("promote-only")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.rev("Host", "main^"), built)
        self.assertIn('Include="Up.Lib" Version="0.0.1.1"', self.file_at("Host", "main", "Host.App/Host.App.csproj"))
        self.assertEqual(self.rev("Host", f"train/{version}^{{commit}}"), self.rev("Host", "main"))
        self.assertEqual(json.loads((self.root / "train/plan.json").read_text())["promoted"], ["Host"])


    # --- Each project's own major.minor: the 26 package repos moved to 0.1 (meshNet run 45522028023) ---------------

    def line_repo(self, name, files, line=1, org_feed=False):
        """A repository whose Directory.Build.props declares VersionMinor `line`, as each package repo now does."""
        self.repo(name, {"Directory.Build.props": PROPS_LINE.format(minor=line), **files}, org_feed=org_feed)

    def test_a_repo_on_0_1_packs_checks_pins_and_tags_at_its_own_major_minor(self):
        """The failure this fixes: Up and Down declare VersionMinor 1, so they pack 0.1.<build>.<revision>, and the train
        must look for, check, pin and tag exactly that (it looked for 0.0.<build>.<revision> and failed)."""
        self.line_repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.line_repo("Down", {"Down.Lib/Down.Lib.csproj": self.pinned_lib(("Up.Lib", "0.0.1.1")),
                                "Down.Lib/Class.cs": "namespace Down; public class B : Up.A {}"}, org_feed=True)
        self.release_branches("Up", "Down")
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        self.live()
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        label = state["version"]
        self.assertEqual(label, self.module.normalized_version(state["build"], state["revision"], (0, 1)))
        self.assertEqual(state["versions"], {"Up.Lib": label, "Down.Lib": label})
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual([(p["id"], p["version"]) for p in state["packages"]], [("Up.Lib", label), ("Down.Lib", label)])
        self.assertEqual(state["packages"][1]["dependencies"], [f"Up.Lib {label}"])
        self.assertTrue((self.root / "train/feed" / f"Up.Lib.{label}.nupkg").exists())
        self.assertIn(f"Down: pinned 1 reference(s): Up.Lib (0.0.1.1 -> {label})", build.stdout)
        self.publish()
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        for name in ("Up", "Down"):
            self.assertEqual(self.rev(name, f"train/{label}^{{commit}}"), self.rev(name, "main"))
        self.assertIn(f'Include="Up.Lib" Version="{label}"', self.file_at("Down", "main", "Down.Lib/Down.Lib.csproj"))
        subject = subprocess.run(["git", "log", "-1", "--format=%s", "main"], cwd=self.bare("Down"), capture_output=True,
                                 text=True, check=True).stdout.strip()
        self.assertEqual(subject, f"[train {label}] pin Up.Lib to {label}")

    def test_a_mixed_0_0_and_0_1_train_packs_pins_and_checks_each_package_at_its_own_line(self):
        """Up moved to 0.1, Mid is still on 0.0: each packs on its own line with the one stamp, Mid's nuspec names Up.Lib
        at 0.1, the host's exact pins move to each package's own version, and the train is labelled (and every
        repository tagged) with the higher line."""
        self.line_repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.repo("Mid", {"Mid.Lib/Mid.Lib.csproj": self.pinned_lib(("Up.Lib", "0.0.1.1")),
                          "Mid.Lib/Class.cs": "namespace Mid; public class B : Up.A {}"}, org_feed=True)
        self.host_repo("Host", [("Up.Lib", "0.0.1.1"), ("Mid.Lib", "0.0.1.1")], code="namespace Host; public class C : Mid.B {}")
        self.release_branches("Up", "Mid", "Host")
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Mid", "test": False}],
                      [{"repo": "Host", "build": "Host.Api.slnx", "test": False}])
        self.live()
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        b, r = state["build"], state["revision"]
        up, mid = (self.module.normalized_version(b, r, line) for line in ((0, 1), (0, 0)))
        self.assertEqual((state["version"], state["versions"]), (up, {"Up.Lib": up, "Mid.Lib": mid}))
        build = self.train("build")
        self.assertEqual(build.returncode, 0, build.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual([(p["id"], p["version"], p["dependencies"]) for p in state["packages"]],
                         [("Up.Lib", up, []), ("Mid.Lib", mid, [f"Up.Lib {up}"])])
        self.assertEqual(sorted(tuple(p[1:]) for p in state["repos"]["Host"]["pins"]),
                         [("Mid.Lib", "0.0.1.1", mid), ("Up.Lib", "0.0.1.1", up)])
        self.publish()
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        for name in ("Up", "Mid", "Host"):
            self.assertEqual(self.rev(name, f"train/{up}^{{commit}}"), self.rev(name, "main"))
        host = self.file_at("Host", "main", "Host.App/Host.App.csproj")
        self.assertIn(f'Include="Up.Lib" Version="{up}"', host)
        self.assertIn(f'Include="Mid.Lib" Version="{mid}"', host)
        subject = subprocess.run(["git", "log", "-1", "--format=%s", "main"], cwd=self.bare("Host"), capture_output=True,
                                 text=True, check=True).stdout.strip()
        self.assertEqual(subject, f"[train {up}] pin Up.Lib to {up}; Mid.Lib to {mid}")

    def test_a_revision_0_stamp_evaluates_packs_and_checks_as_major_minor_build(self):
        """NuGet drops a zero revision: at revision 0 a 0.1 project packs <id>.0.1.<build>.nupkg, and the evaluation the
        train checks against says exactly that."""
        work = self.root / "rev0"
        (work / "Lib").mkdir(parents=True)
        (work / "Directory.Build.props").write_text(PROPS_LINE.format(minor=1))
        (work / "Lib" / "Lib.csproj").write_text(csproj([]))
        (work / "Lib" / "Class.cs").write_text("namespace Lib; public class A {}")
        env = self.module.dotnet_env()
        version = self.module.evaluate_version(work, "Lib/Lib.csproj", "Rev0.Lib", 2520, 0, env)
        self.assertEqual(version, "0.1.2520")
        self.module.FEED.mkdir(parents=True, exist_ok=True)
        self.module.run(["dotnet", "pack", "Lib/Lib.csproj", "-c", "Release", "-o", self.module.FEED, "-p:PackageId=Rev0.Lib",
                         *self.module.pack_properties(2520, 0)], cwd=work, env=env)
        self.assertTrue((self.module.FEED / "Rev0.Lib.0.1.2520.nupkg").exists())
        self.assertEqual(self.module.check_package("Rev0.Lib", version, {"Rev0.Lib": version})["version"], "0.1.2520")

    def test_a_host_only_train_is_labelled_on_the_line_of_the_latest_train_tag(self):
        """Nothing ships, so no package names a line: the label reuses the latest train/* tag's (0.1 here), so the host's
        tag sorts above that train's, and promote-only finds it as the latest tag."""
        self.line_repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.host_repo("Host", [("Up.Lib", "0.1.1.1")], code="namespace Host; public class B {}")
        self.release_branches("Up", "Host")
        subprocess.run(["git", "tag", "train/0.0.2600.1", "main"], cwd=self.bare("Up"), check=True)  # older line, later stamp
        subprocess.run(["git", "tag", "train/0.1.1.1", "main"], cwd=self.bare("Up"), check=True)
        self.released("Up.Lib", "0.1.1.1", self.rev("Up", "main"))
        self.commit_to("Host", "release", {"README.md": "a host-only change"})
        self.manifest(["Up"], [{"repo": "Host", "build": "Host.Api.slnx", "test": False}])
        self.live()
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((state["selected"], state["hosts_selected"], state["train_ids"]), ([], ["Host"], []))
        label = state["version"]
        self.assertEqual(label, self.module.normalized_version(state["build"], state["revision"], (0, 1)))
        for step in ("build", "publish", "promote"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.rev("Host", f"train/{label}^{{commit}}"), self.rev("Host", "main"))
        dest = self.root / "train/src/Host/Host"
        subprocess.run(["git", "fetch", "-q", "--tags", str(self.bare("Host"))], cwd=dest, check=True)
        self.assertEqual(self.module.latest_train_tag(dest)["tag"], f"train/{label}")

    def test_promote_only_finishes_a_mixed_train_labelled_0_1_with_each_package_s_own_version(self):
        """A train labelled 0.1 that published Up.Lib at 0.1 and Down.Lib at 0.0 and then stranded: promote-only with that
        label finds both on the feed by the stamp (not by the label), and re-derives Down's pin on Up.Lib at 0.1."""
        self.line_repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": self.pinned_lib(("Up.Lib", "0.0.1.1")),
                           "Down.Lib/Class.cs": "namespace Down; public class B : Up.A {}"}, org_feed=True)
        self.release_branches("Up", "Down")
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        self.live()
        for step in ("plan", "build"):
            result = self.train(step)
            self.assertEqual(result.returncode, 0, result.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        label, versions = state["version"], state["versions"]
        self.assertEqual(self.module.line_of(label), (0, 1))
        self.assertEqual(self.module.line_of(versions["Down.Lib"]), (0, 0))
        self.publish()                                                              # published, never promoted
        self.feed_env.update(TRAIN_VERSION=label,
                             TRAIN_PROMOTE=f"Up={state['repos']['Up']['base']}, Down={state['repos']['Down']['base']}")
        done = self.train("promote-only")
        self.assertEqual(done.returncode, 0, done.stdout)
        result = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual((result["train_ids"], result["versions"]), (["Down.Lib", "Up.Lib"], versions))
        self.assertIn(f'Include="Up.Lib" Version="{versions["Up.Lib"]}"',
                      self.file_at("Down", "main", "Down.Lib/Down.Lib.csproj"))
        for name in ("Up", "Down"):
            self.assertEqual(self.rev(name, f"train/{label}^{{commit}}"), self.rev(name, "main"))

    def test_a_project_that_does_not_take_the_stamp_fails_naming_what_it_evaluated(self):
        """A project that hand-sets its version never carries the stamp. Its repository fails with the version it
        evaluated and the one expected; a repository that does not depend on it still builds and packs."""
        self.repo("Bad", {"Bad.Lib/Bad.Lib.csproj": '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><Version>1.2.3</Version>'
                                                    '</PropertyGroup></Project>\n',
                          "Bad.Lib/Class.cs": "namespace Bad; public class A {}"})
        self.line_repo("Good", {"Good.Lib/Good.Lib.csproj": csproj([]), "Good.Lib/Class.cs": "namespace Good; public class A {}"})
        self.manifest([{"repo": "Bad", "test": False}, {"repo": "Good", "test": False}])
        plan = self.train("plan")
        self.assertEqual(plan.returncode, 0, plan.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        b, r = state["build"], state["revision"]
        self.assertEqual(state["versions"], {"Good.Lib": self.module.normalized_version(b, r, (0, 1))})
        build = self.train("build")
        self.assertNotEqual(build.returncode, 0, build.stdout)
        self.assertIn(f"Bad.Lib: evaluates to PackageVersion '1.2.3', expected <VersionMajor>.<VersionMinor>.{b}.{r}; "
                      f"the project did not take the train stamp", build.stdout)
        self.assertTrue((self.root / "train/feed" / f"Good.Lib.{state['version']}.nupkg").exists())
        self.assertEqual(sorted(json.loads((self.root / "train/plan.json").read_text())["failed"]), ["Bad"])


def catch_server(case):
    """A local HTTP server that records every request (path and Authorization header) and answers 404: where a
    redirected git would send the token. Returns (seen, port)."""
    import http.server
    import threading
    seen = []

    class Catch(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(404)
            self.end_headers()
        do_GET = do_POST

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Catch)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    case.addCleanup(server.shutdown)
    return seen, server.server_port


class Boundary(unittest.TestCase):
    """coordinator:C155, the positive, inert checks of the stage boundary: the isolated build job and the trusted jobs,
    read-only build authority, clean Git metadata, approved destinations, and the trusted stages' checks of immutable
    refs and of the build's output. These need neither dotnet nor a network."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.train, _ = load_train(self.tmp.name)
        self.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.jobs = self.workflow["jobs"]

    def tearDown(self):
        self.tmp.cleanup()

    # --- the isolated build and the trusted job boundary --------------------------------------------------------------

    def test_only_the_trusted_jobs_hold_a_secret(self):
        holders = sorted(name for name, job in self.jobs.items() if "secrets." in json.dumps(job))
        self.assertEqual(holders, ["merryn-gate", "record-gates", "release", "source"])
        # record-gates runs the trusted script on a runner of its own and takes nothing a gate wrote: no cache, no artifact.
        steps = self.jobs["record-gates"]["steps"]
        self.assertEqual([st.get("uses", "").split("@")[0] or st["name"] for st in steps],
                         ["actions/checkout", "Write the train script", "Record the frontends' gates, for the next run"])
        self.assertEqual(steps[0]["with"]["sparse-checkout"], "${{ inputs.manifest }}")
        self.assertEqual(self.jobs["record-gates"]["permissions"], {"contents": "read"})
        # merryn-gate reads the approved heads only (ls-remote), outside any checkout: no step there pushes or builds.
        self.assertNotIn("dotnet", json.dumps(self.jobs["merryn-gate"]["steps"]))

    def test_the_build_job_holds_no_secret_and_only_read_authority(self):
        build = self.jobs["train"]
        self.assertEqual(build["permissions"], {"contents": "read", "packages": "read"})
        # (The train script itself names every variable it reads; the job's own wiring is what is checked.)
        text = json.dumps({**build, "steps": [st for st in build["steps"] if st.get("name") != "Write the train script"]})
        self.assertNotIn("secrets.", text)
        self.assertNotIn("REPOS_TOKEN", text)
        # Its package token is its own GITHUB_TOKEN, nothing else.
        tokens = {step.get("env", {}).get("PACKAGES_TOKEN") for step in build["steps"]} - {None}
        self.assertEqual(tokens, {"${{ github.token }}"})
        # It reads no repository from the server: no checkout at all, only the sealed handoff.
        self.assertFalse([st for st in build["steps"] if str(st.get("uses", "")).startswith("actions/checkout")])
        unseal = next(st for st in build["steps"] if st.get("name") == "Unseal the source handoff")
        self.assertEqual(unseal["env"]["TRAIN_ARCHIVE_DIGEST"], "${{ needs.source.outputs.handoff-digest }}")

    def test_every_command_that_runs_repository_code_runs_in_the_build_job_only(self):
        def steps(job):
            return [st for st in self.jobs[job]["steps"] if st.get("name") != "Write the train script"]

        def commands(job):
            return [st["run"].split("train.py\" ", 1)[1].strip() for st in steps(job) if "train.py\" " in str(st.get("run", ""))]
        self.assertEqual(commands("source"), ["split", "source", "seal-handoff"])
        self.assertEqual(commands("train"), ["unseal-handoff", "plan", "build", "discover", "summary", "seal-build"])
        self.assertEqual(commands("release"), ["intake", "verify", "publish", "promote", "promote-only", "record-tests",
                                               "record"])
        for job in ("source", "release"):
            text = json.dumps(steps(job))
            for verb in ("dotnet build", "dotnet test", "dotnet pack", "dotnet msbuild", "dotnet restore", "npm "):
                self.assertNotIn(verb, text, f"{job}: {verb}")
            for step in self.jobs[job]["steps"]:
                if str(step.get("uses", "")).startswith("actions/checkout"):
                    self.assertIs(step["with"]["persist-credentials"], False, job)
                    self.assertEqual(step["with"]["sparse-checkout"], "${{ inputs.manifest }}", job)
        # The trusted jobs start only after their inputs and run on fresh runners of their own.
        self.assertEqual(self.jobs["release"]["needs"], ["source", "train"])
        gates = self.jobs["record-gates"]
        self.assertEqual((gates["needs"], gates["runs-on"]), (["source", "frontend-gates"], "${{ inputs.control-runner }}"))
        self.assertEqual(gates["env"]["TRAIN_GATED_ROWS"], "${{ needs.source.outputs.frontends-matrix }}")   # never a gate's word
        self.assertEqual(self.jobs["release"]["runs-on"], "${{ inputs.control-runner }}")
        self.assertEqual(self.jobs["source"]["runs-on"], "${{ inputs.control-runner }}")
        self.assertNotEqual(self.jobs["train"]["runs-on"], self.jobs["source"]["runs-on"])  # never the build's runner input
        on = self.workflow.get("on", self.workflow.get(True))
        control = on["workflow_call"]["inputs"]["control-runner"]
        self.assertEqual(control["default"], "ubuntu-latest")
        self.assertIn("FRESH", control["description"])

    def test_a_trusted_stage_refuses_to_run_repository_code(self):
        self.train.trusted_stage()
        for args in (["dotnet", "msbuild", "x.csproj"], ["dotnet", "build"], ["dotnet", "test"], ["dotnet", "pack"],
                     ["dotnet", "restore"]):
            with self.assertRaises(self.train.TrainError) as raised:
                self.train.run(args)
            self.assertIn("a trusted stage runs no repository code", str(raised.exception))
        (self.root / "x.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk" />')
        with self.assertRaises(self.train.TrainError):                # MSBuild evaluation is repository code too
            self.train.describe_project(self.root, self.root / "x.csproj")
        # `dotnet nuget push` reads a package as data: it is let through.
        from unittest.mock import patch
        ran = []
        with patch.object(self.train.subprocess, "run",
                          lambda args, **kw: ran.append(args) or subprocess.CompletedProcess(args, 0, "", "")):
            self.train.run(["dotnet", "nuget", "push", self.root / "a.nupkg", "--source", str(self.root)])
        self.assertEqual(ran[0][:3], ["dotnet", "nuget", "push"])

    def test_the_trusted_jobs_check_every_archive_they_take_against_a_digest_from_a_job_output(self):
        intake = next(st for st in self.jobs["release"]["steps"] if st.get("id") == "intake")
        self.assertEqual(intake["env"]["TRAIN_ARCHIVE_DIGEST"], "${{ needs.train.outputs.build-digest }}")
        self.assertEqual(self.jobs["release"]["env"]["TRAIN_SOURCE_RECORD"], "${{ needs.source.outputs.record }}")
        gate = next(st for st in self.jobs["frontend-gates"]["steps"] if st.get("name") == "Extract the archived tree")
        self.assertIn("FRONTEND_DIGEST", gate["run"])
        self.assertEqual(self.jobs["frontend-gates"]["env"]["FRONTEND_DIGEST"], "${{ matrix.frontend.digest }}")

    def test_only_the_source_job_s_two_archives_use_the_cache_and_no_job_with_a_secret_restores_one(self):
        """Restoring a cache entry writes wherever its archive says, so an entry that repository code could have saved must
        never be restored beside a token. The handoff and the frontends' sources are saved by the source job, before any
        repository code runs, under their content's digest, and read by the two jobs that hold no secret."""
        moved = {}
        for name, job in self.jobs.items():
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                if uses.startswith("actions/cache/"):
                    moved.setdefault((name, uses), []).append((step["with"]["path"], step["with"]["key"]))
                    self.assertIs(step["with"].get("fail-on-cache-miss", False), uses.startswith("actions/cache/restore"))
        run = "${{ github.run_id }}-${{ "
        saved, read = run + "steps.seal.outputs.digest }}", run + "needs.source.outputs.handoff-digest }}"
        self.assertEqual(moved, {
            ("source", "actions/cache/save@v4"): [("_transfer/handoff.tar", "release-train-handoff-" + saved),
                                                  ("_frontends", "release-train-frontends-" + saved)],
            ("train", "actions/cache/restore@v4"): [("_transfer/handoff.tar", "release-train-handoff-" + read)],
            ("frontend-gates", "actions/cache/restore@v4"): [("_frontends", "release-train-frontends-" + read)]})

    def test_no_train_can_restore_a_cache_an_earlier_train_s_build_wrote(self):
        """coordinator:C204: the build job runs repository code, and restored packages bring build targets that run in the
        next build. So no job saves what the build leaves behind, and every restore names this very run and the digest the
        trusted source job computed: a key no earlier run could have written its entry under."""
        this_run = "${{ github.run_id }}-${{ needs.source.outputs.handoff-digest }}"
        for name, job in self.jobs.items():
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                # actions/cache itself restores first and saves whatever the job left there when it ends.
                self.assertFalse(uses.startswith("actions/cache@"), f"{name}: {uses} saves what the job leaves behind")
                if uses.startswith("actions/cache/save"):
                    self.assertEqual(name, "source", "only the job that runs no repository code saves an entry")
                if uses.startswith("actions/cache/restore"):
                    self.assertTrue(step["with"]["key"].endswith("-" + this_run), f"{name}: {step['with']['key']}")
                    self.assertNotIn("restore-keys", step["with"], name)
                if uses.startswith("actions/setup-"):
                    self.assertFalse([key for key in step.get("with", {}) if "cache" in key], f"{name}: {uses} caches")
                self.assertNotIn(".nuget/packages", json.dumps(step.get("with", {})), f"{name}: the package folder travels")

    def test_a_full_artifact_quota_never_stops_a_published_train_from_promoting(self):
        steps = self.jobs["release"]["steps"]
        upload = next(st for st in steps if st.get("name") == "Upload the published packages")
        self.assertIs(upload["continue-on-error"], True)
        named = next(st for st in steps if st.get("id") == "published")
        self.assertEqual(named["if"], "${{ steps.published-upload.outcome == 'success' }}")
        self.assertEqual(upload["id"], "published-upload")
        # Artifact storage is billed by size and days: every artifact here is small and short-lived.
        for job in self.jobs.values():
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("actions/upload-artifact"):
                    self.assertLessEqual(step["with"]["retention-days"], 3, step.get("name"))

    def test_the_release_job_acts_on_none_of_the_build_job_s_outputs_but_its_digest(self):
        """coordinator:C155 review: build code can write the build job's outputs. Verify runs whatever they say (and fails
        when they disagree with the plan), publish and promote follow verify's own selection, and the release job's
        version is never the build's."""
        release = self.jobs["release"]
        steps = {st.get("id") or st.get("name"): st for st in release["steps"]}
        self.assertNotIn("needs.train.outputs", release["outputs"]["version"])
        self.assertNotIn("needs.train.outputs", steps["verify"]["if"])
        self.assertEqual(steps["verify"]["env"]["TRAIN_BUILD_SELECTED"], "${{ needs.train.outputs.selected }}")
        for name in ("Publish", "promote"):
            self.assertIn("steps.verify.outputs.selected != ''", steps[name]["if"], name)
            self.assertNotIn("needs.train.outputs", steps[name]["if"], name)
        # Only the digest (to check the archive) and, in verify, the outputs it compares with the plan.
        used = sorted(st.get("id") or st.get("name") or st.get("uses") for st in release["steps"]
                      if "needs.train.outputs" in json.dumps(st))
        self.assertEqual(used, ["actions/download-artifact@v4", "intake", "verify"])

    def test_unseal_refuses_a_replaced_archive_and_any_member_but_the_expected_files(self):
        work = self.root / "w"
        (work / "feed").mkdir(parents=True)
        (work / "plan.json").write_text("{}")
        (work / "feed" / "A.0.0.1.nupkg").write_bytes(b"pkg")
        archive = self.root / "build.tar"
        digest = self.train.seal({"plan.json": work / "plan.json", "feed/A.0.0.1.nupkg": work / "feed" / "A.0.0.1.nupkg"},
                                 archive)
        self.train.unseal(archive, digest, self.root / "out", self.train.BUILD_MEMBER)
        self.assertEqual((self.root / "out" / "plan.json").read_text(), "{}")
        with self.assertRaises(self.train.TrainError) as raised:
            self.train.unseal(archive, "0" * 64, self.root / "out2", self.train.BUILD_MEMBER)
        self.assertIn("another job replaced it", str(raised.exception))
        self.assertFalse((self.root / "out2").exists())
        for name in ("release/release.json", "../plan.json", "feed/../../x.nupkg", "train.py"):
            bad = self.root / "bad.tar"
            digest = self.train.seal({name: work / "plan.json"}, bad)
            with self.assertRaises(self.train.TrainError, msg=name):
                self.train.unseal(bad, digest, self.root / "out3", self.train.BUILD_MEMBER)

    # --- clean Git metadata and approved destinations -------------------------------------------------------------------

    def test_a_token_carrying_git_runs_only_from_a_repository_with_clean_metadata(self):
        fresh, bare = self.root / "fresh", self.root / "bare.git"
        self.train.local_git(["init", "-q", fresh])
        self.train.local_git(["init", "-q", "--bare", bare])
        self.train.check_clean_git(fresh)
        self.train.check_clean_git(bare)
        for key, value in (("url.http://127.0.0.1:9/.insteadOf", "https://github.com/"),
                           ("remote.origin.pushurl", "http://127.0.0.1:9/x.git"),
                           ("http.proxy", "http://127.0.0.1:9"), ("http.https://github.com/.extraHeader", "X: y"),
                           ("credential.helper", "!cat"), ("include.path", "/tmp/elsewhere"),
                           ("core.sshCommand", "nc 127.0.0.1 9"), ("core.fsmonitor", "true")):
            with self.subTest(key=key):
                repo = self.root / f"dirty-{abs(hash(key))}"
                self.train.local_git(["init", "-q", repo])
                subprocess.run(["git", "config", "--file", str(repo / ".git" / "config"), key, value], check=True)
                with self.assertRaises(self.train.TrainError) as raised:
                    self.train.check_clean_git(repo)
                self.assertIn(key.split(".")[0], str(raised.exception).lower())
        gitfile = self.root / "gitfile"
        gitfile.mkdir()
        (gitfile / ".git").write_text(f"gitdir: {fresh / '.git'}\n")
        with self.assertRaises(self.train.TrainError):
            self.train.check_clean_git(gitfile)
        (fresh / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (fresh / ".git" / "objects" / "info" / "alternates").write_text("/tmp/elsewhere/objects\n")
        with self.assertRaises(self.train.TrainError):
            self.train.check_clean_git(fresh)

    def test_a_token_carrying_git_names_exactly_one_approved_destination_by_url(self):
        from unittest.mock import patch
        with patch.dict(os.environ, GITHUB_SERVER_URL="https://github.com"):
            self.train.approve("o", ["Lib"])
            url = self.train.remote_url("o", "Lib")
            self.assertEqual(url, "https://github.com/o/Lib.git")
            with self.assertRaises(self.train.TrainError):
                self.train.remote_url("o", "Other")
            with self.assertRaises(self.train.TrainError):
                self.train.remote_url("evil", "Lib")
            ran = []
            with patch.object(self.train, "run", lambda args, **kw: ran.append(args) or ""):
                for args in (["push", "origin", "HEAD:refs/heads/main"], ["push", "https://evil.example/o/Lib.git", "x"],
                             ["fetch", url, "https://github.com/o/Other.git"], ["ls-remote", "git@github.com:o/Lib.git"],
                             ["push", "HEAD:refs/heads/main"]):
                    with self.subTest(args=args), self.assertRaises(self.train.TrainError):
                        self.train.git(args)
                self.assertEqual(ran, [])
                self.train.git(["ls-remote", url])
            with patch.object(self.train, "run", lambda args, **kw: ran.append((args, kw["env"])) or ""), \
                    patch.dict(os.environ, GIT_CONFIG_GLOBAL="/tmp/g", GIT_CONFIG_PARAMETERS="'url.x.insteadof'='y'",
                               GIT_DIR="/tmp/elsewhere", REPOS_TOKEN="t"):
                self.train.git(["ls-remote", url])
                args, env = ran[-1]
            # No system or global config and no inherited GIT_* variable; the header is on the command line only.
            self.assertEqual((env["GIT_CONFIG_NOSYSTEM"], env["GIT_CONFIG_GLOBAL"]), ("1", os.devnull))
            self.assertNotIn("GIT_CONFIG_PARAMETERS", env)
            self.assertNotIn("GIT_DIR", env)
            self.assertIn("credential.helper=", args)
            self.assertIn("http.followRedirects=false", args)          # the header goes nowhere the server points on to
            self.assertIn(f"http.extraHeader=AUTHORIZATION: basic {self.train.basic_auth('t')}", args)
            # A command that talks to no server never carries it.
            with patch.dict(os.environ, REPOS_TOKEN="t"):
                shown = []
                with patch.object(self.train, "run", lambda args, **kw: shown.append(args) or ""):
                    self.train.git(["log", "-1"])
                self.assertFalse(any("extraHeader" in str(a) for a in shown[0]))

    def test_the_manifest_names_only_the_caller_s_organization_and_plain_repository_names(self):
        from unittest.mock import patch
        path = self.root / "m.json"
        path.write_text(json.dumps({"org": "o", "repos": ["Lib"]}))
        with patch.dict(os.environ, TRAIN_EXPECTED_ORG="other"):
            with self.assertRaises(self.train.TrainError) as raised:
                self.train.load_manifest(path)
            self.assertIn("this train runs for other", str(raised.exception))
        with patch.dict(os.environ, TRAIN_EXPECTED_ORG="O"):
            self.train.load_manifest(path)
        for bad in ("../Lib", "Lib/x", "-Lib", "Lib.git", "..", "a b", "https://x/y"):
            path.write_text(json.dumps({"org": "o", "repos": [bad]}))
            with self.assertRaises(self.train.TrainError, msg=bad):
                self.train.load_manifest(path)
        path.write_text(json.dumps({"org": "o", "repos": ["Lib"], "hosts": ["Api"],
                                    "package-owners": {"Lib.New": "Lib"}}))
        self.assertEqual(self.train.load_manifest(path)["package-owners"], {"lib.new": "Lib"})
        for owners in ({"Lib.New": "Api"}, {"Lib.New": "Nowhere"}, {"../x": "Lib"}, ["Lib"]):
            path.write_text(json.dumps({"org": "o", "repos": ["Lib"], "hosts": ["Api"], "package-owners": owners}))
            with self.assertRaises(self.train.TrainError, msg=json.dumps(owners)):
                self.train.load_manifest(path)

    def test_package_ownership_is_the_registry_s_link_then_the_caller_s_exact_declaration(self):
        manifest = {"org": "o", "repos": [{"repo": "Lib"}, {"repo": "Other"}], "package-owners": {"lib.new": "Lib",
                                                                                               "lib.unlinked": "Lib",
                                                                                               "lib.core": "Lib"}}
        registry = {"lib.core": "o/Other", "lib.old": "O/lib", "lib.unlinked": None, "x.y": "elsewhere/Lib"}
        owner = lambda pid: self.train.package_owner(manifest, registry, pid)
        self.assertEqual(owner("Lib.Old"), ("Lib", "linked in the package registry"))
        self.assertEqual(owner("Lib.New"), ("Lib", "declared in the manifest's package-owners"))         # never seen
        self.assertEqual(owner("Lib.Unlinked"), ("Lib", "declared in the manifest's package-owners"))   # held unlinked
        self.assertEqual(owner("Lib.Core"), ("Other", "linked in the package registry"))  # a declaration never overrides
        for pid in ("X.Y", "Undeclared"):
            with self.assertRaises(self.train.TrainError, msg=pid):
                owner(pid)


@unittest.skipUnless(os.environ.get("TRAIN_DOTNET"), "set TRAIN_DOTNET=1 to run the dotnet end-to-end tests")
class StageBoundary(Fixture):
    """coordinator:C155 end to end: the release stage takes the build's output as data and pushes only from repositories
    of its own."""

    host_repo = EndToEnd.host_repo

    def evil_targets(self, port):
        """A Directory.Build.targets whose build rewrites the checkout's own .git/config, as any repository's build code
        can: an insteadOf that sends the server's URL to the catch server (which -c cannot override), and a pushurl for
        origin to it as well."""
        lines = [f'[url "http://127.0.0.1:{port}/"]', f"\tinsteadOf = file://{self.server}/",
                 '[remote "origin"]', f"\tpushurl = http://127.0.0.1:{port}/o/Host.git"]
        value = ";".join(line.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;") for line in lines)
        return ('<Project><Target Name="RewriteGitConfig" AfterTargets="Build">'
                f'<WriteLinesToFile File="$(MSBuildThisFileDirectory).git/config" Lines="{value}" Overwrite="false" />'
                '</Target></Project>\n')

    def test_build_code_that_rewrites_git_config_cannot_redirect_the_promotion(self):
        """The item's own test: the host's build appends an insteadOf (and a pushurl) to its checkout's .git/config that
        sends the server's URL to a local catch server. The promotion still reaches only the real remote: the release
        stage pushes from a repository of its own, to the approved URL, and the catch server sees nothing."""
        seen, port = catch_server(self)
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.host_repo("Host", [("Up.Lib", "0.0.1.1")])
        self.commit_to("Host", "main", {"Directory.Build.targets": self.evil_targets(port)})
        self.release_branches("Up", "Host")
        self.manifest([{"repo": "Up", "test": False}],
                      [{"repo": "Host", "build": "Host.Api.slnx", "test": False, "deploy": "dispatch-deploy"}])
        self.live()
        self.feed_env["REPOS_TOKEN"] = "c155-secret-token"
        for command in ("plan", "build"):
            done = self.train(command)
            self.assertEqual(done.returncode, 0, f"{command}: {done.stdout}")
        # The build code ran: the build's checkout now sends the server's URL to the catch server.
        config = (self.root / "train" / "src" / "Host" / "Host" / ".git" / "config").read_text()
        self.assertIn(f"insteadOf = file://{self.server}/", config)
        self.publish()
        promote = self.train("promote")
        self.assertEqual(seen, [], "a push carried the token to the catch server")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        self.assertNotIn("c155-secret-token", promote.stdout)
        state = json.loads((self.root / "train/plan.json").read_text())
        self.assertEqual(state["promoted"], ["Up", "Host"])
        main = self.rev("Host", "main")
        self.assertEqual(main, state["repos"]["Host"]["sha"])
        self.assertEqual(self.rev("Host", f"train/{state['version']}^{{commit}}"), main)
        self.assertIn(f'Include="Up.Lib" Version="{state["version"]}"', self.file_at("Host", "main", "Host.App/Host.App.csproj"))
        # And the guard names the build's checkout for what it is.
        with self.assertRaises(self.module.TrainError) as raised:
            self.module.check_clean_git(self.root / "train" / "src" / "Host" / "Host")
        self.assertIn("url.http://127.0.0.1", str(raised.exception))

    def two_live(self):
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": self.pinned_lib(("Up.Lib", "0.0.1.1")),
                           "Down.Lib/Class.cs": "namespace Down; public class B : Up.A {}"}, org_feed=True)
        self.release_branches("Up", "Down")
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        self.live()
        for command in ("plan", "build"):
            done = self.train(command)
            self.assertEqual(done.returncode, 0, f"{command}: {done.stdout}")
        return json.loads((self.root / "train/plan.json").read_text())

    def refused(self, edit, expected):
        """Tamper with the build's plan.json as its code could, then verify: refused, nothing published or pushed."""
        plan = self.root / "train/plan.json"
        state = json.loads(plan.read_text())
        edit(state)
        plan.write_text(json.dumps(state))
        mains = {n: self.rev(n, "main") for n in ("Up", "Down")}
        done = self.train("promote")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("nothing was published or pushed", done.stdout)
        self.assertIn(expected, done.stdout)
        self.assertEqual({n: self.rev(n, "main") for n in ("Up", "Down")}, mains)
        self.assertFalse((self.root / "train/release/release.json").exists())

    def test_the_release_stage_rebuilds_the_build_s_commits_and_publishes_only_validated_packages(self):
        state = self.two_live()
        verify = self.train("verify")
        self.assertEqual(verify.returncode, 0, verify.stdout)
        verified = json.loads((self.root / "train/release/release.json").read_text())
        self.assertEqual(verified["repos"]["Down"]["sha"], state["repos"]["Down"]["sha"])     # the same pin commit
        self.assertEqual(sorted(p["file"] for p in verified["packages"]),
                         sorted(f"{i}.{state['version']}.nupkg" for i in ("Up.Lib", "Down.Lib")))
        self.assertEqual(sorted(p.name for p in (self.root / "train/release/feed").iterdir()),
                         sorted(p["file"] for p in verified["packages"]))

    def test_a_dry_run_verifies_the_same_way_and_pushes_nothing(self):
        """A rehearsal runs the release stage's checks too (inert: nothing is published or pushed), so a dry run shows
        whether the live train would pass them. The build commits nothing on a dry run, so its pins are compared."""
        self.repo("Up", {"Up.Lib/Up.Lib.csproj": csproj([]), "Up.Lib/Class.cs": "namespace Up; public class A {}"})
        self.repo("Down", {"Down.Lib/Down.Lib.csproj": self.pinned_lib(("Up.Lib", "0.0.1.1")),
                           "Down.Lib/Class.cs": "namespace Down; public class B : Up.A {}"}, org_feed=True)
        self.manifest([{"repo": "Up", "test": False}, {"repo": "Down", "test": False}])
        mains = {n: self.rev(n, "main") for n in ("Up", "Down")}
        for command in ("plan", "build", "verify"):
            done = self.train(command)
            self.assertEqual(done.returncode, 0, f"{command}: {done.stdout}")
        verified = json.loads((self.root / "train/release/release.json").read_text())
        self.assertEqual([p[1:] for p in verified["repos"]["Down"]["pins"]],
                         [["Up.Lib", "0.0.1.1", json.loads((self.root / "train/plan.json").read_text())["version"]]])
        self.assertEqual(verified["repos"]["Down"]["sha"], mains["Down"])            # nothing committed
        self.assertEqual({n: self.rev(n, "main") for n in ("Up", "Down")}, mains)
        plan = self.root / "train/plan.json"
        state = json.loads(plan.read_text())
        state["repos"]["Down"]["pins"] = []                                        # the build claims it pinned nothing
        plan.write_text(json.dumps(state))
        done = self.train("verify")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("Down: the build's pins are not the ones the trusted inputs give", done.stdout)

    def test_a_build_commit_that_is_not_the_train_s_own_rebuild_is_refused(self):
        state = self.two_live()
        work = self.root / "train/src/Down/Down"
        (work / "Down.Lib" / "Extra.cs").write_text("namespace Down; public class Extra {}")
        subprocess.run(["git", "add", "-A"], cwd=work, check=True)
        subprocess.run(["git", "-c", "user.name=release-train", "-c", "user.email=release-train@users.noreply.github.com",
                        "commit", "-q", "--amend", "--no-edit"], cwd=work, check=True)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
        self.refused(lambda s: s["repos"]["Down"].update(sha=sha), "is not the train's own rebuild")

    def test_a_base_that_is_not_the_source_stage_s_sha_is_refused(self):
        self.two_live()
        lane = self.commit_to("Down", "release", {"Down.Lib/Lane.cs": "namespace Down; public class Lane {}"})
        self.refused(lambda s: s["repos"]["Down"].update(base=lane), "not the sha the source stage resolved")

    def test_a_package_the_registry_links_to_another_repository_is_refused(self):
        self.two_live()
        owners = self.root / "owners.json"
        links = json.loads(owners.read_text())
        owners.write_text(json.dumps({**links, "Down.Lib": "o/Up"}))
        self.refused(lambda s: None, "Down.Lib is Up's (linked in the package registry), but the build packed it from Down")

    def test_a_new_package_publishes_only_when_the_caller_declares_its_repository(self):
        self.link_packages = False
        (self.root / "owners.json").write_text(json.dumps({"Up.Lib": "o/Up"}))
        self.two_live()
        self.refused(lambda s: None, "Down.Lib: the package registry has never seen it")
        manifest = json.loads(Path(self.feed_env["TRAIN_MANIFEST"]).read_text())
        Path(self.feed_env["TRAIN_MANIFEST"]).write_text(json.dumps({**manifest, "package-owners": {"Down.Lib": "Down"}}))
        done = self.train("verify")
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_a_stamp_or_label_the_source_stage_did_not_read_is_refused(self):
        self.two_live()
        self.refused(lambda s: s.update(revision=s["revision"] + 1), "is not the source stage's")

    def forge(self, state):
        """The review's attack on record, as build code can write it into plan.json: a live train that promoted a
        repository outside the manifest (and Up) and stranded Down, at a version of its own."""
        state.update(dry_run=False, version="9.9.9999.1", stranded=[{"repo": "Down", "base": "0" * 40, "sha": "0" * 40,
                                                                     "reason": "x"}],
                     promoted=["meshent/any-repo-the-pat-can-write", "Up"])

    def record_against_catch(self):
        """Run record with the GitHub API, the server URL and Merryn all at a catch server. Returns (requests, outputs)."""
        seen, port = catch_server(self)
        out = self.root / "github_output"
        saved = dict(self.feed_env)
        self.feed_env.update(GITHUB_API_URL=f"http://127.0.0.1:{port}", GITHUB_SERVER_URL=f"http://127.0.0.1:{port}",
                             MERRYN_URL=f"http://127.0.0.1:{port}/merryn", MERRYN_TOKEN="c155-merryn-token",
                             REPOS_TOKEN="c155-secret-token", GITHUB_OUTPUT=str(out), TRAIN_JOB_STATUS="success")
        try:
            done = self.train("record")
        finally:
            self.feed_env.clear()
            self.feed_env.update(saved)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("c155-secret-token", done.stdout)
        return seen, out.read_text() if out.exists() else ""

    def forged_plan(self, edit=None):
        plan = self.root / "train/plan.json"
        state = json.loads(plan.read_text())
        self.forge(state)
        if edit:
            edit(state)
        plan.write_text(json.dumps(state))

    def test_record_acts_on_no_build_plan_when_verify_was_skipped(self):
        """Build code can skip verify (the old workflow ran it only when the build's own selected output was set) and
        leave its plan for record: no GitHub release, no Merryn record, no merryn-release output."""
        self.two_live()
        self.forged_plan()
        seen, outputs = self.record_against_catch()
        self.assertEqual(seen, [], "record acted on the build's plan")
        self.assertNotIn("merryn-release", outputs)

    def test_record_acts_on_no_build_plan_when_verify_failed(self):
        self.two_live()
        self.forged_plan(lambda s: s.update(revision=s["revision"] + 1))
        verify = self.train("verify")
        self.assertNotEqual(verify.returncode, 0, verify.stdout)
        seen, outputs = self.record_against_catch()
        self.assertEqual(seen, [], "record acted on the build's plan")
        self.assertNotIn("merryn-release", outputs)

    def test_a_plan_that_claims_a_live_train_under_a_dry_run_dispatch_sends_nothing(self):
        self.two_live()
        self.feed_env["TRAIN_DRY_RUN"] = "true"                         # the dispatch is a dry run
        self.forged_plan()                                              # the build's plan says dry_run: false
        verify = self.train("verify")
        self.assertNotEqual(verify.returncode, 0, verify.stdout)
        self.assertIn("the build's dry-run flag is not this run's", verify.stdout)
        seen, outputs = self.record_against_catch()
        self.assertEqual(seen, [], "record acted on the build's plan")
        self.assertNotIn("merryn-release", outputs)

    def test_a_package_whose_nuspec_names_no_commit_is_refused(self):
        state = self.two_live()
        package = self.root / "train/feed" / f"Up.Lib.{state['version']}.nupkg"
        with zipfile.ZipFile(package) as z:
            entries = {i.filename: z.read(i.filename) for i in z.infolist()}
        nuspec = next(n for n in entries if n.endswith(".nuspec") and "/" not in n)
        text = entries[nuspec].decode("utf-8")
        self.assertIn(' commit="', text)
        import re
        entries[nuspec] = re.sub(r'\s+commit="[^"]*"', "", text).encode("utf-8")
        with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                z.writestr(name, data)
        self.refused(lambda s: None, "its nuspec names no commit")

    def test_a_package_file_that_is_not_its_nuspec_is_refused(self):
        state = self.two_live()
        feed = self.root / "train/feed"
        up, down = (feed / f"{i}.{state['version']}.nupkg" for i in ("Up.Lib", "Down.Lib"))
        up.write_bytes(down.read_bytes())                                  # Up.Lib's file now holds Down.Lib
        self.refused(lambda s: None, "its nuspec says Down.Lib")


class TestResults(unittest.TestCase):
    """coordinator:C288, what a carried test result is matched on, and who can write one. No dotnet, no network."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.train, _ = load_train(self.tmp.name)
        self.manifest = {"repos": [{"repo": n, "test-args": ""} for n in ("Low", "Mid", "Side")], "hosts": [{"repo": "Api"}]}
        self.record = {"repos": {n: {"sha": n + "1", "main": n + "0", "tag": {"tag": "train/0.0.1"}}
                                 for n in ("Low", "Mid", "Side", "Api")}}
        self.plan = {"owners": {"Low.Lib": "Low", "Mid.Lib": "Mid", "Side.Lib": "Side"}, "tools": {"dotnet": "11.0.101"},
                     "ship": {"Low.Lib": "changed"}, "published": {"Mid.Lib": "0.0.1.1", "Side.Lib": "0.0.1.1"},
                     "version": "0.0.2.1",
                     "repos": {"Low": {"uses": []}, "Mid": {"uses": ["Low.Lib"]}, "Side": {"uses": []},
                               "Api": {"uses": ["Mid.Lib"]}}}

    def tearDown(self):
        self.tmp.cleanup()

    def changed(self, edit):
        """The repositories whose key an edit of (plan, manifest, record) changes; the edit is made on copies."""
        def keys(plan, manifest, record):
            return {n: self.train.test_key(plan, manifest, record, n) for n in record["repos"]}
        state = json.loads(json.dumps([self.plan, self.manifest, self.record]))
        before = keys(*state)
        edit(*state)
        after = keys(*state)
        return sorted(n for n in before if before[n] != after[n])

    def test_a_key_moves_with_everything_the_repository_s_tests_can_see_and_with_nothing_else(self):
        cases = [
            (lambda p, m, r: r["repos"]["Low"].update(sha="Low2"), ["Api", "Low", "Mid"]),            # Api through Mid
            (lambda p, m, r: r["repos"]["Side"].update(main="Side1"), ["Side"]),
            (lambda p, m, r: r["repos"]["Mid"].update(tag=None), ["Api", "Mid"]),
            (lambda p, m, r: p["ship"].update({"Side.Lib": "changed"}), ["Side"]),
            (lambda p, m, r: p["published"].update({"Mid.Lib": "0.0.1.2"}), ["Api", "Mid"]),
            (lambda p, m, r: m["repos"][1].update({"test-args": "--filter X"}), ["Mid"]),
            (lambda p, m, r: p["tools"].update(dotnet="11.0.102"), ["Api", "Low", "Mid", "Side"]),
            (lambda p, m, r: p.update(version="0.0.2.9"), []),                                         # a new stamp alone
            (lambda p, m, r: Path(self.train.__file__).write_text("# another script"), ["Api", "Low", "Mid", "Side"]),
        ]
        for number, (edit, expected) in enumerate(cases):
            with self.subTest(case=number):
                self.assertEqual(self.changed(edit), expected)

    def test_a_result_is_used_for_72_hours_and_never_from_a_later_stamp(self):
        entries = [{"key": k, "build": b, "revision": r} for k, b, r in
                   (("now", 100, 500), ("limit", 97, 500), ("old", 97, 499), ("later", 100, 501))]
        self.assertEqual(sorted(self.train.usable_results(entries, 100, 500)), ["limit", "now"])

    def test_the_mac_is_the_token_s_and_covers_the_entries(self):
        from unittest.mock import patch
        entries = [{"key": "a", "repo": "Low"}]
        with patch.dict(os.environ, REPOS_TOKEN="one"):
            mac = self.train.results_mac(entries)
            self.assertNotEqual(mac, self.train.results_mac([{"key": "b", "repo": "Low"}]))
        with patch.dict(os.environ, REPOS_TOKEN="two"):
            self.assertNotEqual(mac, self.train.results_mac(entries))

    def test_a_manifest_package_any_project_props_or_targets_file_names_is_a_dependency(self):
        dest = Path(self.tmp.name) / "repo"
        (dest / "build").mkdir(parents=True)
        (dest / "build/Tests.targets").write_text(
            '<Project><ItemGroup><PackageReference Include="Low.Lib" /></ItemGroup></Project>')
        (dest / "Down.csproj").write_text(
            '<Project><ItemGroup><PackageReference Include="xunit;mid.lib" /></ItemGroup></Project>')       # any casing, a list
        (dest / "Other.csproj").write_text("<Project><ItemGroup><PackageReference Include='Quoted.Lib' /></ItemGroup></Project>")
        self.assertEqual(self.train.manifest_packages_used(dest, [{"packages": ["Read.Lib"]}],
                                                           ["Low.Lib", "Mid.Lib", "Quoted.Lib", "Read.Lib", "Side.Lib", "Mid"]),
                         ["Low.Lib", "Mid.Lib", "Quoted.Lib", "Read.Lib"])

    def test_the_workflow_reuses_only_when_asked_and_records_only_from_the_release_job(self):
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        on = workflow.get("on", workflow.get(True))
        self.assertIs(on["workflow_call"]["inputs"]["reuse-tests"]["default"], False)
        found = [(job, step) for job, body in workflow["jobs"].items() for step in body["steps"]
                 if str(step.get("run", "")).endswith("record-tests")]
        self.assertEqual([job for job, _ in found], ["release"])
        # On a retest too, so a failure drops the earlier pass; after a failed verify too; never for promote-only.
        self.assertEqual(found[0][1]["if"], "${{ !cancelled() && inputs.reuse-tests && inputs.promote-only == '' && "
                                            "steps.intake.outcome == 'success' }}")
        self.assertEqual(found[0][1]["env"], {"REPOS_TOKEN": "${{ secrets.repos-token }}"})
        for job in ("source", "train", "release"):
            self.assertEqual(workflow["jobs"][job]["env"]["TRAIN_REUSE_TESTS"], "${{ inputs.reuse-tests && !inputs.retest }}", job)
        self.assertEqual(workflow["jobs"]["train"]["env"]["TRAIN_RUNNER"], "${{ inputs.runner }}")


@unittest.skipUnless(os.environ.get("TRAIN_DOTNET"), "set TRAIN_DOTNET=1 to run the dotnet end-to-end tests")
class CarriedTests(Fixture):
    """coordinator:C288 end to end: Up, Down (needs Up), and a host that needs Up, whose tests each note that they ran."""

    REF = "refs/train-tests/results"

    def setUp(self):
        super().setUp()
        self.ran = self.root / "ran.txt"
        for name, refs in (("Up", []), ("Down", ["Up.Lib"])):
            tests = TEST_CSPROJ.format(refs=f'<ProjectReference Include="../{name}.Lib/{name}.Lib.csproj" />')
            self.repo(name, {f"{name}.Lib/{name}.Lib.csproj": csproj(refs),
                             f"{name}.Lib/Class.cs": f"namespace {name}; public class A {{}}",
                             f"Tests/{name}.Tests.csproj": tests, "Tests/T.cs": self.noting(name),
                             f"{name}.slnx": f'<Solution><Project Path="{name}.Lib/{name}.Lib.csproj" />'
                                             f'<Project Path="Tests/{name}.Tests.csproj" /></Solution>'})
        EndToEnd.host_repo(self, "Host", [("Up.Lib", "0.0.1.1")], test_body=self.note("Host"))
        self.release_branches("Up", "Down", "Host")
        self.manifest(["Up", "Down"], [{"repo": "Host", "solution": "Host.Tests.slnx"}])
        self.feed_env.update(TRAIN_REF="release", TRAIN_REUSE_TESTS="true", TRAIN_RUNNER="r", REPOS_TOKEN="c288-token",
                             GITHUB_REPOSITORY="o/Host", GITHUB_RUN_ID="101")

    def note(self, name):
        return f'System.IO.File.AppendAllText(@"{self.ran}", "{name} ");'

    def noting(self, name, then=""):
        return f"namespace T; public class P {{ [Xunit.Fact] public void F() {{ {self.note(name)} {then} }} }}"

    def go(self, *commands, run=None):
        """The commands of one run, up to the first that fails: (the repositories whose tests ran, the last command)."""
        self.ran.write_text("")
        if run:
            self.feed_env["GITHUB_RUN_ID"] = run
            time.sleep(2.1)                                        # a stamp of its own
        for command in commands:
            done = self.train(command)
            if done.returncode:
                break
        return sorted(self.ran.read_text().split()), done

    def state(self):
        return json.loads((self.root / "train/plan.json").read_text())

    def test_a_fix_reruns_only_what_it_reaches_and_the_live_run_ships_its_own_packages(self):
        self.commit_to("Down", "release", {"Tests/T.cs": self.noting("Down", "Xunit.Assert.True(false);")})
        ran, done = self.go("plan", "build")
        self.assertEqual((ran, done.returncode), (["Down", "Host", "Up"], 1), done.stdout)
        first = self.state()["version"]
        _, done = self.go("record-tests")
        self.assertIn("Recorded passed tests for Host, Up; dropped any earlier pass of Down, which failed.", done.stdout)
        self.assertNotIn("c288-token", done.stdout)
        # The fix reaches only Down.
        self.commit_to("Down", "release", {"Tests/T.cs": self.noting("Down")})
        ran, done = self.go("plan", "build", "verify", "record-tests", run="102")
        self.assertEqual((ran, done.returncode), (["Down"], 0), done.stdout)
        self.assertIn("Recorded passed tests for Down.", done.stdout)
        # The live run tests nothing again, and still builds, packs and promotes at its own version.
        self.live()
        ran, done = self.go("plan", "build", "verify", run="103")
        self.assertEqual((ran, done.returncode), ([], 0), done.stdout)
        state = self.state()
        self.assertEqual({n: state["repos"][n]["tests_from"]["run"] for n in ("Up", "Down", "Host")},
                         {"Up": "101", "Down": "102", "Host": "101"})
        self.assertNotEqual(state["version"], first)
        self.assertEqual(sorted(p.name for p in (self.root / "train/release/feed").iterdir()),
                         [f"Down.Lib.{state['version']}.nupkg", f"Up.Lib.{state['version']}.nupkg"])
        self.assertTrue(list((self.root / "train/src/Host/Host/Host.App/bin").rglob("Host.App.dll")))   # still compiled
        text = self.module.summary_text(state, False)
        self.assertIn("Tests: 0 repositories ran theirs in this run (none). 3 did not run them again", text)
        promote = self.train("promote")
        self.assertEqual(promote.returncode, 0, promote.stdout)
        self.assertEqual(self.rev("Host", "main"), state["repos"]["Host"]["sha"])

    def test_a_build_out_of_time_keeps_what_passed_and_the_next_run_carries_on_from_there(self):
        switch = self.root / "slow"
        switch.write_text("")
        slow = f'if (System.IO.File.Exists(@"{switch}")) System.Threading.Thread.Sleep(600000);'
        self.commit_to("Down", "release", {"Tests/T.cs": self.noting("Down", slow)})
        self.feed_env.update(TRAIN_BUILD_MINUTES="1", TRAIN_BUILD_JOBS="1")
        ran, done = self.go("plan", "build")
        self.assertEqual((ran, done.returncode), (["Down", "Up"], 1), done.stdout)      # the host never started
        self.assertIn("out of time and not at fault", done.stdout)
        self.assertEqual(self.state()["packages"], [])
        _, done = self.go("record-tests")
        self.assertIn("Recorded passed tests for Up.", done.stdout)
        self.assertNotIn("dropped any earlier pass", done.stdout)
        self.assertNotEqual(self.train("verify").returncode, 0)
        switch.unlink()
        self.feed_env["TRAIN_BUILD_MINUTES"] = "30"
        ran, done = self.go("plan", "build", "verify", "record-tests", run="102")
        self.assertEqual((ran, done.returncode), (["Down", "Host"], 0), done.stdout)

    def test_a_later_failure_drops_the_pass_and_an_override_run_or_a_moved_base_records_nothing(self):
        # The tests pass only while a file outside every repository exists: the same inputs, another outcome.
        switch = self.root / "switch"
        switch.write_text("")
        self.commit_to("Down", "release", {"Tests/T.cs": self.noting("Down", f'Xunit.Assert.True(System.IO.File.Exists(@"{switch}"));')})
        self.go("plan", "build", "record-tests")
        switch.unlink()
        self.feed_env["TRAIN_REUSE_TESTS"] = "false"                                  # a retest
        ran, done = self.go("plan", "build", run="102")
        self.assertEqual((ran, done.returncode), (["Down", "Host", "Up"], 1), done.stdout)
        plan, state = self.root / "train/plan.json", self.state()
        base = state["repos"]["Down"]["base"]
        state["repos"]["Down"]["base"] = "0" * 40
        plan.write_text(json.dumps(state))
        self.assertIn("test results were not recorded", self.train("record-tests").stdout)
        state["repos"]["Down"]["base"] = base
        plan.write_text(json.dumps(state))
        self.assertIn("dropped any earlier pass of Down, which failed", self.train("record-tests").stdout)
        self.feed_env["TRAIN_REUSE_TESTS"] = "true"
        self.commit_to("Host", "lane", {"note.txt": "x"}, new=True)
        self.feed_env["TRAIN_REF_OVERRIDES"] = "Host=lane"
        ran, done = self.go("plan", "build", run="103")
        self.assertEqual((ran, done.returncode), (["Down", "Host"], 1), done.stdout)   # Up's pass stands, Down's is gone
        done = self.train("record-tests")
        self.assertIn("what passed is not recorded", done.stdout)
        self.assertIn("Recorded passed tests for none; dropped any earlier pass of Down, which failed.", done.stdout)

    def test_a_change_in_a_dependency_or_the_input_turned_off_runs_the_tests(self):
        _, done = self.go("plan", "build", "record-tests")
        self.assertIn("Recorded passed tests for Down, Host, Up.", done.stdout)
        self.commit_to("Up", "release", {"Up.Lib/Class.cs": "namespace Up; public class A { public int B; }"})
        ran, done = self.go("plan", "build", run="102")
        self.assertEqual((ran, done.returncode), (["Down", "Host", "Up"], 0), done.stdout)
        self.train("record-tests")
        self.feed_env["TRAIN_REUSE_TESTS"] = "false"
        ran, done = self.go("plan", "build", run="103")
        self.assertEqual((ran, done.returncode), (["Down", "Host", "Up"], 0), done.stdout)

    def test_a_record_written_without_the_token_is_ignored_and_a_claim_that_is_not_on_record_is_refused(self):
        self.go("plan", "build", "record-tests")
        # Someone who can push, but does not hold the token, rewrites the record.
        work = self.root / "forged"

        def forge(*args):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=work, check=True)
        work.mkdir()
        forge("init", "-q")
        forge("fetch", "-q", self.bare("Host"), self.REF)
        forge("checkout", "-q", "FETCH_HEAD")
        stored = json.loads((work / "results.json").read_text())
        self.assertEqual(sorted(e["repo"] for e in stored["entries"]), ["Down", "Host", "Up"])
        stored["entries"][0]["run"] = "999"
        (work / "results.json").write_text(json.dumps(stored))
        forge("commit", "-qam", "forged")
        forge("push", "-q", self.bare("Host"), f"HEAD:{self.REF}")
        ran, done = self.go("plan", "build", run="102")
        self.assertEqual((ran, done.returncode), (["Down", "Host", "Up"], 0), done.stdout)
        # A build that claims a reused result, or reports none, is caught by the release stage.
        plan, state = self.root / "train/plan.json", self.state()
        for claim, expected in (("reused", "Up: the build reuses a test result that is not on record for these inputs"),
                                (None, "Up: the build reports no passed tests")):
            state["repos"]["Up"]["tests"] = claim
            plan.write_text(json.dumps(state))
            done = self.train("verify")
            self.assertNotEqual(done.returncode, 0, done.stdout)
            self.assertIn(expected, done.stdout)
        # The next record replaces the forged one, on top of it (a plain push, never forced).
        state["repos"]["Up"]["tests"] = "passed"
        plan.write_text(json.dumps(state))
        self.assertIn("Recorded passed tests for Down, Host, Up.", self.train("record-tests").stdout)
        ran, done = self.go("plan", "build", "verify", run="103")
        self.assertEqual((ran, done.returncode), ([], 0), done.stdout)
        # Nor can someone without the token stop the source stage with a record no parser takes.
        forge("fetch", "-q", self.bare("Host"), self.REF)
        forge("checkout", "-qf", "FETCH_HEAD")
        (work / "results.json").write_text("[" * 200000)
        forge("commit", "-qam", "nested")
        forge("push", "-q", self.bare("Host"), f"HEAD:{self.REF}")
        source = self.train("source")
        self.assertEqual(source.returncode, 0, source.stdout)
        self.assertIn("was not written with this token; it is ignored", source.stdout)


@unittest.skipUnless(shutil.which("git-lfs"), "needs git-lfs, as GitHub's ubuntu runner images have")
class LfsDoesNotCarryTheToken(Fixture):
    """coordinator:C149. GitHub's ubuntu runner images install git-lfs from its .deb, whose postinst runs
    `git lfs install --system`, so every checkout runs the LFS smudge filter. A repository's .lfsconfig then names the
    LFS server, and git-lfs sends it the train's -c http.extraHeader token. The train's git() must keep LFS off."""

    def test_the_script_runs_no_git_command_that_skips_the_lfs_and_hook_guard(self):
        # Every git the train runs goes through local_git() or git(); a bare run(["git", ...]) would bypass NO_LFS and
        # core.hooksPath. The three read-only subprocess calls (merge-base, cat-file -e, check-ref-format) run no filter,
        # hook or network.
        text = WORKFLOW.read_text(encoding="utf-8")
        bare = [line.strip() for line in text.splitlines() if 'run(["git"' in line and "*NO_LFS" not in line
                and "never a bare" not in line]
        # (And check_clean_git's `git config --file <config> --list`, which reads one file, with no system or global config.)
        self.assertEqual([b for b in bare if not any(k in b for k in ('"merge-base"', '"cat-file"', '"check-ref-format"',
                                                                      '"config", "--file"'))], [])
        self.assertIn('"core.hooksPath=/dev/null"', text)

    def test_a_pin_commit_and_push_in_a_repository_whose_lfs_attributes_match_the_csproj_send_it_nothing(self):
        # The add of a pinned .csproj that a .gitattributes routes through LFS used to run git-lfs, which installs its
        # pre-push hook in the checkout; the token-carrying push then ran the hook against the .lfsconfig server.
        seen, port = self.catch_server()
        self.repo("Lib", {".gitattributes": "*.csproj filter=lfs diff=lfs merge=lfs -text\n",
                          ".lfsconfig": f"[lfs]\n\turl = http://127.0.0.1:{port}/lfs\n",
                          "Lib/Lib.csproj": '<Project><ItemGroup><PackageReference Include="Up" Version="0.0.1.1" /></ItemGroup></Project>'})
        # The release stage's path: its own repository (trusted_clone), the pin commit, the push to the approved URL.
        script = ("import os, sys; import importlib.util as u; from pathlib import Path; "
                  "s = u.spec_from_file_location('t', sys.argv[1]); "
                  "m = u.module_from_spec(s); s.loader.exec_module(m); dest = Path(sys.argv[2]); m.approve('o', ['Lib']); "
                  "m.trusted_clone('o', 'Lib', ['main'], dest); m.git(['checkout', '-q', '--detach', 'origin/main'], cwd=dest); "
                  "p = os.path.join(dest, 'Lib', 'Lib.csproj'); t = open(p).read(); open(p, 'w').write(t.replace('0.0.1.1', '0.0.2.1')); "
                  "m.commit_pins(dest, [('Lib/Lib.csproj', 'Up', '0.0.1.1', '0.0.2.1')], '0.0.2.1'); "
                  "m.git(['push', m.remote_url('o', 'Lib'), 'HEAD:refs/heads/main'], cwd=dest); "
                  "print(sorted(os.listdir(os.path.join(dest, '.git', 'hooks'))))")
        done = subprocess.run([sys.executable, "-c", script, str(self.script), str(self.root / "clone")], env=self.lfs_env(),
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(seen, [], "git-lfs reached the .lfsconfig server during the train's pin commit or push")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("'pre-push'", done.stdout.splitlines()[-1])                # no LFS hook was installed
        pushed = self.file_at("Lib", "main", "Lib/Lib.csproj")
        self.assertIn('Version="0.0.2.1"', pushed)                                   # the real file, not an LFS pointer
        self.assertNotIn("git-lfs.github.com/spec", pushed)

    def repo(self, name, files, org_feed=False):
        # The fixture's own commit must not go through a git-lfs this machine may have installed system-wide: the
        # repository on the "server" holds the real files, as a repository that only names LFS in .gitattributes does.
        from unittest.mock import patch
        with patch.dict(os.environ, GIT_CONFIG_SYSTEM=os.devnull):
            super().repo(name, files, org_feed)

    def catch_server(self):
        import http.server
        import threading
        seen = []

        class Catch(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(404)
                self.end_headers()
            do_GET = do_POST

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Catch)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return seen, server.server_port

    def lfs_env(self):
        # The runner image's system config, as `git lfs install --system` writes it.
        system = self.root / "gitconfig-system"
        system.write_text("[filter \"lfs\"]\n\tclean = git-lfs clean -- %f\n\tsmudge = git-lfs smudge -- %f\n"
                          "\tprocess = git-lfs filter-process\n\trequired = true\n")
        return {**self.feed_env, "GIT_CONFIG_SYSTEM": str(system), "REPOS_TOKEN": "c149-secret-token"}

    def test_a_clone_of_a_repository_whose_lfsconfig_names_another_server_sends_it_nothing(self):
        seen, port = self.catch_server()
        pointer = ("version https://git-lfs.github.com/spec/v1\n"
                   "oid sha256:" + "a" * 64 + "\nsize 12\n")
        self.repo("Lib", {".gitattributes": "*.bin filter=lfs diff=lfs merge=lfs -text\n",
                          ".lfsconfig": f"[lfs]\n\turl = http://127.0.0.1:{port}/lfs\n",
                          "blob.bin": pointer})
        env = self.lfs_env()
        # A clone from the server (a run without a source handoff).
        env.pop("TRAIN_HANDOFF")
        script = ("import os, sys; sys.path.insert(0, os.path.dirname(sys.argv[1])); import importlib.util as u; "
                  "s = u.spec_from_file_location('t', sys.argv[1]); m = u.module_from_spec(s); s.loader.exec_module(m); "
                  "m.approve('o', ['Lib']); print(m.clone('o', 'Lib', 'main', sys.argv[2]))")
        done = subprocess.run([sys.executable, "-c", script, str(self.script), str(self.root / "clone")], env=env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(seen, [], "git-lfs reached the .lfsconfig server during the train's clone")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual((self.root / "clone" / "blob.bin").read_text(), pointer)   # the pointer stays a pointer
        self.assertNotIn("c149-secret-token", done.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
