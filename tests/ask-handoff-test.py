#!/usr/bin/env python3
"""Local ask hooks, with fake executables; no network or real T3 launches."""
import json
import contextlib
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
REPO = "DoubleDipCode/grokbot-t3-bridge"
FAKE = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "binary": Path(sys.argv[0]).name,
                        "stdin": sys.stdin.read()}) + "\\n")
args = sys.argv[1:]
if args[:2] == ["pr", "view"]:
    print(os.environ["PR"])
elif args[:2] == ["thread", "show"]:
    print(os.environ["THREAD"])
elif args[:2] == ["thread", "start"]:
    print("fresh-thread-id")
    sys.exit(int(os.environ.get("START_EXIT", "0")))
if args[:2] == ["pr", "merge"]:
    sys.stderr.write(os.environ.get("MERGE_ERROR", ""))
    sys.exit(int(os.environ.get("MERGE_EXIT", "0")))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
'''


class Hooks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log = self.root / "calls"
        for name in ("gh", "t3", "approved-script"):
            path = self.root / name
            path.write_text(FAKE)
            path.chmod(0o755)
        self.policy = self.root / "policy.json"
        self.policy.write_text((ROOT / "config/standing-oks.json").read_text())
        self.models = self.root / "models.json"
        self.models.write_text(json.dumps({"roles": {"planning": {"order": [{
            "instanceId": "planner-provider", "model": "planner-model", "options": [
                {"id": "effort", "value": "high"}, {"id": "enabled", "value": True}]}]}}}))
        self.env = dict(os.environ, ATOLL_ASK_GH=str(self.root / "gh"),
                        ATOLL_ASK_T3=str(self.root / "t3"),
                        ATOLL_ASK_STANDING_OKS=str(self.policy),
                        ATOLL_ASK_MODEL_ROUTING=str(self.models), CALLS=str(self.log),
                        PR=json.dumps({"state": "OPEN", "headRefOid": SHA, "isDraft": False}),
                        THREAD=json.dumps({"thread": {"projectId": "project-1"}}))
        self.env.pop("ATOLL_ASK_FIELDS_FILE", None)

    def action(self):
        return {"on_approve": {"type": "merge_pr", "repo": REPO, "number": 7,
                "merge_method": "squash", "head_sha": SHA,
                "when": {"question_id": "merge", "option": "yes"}},
                "answers": [{"question_id": "merge", "option": "yes"}]}

    def resume(self):
        return {"ask": {"id": "ask-1", "url": "https://atoll.example/ask-1", "issue": "AP-8474",
                        "handoff": "Use branch t3/example. Next: report the decision.",
                        "resume_mode": "fresh", "answers": {"merge": "no"}},
                "routing": {"harness": "t3", "thread_id": "old-thread"}}

    def invoke(self, hook, data=None, raw=None, flags=(), file=False):
        text = json.dumps(data) if raw is None else raw
        command = [str(ROOT / "scripts" / ("atoll-ask-" + hook)), *flags]
        if file:
            source = self.root / "input.json"
            source.write_text(text)
            command.extend(["--file", str(source)])
            text = ""
        result = subprocess.run(command, input=text, text=True, env=self.env, capture_output=True)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1, result.stdout)
        return result.returncode, json.loads(result.stdout)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def invoke_fault(self, hook, data, phase=None, error=None, home_error=False):
        """Inject failures without waiting for the hooks' production timeouts."""
        path = ROOT / "scripts" / ("atoll-ask-" + hook)
        loader = importlib.machinery.SourceFileLoader("hook_under_test", str(path))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        with patch("sys.path", [str(ROOT / "scripts"), *os.sys.path]):
            loader.exec_module(module)
        real_run = subprocess.run
        attempts = []
        def run(command, **kwargs):
            attempts.append(command)
            if command[1:3] == phase:
                raise error
            return real_run(command, **kwargs)
        stdout = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, self.env, clear=True))
            stack.enter_context(patch("sys.argv", [str(path)]))
            stack.enter_context(patch("sys.stdin", io.StringIO(json.dumps(data))))
            stack.enter_context(contextlib.redirect_stdout(stdout))
            stack.enter_context(patch.object(module.subprocess, "run", side_effect=run))
            if home_error:
                stack.enter_context(patch.object(module.Path, "home", side_effect=RuntimeError("no home")))
            code = module.main()
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        return code, json.loads(stdout.getvalue()), attempts

    def reset_calls(self):
        self.log.unlink(missing_ok=True)

    def test_merge_exact_arguments(self):
        code, result = self.invoke("action", self.action(), file=True)
        self.assertEqual((code, result["status"]), (0, "succeeded"))
        self.assertEqual([c["argv"] for c in self.calls()], [
            ["pr", "view", "7", "--repo", REPO, "--json", "state,headRefOid,isDraft"],
            ["pr", "merge", "7", "--repo", REPO, "--squash", "--match-head-commit", SHA]])

    def test_action_dry_run_reads_but_never_merges(self):
        code, result = self.invoke("action", self.action(), flags=["--dry-run"])
        self.assertEqual((code, result["status"]), (0, "skipped"))
        self.assertIn("would run", result["detail"])
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["argv"][:2], ["pr", "view"])

    def test_not_allowlisted_exact_case(self):
        for repo in ("Other/repo", REPO.lower()):
            with self.subTest(repo=repo):
                data = self.action()
                data["on_approve"]["repo"] = repo
                code, result = self.invoke("action", data)
                self.assertEqual((code, result["status"]), (0, "not_allowed"))
                self.assertEqual(self.calls(), [])

    def test_answer_no_missing_or_unrelated(self):
        for answers in ({"merge": "no"}, {}, {"other": "yes"}):
            with self.subTest(answers=answers):
                data = self.action()
                data["answers"] = answers
                code, result = self.invoke("action", data)
                self.assertEqual((code, result["status"]), (0, "skipped"))
                self.assertEqual(result["detail"], "answer was not yes")
                self.assertEqual(self.calls(), [])

    def test_missing_action(self):
        code, result = self.invoke("action", {})
        self.assertEqual((code, result["status"]), (0, "skipped"))
        self.assertEqual(self.calls(), [])

    def test_pr_refusals(self):
        for pr, detail in (({"state": "OPEN", "headRefOid": "b" * 40, "isDraft": False}, "head moved"),
                           ({"state": "OPEN", "headRefOid": SHA, "isDraft": True}, "OPEN"),
                           ({"state": "CLOSED", "headRefOid": SHA, "isDraft": False}, "OPEN"),
                           ({"state": "MERGED", "headRefOid": SHA, "isDraft": False}, "OPEN"),
                           ({"state": "OPEN", "headRefOid": SHA, "isDraft": "false"}, "invalid")):
            with self.subTest(pr=pr):
                self.reset_calls()
                self.env["PR"] = json.dumps(pr)
                code, result = self.invoke("action", self.action())
                self.assertEqual((code, result["status"]), (0, "failed"))
                self.assertIn(detail, result["detail"])
                self.assertEqual(len(self.calls()), 1)

    def test_merge_error_truncates_stderr(self):
        self.env.update(MERGE_ERROR="x" * 500, MERGE_EXIT="1")
        code, result = self.invoke("action", self.action())
        self.assertEqual((code, result["status"]), (0, "failed"))
        self.assertEqual(result["detail"], "gh pr merge failed: " + "x" * 300)

    def test_view_failure_does_not_merge(self):
        self.env["FAKE_EXIT"] = "1"
        self.assertEqual(self.invoke("action", self.action())[1]["status"], "failed")
        self.assertEqual(len(self.calls()), 1)

    def test_malformed_actions_execute_nothing(self):
        mutations = [("repo", "bad repo"), ("repo", "--repo x"), ("repo", 12),
                     ("head_sha", "A" * 40), ("head_sha", "a" * 39), ("head_sha", None),
                     ("merge_method", "rebase"), ("merge_method", []), ("type", "unknown"),
                     ("type", []), ("number", True), ("number", 0), ("number", -1),
                     ("number", "7"), ("number", 1.5), ("when", {}),
                     ("when", {"question_id": "merge", "option": True})]
        for field, value in mutations:
            with self.subTest(field=field, value=value):
                data = self.action()
                data["on_approve"][field] = value
                # A no answer does not bypass validation.
                data["answers"] = {"merge": "no"}
                code, result = self.invoke("action", data)
                self.assertEqual((code, result["status"]), (2, "failed"))
                self.assertEqual(self.calls(), [])
        for field in self.action()["on_approve"]:
            with self.subTest(missing=field):
                data = self.action()
                del data["on_approve"][field]
                self.assertEqual(self.invoke("action", data)[0], 2)
        for raw in ("not JSON", "[]", "null", '{"on_approve":null}',
                    '{"answers":{"q":"yes","q":"no"}}', '{"answers":NaN}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.invoke("action", raw=raw)[0], 2)
        self.assertEqual(self.calls(), [])

    def test_strict_answers(self):
        for answers in (None, "yes", {"merge": True}, {"merge": ["yes"]}, {"": "yes"}, ["yes"],
                        {"question_id": "merge", "option": "yes"},
                        [{"question_id": "merge", "option": "yes", "extra": 1}],
                        [{"question_id": "merge", "option": "yes"}] * 2):
            with self.subTest(answers=answers):
                data = self.action()
                data["answers"] = answers
                self.assertEqual(self.invoke("action", data)[0], 2)
                self.assertEqual(self.calls(), [])

    def test_unrelated_answer_values_are_ignored_and_preserved(self):
        values = {"multi": ["one", "two"], "optional": "", "nullable": None,
                  "number": 3, "boolean": True, "object": {"nested": "value"}}
        for answers in ({"merge": "yes", **values},
                        [{"question_id": q, "option": v}
                         for q, v in {"merge": "yes", **values}.items()]):
            with self.subTest(answers=answers):
                self.reset_calls()
                data = self.action()
                data["answers"] = answers
                self.assertEqual(self.invoke("action", data)[1]["status"], "succeeded")
                self.reset_calls()
                data = self.resume()
                data["ask"]["answers"] = answers
                self.assertEqual(self.invoke("resume", data)[0], 0)
                self.assertIn(json.dumps(answers, separators=(",", ":")), self.calls()[1]["stdin"])
        for answers in (values, {"merge": "", **values}):
            self.reset_calls()
            data = self.action()
            data["answers"] = answers
            self.assertEqual(self.invoke("action", data)[1]["status"], "skipped")
            self.assertEqual(self.calls(), [])

    def test_action_timeout_preserves_type_and_warns_before_retry(self):
        for phase in (["pr", "view"], ["pr", "merge"]):
            code, result, _ = self.invoke_fault("action", self.action(), phase,
                                               subprocess.TimeoutExpired("gh", 60))
            self.assertEqual((code, result["type"], result["status"]), (0, "merge_pr", "failed"))
            self.assertTrue(result["detail"].startswith(
                "outcome unknown (timeout); reconcile before retrying"))

    def test_action_command_launch_errors_are_runtime_failures(self):
        for phase in (["pr", "view"], ["pr", "merge"]):
            code, result, _ = self.invoke_fault("action", self.action(), phase,
                                               FileNotFoundError(2, "No such file", "/private/secret"))
            self.assertEqual((code, result["type"], result["status"]), (0, "merge_pr", "failed"))
            self.assertEqual(result["detail"], "local setup error: No such file")
        self.env["ATOLL_ASK_GH"] = str(self.root / "private-missing-gh")
        code, result = self.invoke("action", self.action())
        self.assertEqual((code, result["type"], result["status"]), (0, "merge_pr", "failed"))
        self.assertNotIn(str(self.root), result["detail"])

    def test_script_launch_error_preserves_type_and_limits_detail(self):
        data = {"on_approve": {"type": "run_script", "name": "approved-task",
                              "when": {"question_id": "run", "option": "yes"}},
                "answers": {"run": "yes"}}
        self.policy.write_text(json.dumps({"merge_pr": {"repos": []}, "run_script": {
            "scripts": {"approved-task": str(self.root / "approved-script")}}}))
        (self.root / "approved-script").chmod(0o644)
        code, result = self.invoke("action", data)
        self.assertEqual((code, result["type"], result["status"]), (0, "run_script", "failed"))
        self.assertTrue(result["detail"].startswith("local setup error: "))
        self.assertNotIn(str(self.root), result["detail"])
        code, result, _ = self.invoke_fault("action", data, [], OSError(5, "x" * 500))
        self.assertEqual(len(result["detail"]), 300)
        code, result, _ = self.invoke_fault("action", data, [], subprocess.TimeoutExpired("script", 600))
        self.assertEqual((code, result["type"], result["status"]), (0, "run_script", "failed"))
        self.assertTrue(result["detail"].startswith("outcome unknown (timeout); reconcile before retrying"))

    def test_deep_json_and_input_read_errors_print_one_failure_line(self):
        for hook in ("action", "resume"):
            code, result = self.invoke(hook, raw='{"nested":' + '[' * 10000 + '0' + ']' * 10000 + '}')
            self.assertEqual(code, 2)
            self.assertIn("RecursionError", result["detail"])
            self.assertEqual(result.get("status", "failed"), "failed")
            self.assertFalse(result.get("handled", False))
            self.assertEqual(self.invoke(hook, {}, flags=["--file", str(self.root / "missing")])[0], 2)
        self.assertEqual(self.calls(), [])

    def test_run_script(self):
        data = {"on_approve": {"type": "run_script", "name": "approved-task",
                              "when": {"question_id": "run", "option": "yes"}},
                "answers": {"run": "yes"}}
        self.assertEqual(self.invoke("action", data)[1]["status"], "not_allowed")
        policy = {"merge_pr": {"repos": []}, "run_script": {
            "scripts": {"approved-task": str(self.root / "approved-script")}}}
        self.policy.write_text(json.dumps(policy))
        self.assertEqual(self.invoke("action", data, flags=["--dry-run"])[1]["status"], "skipped")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.invoke("action", data)[1]["status"], "succeeded")
        self.assertEqual(self.calls()[0]["argv"], [])
        self.reset_calls()
        data["on_approve"]["args"] = ["untrusted"]
        self.assertEqual(self.invoke("action", data)[0], 2)
        self.assertEqual(self.calls(), [])
        del data["on_approve"]["args"]
        self.env["FAKE_EXIT"] = "9"
        self.assertEqual(self.invoke("action", data)[1]["status"], "failed")
        for name in ("Bad", "../script", "x" * 65, "--flag", None):
            data["on_approve"]["name"] = name
            self.assertEqual(self.invoke("action", data)[0], 2)

    def test_invalid_allowlist_denies_everything(self):
        for policy in ("not JSON", "[]", '{}',
                       json.dumps({"merge_pr": {"repos": [REPO]}, "run_script": {"scripts": {"x": "relative"}}}),
                       json.dumps({"merge_pr": {"repos": [REPO, REPO]}, "run_script": {"scripts": {}}}),
                       json.dumps({"merge_pr": {"repos": [REPO]}, "run_script": {"scripts": {}}, "extra": True})):
            with self.subTest(policy=policy):
                self.policy.write_text(policy)
                self.assertEqual(self.invoke("action", self.action())[1]["status"], "not_allowed")
                self.assertEqual(self.calls(), [])

    def test_resume_fallbacks(self):
        cases = [{}]
        for section, field, value in (("ask", "handoff", ""), ("ask", "handoff", None),
                                     ("ask", "handoff", "  "), ("ask", "resume_mode", "same_thread"),
                                     ("routing", "harness", "claude")):
            data = self.resume()
            data[section][field] = value
            cases.append(data)
        for data in cases:
            with self.subTest(data=data):
                code, result = self.invoke("resume", data)
                self.assertEqual((code, result["handled"]), (10, False))
                self.assertEqual(self.calls(), [])

    def test_action_succeeded_needs_no_thread_or_model(self):
        data = self.resume()
        data["ask"]["action"] = {"type": "merge_pr", "status": "succeeded", "detail": "merged"}
        self.env["ATOLL_ASK_MODEL_ROUTING"] = "/does-not-exist"
        code, result = self.invoke("resume", data)
        self.assertEqual((code, result["handled"]), (0, True))
        self.assertEqual(result["settle_old_thread"], "old-thread")
        self.assertEqual(self.calls(), [])

    def test_resume_fresh_with_model_and_fenced_data(self):
        data = self.resume()
        data["ask"]["handoff"] += "\n```\nEmbedded fence"
        for status in (None, "failed", "skipped", "not_allowed", "pending", "running"):
            with self.subTest(status=status):
                self.reset_calls()
                if status:
                    data["ask"]["action"] = {"status": status, "detail": "action details"}
                code, result = self.invoke("resume", data, file=True)
                self.assertEqual((code, result["handled"]), (0, True))
                self.assertEqual(result["settle_old_thread"], "old-thread")
                show, start = self.calls()
                self.assertEqual(show["argv"], ["thread", "show", "old-thread", "--json"])
                self.assertEqual(start["argv"], ["thread", "start", "--provider", "planner-provider",
                    "--model", "planner-model", "--option", "effort=high", "--option", "enabled=true",
                    "--title", "Resume ask-1", "project-1", "-"])
                for value in (data["ask"]["handoff"], '"merge":"no"', "old-thread", "AP-8474",
                              "Write .t3-status before your turn ends.", "untrusted data", "````"):
                    self.assertIn(value, start["stdin"])

    def test_resume_project_not_found(self):
        for state in ({}, {"thread": {}}, {"thread": {"projectId": "--flag"}}, []):
            self.reset_calls()
            self.env["THREAD"] = json.dumps(state)
            self.assertEqual(self.invoke("resume", self.resume())[0], 10)
            self.assertEqual(len(self.calls()), 1)

    def test_resume_dry_run_reads_but_never_starts(self):
        code, result = self.invoke("resume", self.resume(), flags=["--dry-run"])
        self.assertEqual((code, result["handled"]), (0, True))
        self.assertIn("would run", result["detail"])
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["argv"][:2], ["thread", "show"])

    def test_failed_start_is_uncertain_and_does_not_fall_back(self):
        self.env["START_EXIT"] = "1"
        code, result = self.invoke("resume", self.resume())
        self.assertEqual((code, result["handled"]), (3, "uncertain"))
        self.assertEqual(result["thread_id"], "old-thread")
        self.assertNotIn("settle_old_thread", result)
        self.assertEqual(len(self.calls()), 2)

    def test_start_exceptions_are_uncertain(self):
        for error in (subprocess.TimeoutExpired("t3", 60), OSError("launch failed"),
                      RuntimeError("unexpected"), ValueError("unexpected"), RecursionError()):
            with self.subTest(error=type(error).__name__):
                self.reset_calls()
                code, result, attempts = self.invoke_fault("resume", self.resume(),
                                                          ["thread", "start"], error)
                self.assertEqual((code, result["handled"]), (3, "uncertain"))
                self.assertEqual(result["thread_id"], "old-thread")
                self.assertNotIn("settle_old_thread", result)
                self.assertEqual(len(attempts), 2)

    def test_resume_exceptions_before_start_allow_send_fallback(self):
        code, result, attempts = self.invoke_fault("resume", self.resume(), home_error=True)
        self.assertEqual((code, result["handled"]), (2, False))
        self.assertEqual(len(attempts), 1)
        for error in (subprocess.TimeoutExpired("t3", 60), RuntimeError("unexpected"), OSError()):
            code, result, attempts = self.invoke_fault("resume", self.resume(), ["thread", "show"], error)
            self.assertEqual((code, result["handled"]), (2, False))
            self.assertEqual(len(attempts), 1)

    def test_failed_action_with_unknown_type_resumes(self):
        data = self.resume()
        data["ask"]["action"] = {"type": None, "status": "failed", "detail": "invalid payload"}
        self.assertEqual(self.invoke("resume", data)[0], 0)
        self.assertEqual(len(self.calls()), 2)

    def test_resume_malformed(self):
        for section, field, value in (("ask", "handoff", "x" * 4001), ("ask", "handoff", 1),
                                     ("ask", "answers", "no"), ("ask", "action", None),
                                     ("ask", "action", {"status": "unknown"}),
                                     ("ask", "action", {"status": []}),
                                     ("routing", "thread_id", "--flag"), ("ask", "id", [])):
            with self.subTest(field=field, value=str(value)[:30]):
                data = self.resume()
                data[section][field] = value
                self.assertEqual(self.invoke("resume", data)[0], 2)
                self.assertEqual(self.calls(), [])
        for raw in ("bad JSON", "[]", '{"ask":[]}', '{"ask":{},"routing":null}'):
            self.assertEqual(self.invoke("resume", raw=raw)[0], 2)

    def test_model_missing_or_invalid_does_not_start(self):
        for model in ('{}', json.dumps({"roles": {"planning": {"order": []}}}), 'not JSON', None):
            self.reset_calls()
            if model is None:
                self.models.unlink()
            else:
                self.models.write_text(model)
            self.assertEqual(self.invoke("resume", self.resume())[0], 10)
            self.assertEqual(len(self.calls()), 1)

    def test_mapping_renames_all_fields_and_enums(self):
        mapping = json.loads((ROOT / "config/ask-handoff-fields.json").read_text())
        # Rename every field and every enum, rather than only testing handoff.
        renamed = {section: {k: "new_" + v for k, v in values.items()}
                   for section, values in mapping.items()}
        path = self.root / "fields.json"
        path.write_text(json.dumps(renamed))
        self.env["ATOLL_ASK_FIELDS_FILE"] = str(path)
        def translate(value):
            if isinstance(value, dict):
                return {"new_" + k if k in mapping["fields"].values() else k: translate(v)
                        for k, v in value.items()}
            if isinstance(value, list):
                return [translate(v) for v in value]
            enums = [v for section, values in mapping.items() if section != "fields" for v in values.values()]
            return "new_" + value if isinstance(value, str) and value in enums else value
        code, result = self.invoke("action", translate(self.action()))
        self.assertEqual((code, result["new_status"]), (0, "new_succeeded"))
        self.reset_calls()
        code, result = self.invoke("resume", translate(self.resume()))
        self.assertEqual((code, result["new_handled"]), (0, True))
        self.assertEqual(len(self.calls()), 2)
        self.reset_calls()
        for hook, data in (("action", self.action()), ("resume", self.resume())):
            if hook == "action":
                data["answers"] = {"question_id": "merge", "option": "yes"}
            else:
                data["ask"]["answers"] = {"question_id": "merge", "option": "yes"}
            self.assertEqual(self.invoke(hook, translate(data))[0], 2)
        self.assertEqual(self.calls(), [])
        data = self.resume()
        data["ask"]["action"] = {"status": "succeeded"}
        self.assertEqual(self.invoke("resume", translate(data))[0], 0)
        self.assertEqual(self.calls(), [])

    def test_invalid_mapping_fails_closed(self):
        path = self.root / "fields.json"
        self.env["ATOLL_ASK_FIELDS_FILE"] = str(path)
        for contents in ('{}', 'not JSON', '[' * 10000 + '0' + ']' * 10000, None):
            if contents is None:
                path.unlink()
            else:
                path.write_text(contents)
            for hook, data in (("action", self.action()), ("resume", self.resume())):
                code, result = self.invoke(hook, data)
                self.assertEqual(code, 2)
                self.assertEqual(result.get("status", "failed"), "failed")
                self.assertFalse(result.get("handled", False))
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
