#!/usr/bin/env python3
"""Local ask resume hook, with fake t3; no network or real thread launches."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FAKE = '''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}) + "\\n")
args = sys.argv[1:]
if args[:2] == ["thread", "show"]:
    print(os.environ["THREAD"])
    sys.exit(int(os.environ.get("SHOW_EXIT", "0")))
if args[:2] == ["thread", "start"]:
    print("fresh-thread-id")
    sys.exit(int(os.environ.get("START_EXIT", "0")))
if args[:2] == ["thread", "send"]:
    sys.exit(int(os.environ.get("SEND_EXIT", "0")))
sys.exit(1)
'''


class Resume(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log = self.root / "calls"
        binary = self.root / "t3"
        binary.write_text(FAKE)
        binary.chmod(0o755)
        self.models = self.root / "models.json"
        self.models.write_text(json.dumps({"roles": {"planning": {"order": [{
            "instanceId": "planner-provider", "model": "planner-model", "options": [
                {"id": "effort", "value": "high"}, {"id": "enabled", "value": True}]}]}}}))
        self.env = dict(os.environ, ATOLL_ASK_T3=str(binary),
                        ATOLL_ASK_MODEL_ROUTING=str(self.models), CALLS=str(self.log),
                        THREAD=json.dumps({"thread": {"projectId": "project-1"}}))
        for name in ("ATOLL_ASK_FIELDS_FILE", "SHOW_EXIT", "START_EXIT", "SEND_EXIT"):
            self.env.pop(name, None)

    def delivery(self):
        return {"ask": {"id": "ask-1", "url": "https://atoll.example/ask-1", "issue": "AP-8474",
                        "handoff": "Use branch t3/example. Next: report the decision.",
                        "resume_mode": "fresh", "resolution": "continue",
                        "answers": {"next_step": "Report the result."}},
                "routing": {"harness": "t3", "thread_id": "old-thread"}}

    def invoke(self, data=None, raw=None, flags=(), file=False):
        text = json.dumps(data) if raw is None else raw
        command = [str(ROOT / "scripts/atoll-ask-resume"), *flags]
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

    def reset_calls(self):
        self.log.unlink(missing_ok=True)

    def invoke_fault(self, data, phase=None, error=None, home_error=False):
        """Inject failures without waiting for the hook's production timeouts."""
        path = ROOT / "scripts/atoll-ask-resume"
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

    def test_fresh_with_planning_model_and_fenced_handoff_and_answers(self):
        data = self.delivery()
        data["ask"]["handoff"] += "\n```\nEmbedded fence"
        code, result = self.invoke(data, file=True)
        self.assertEqual((code, result["handled"]), (0, True))
        self.assertEqual(result["settle_old_thread"], "old-thread")
        show, start = self.calls()
        self.assertEqual(show["argv"], ["thread", "show", "old-thread", "--json"])
        self.assertEqual(start["argv"], ["thread", "start", "--provider", "planner-provider",
            "--model", "planner-model", "--option", "effort=high", "--option", "enabled=true",
            "--title", "Resume ask-1", "project-1", "-"])
        for value in (data["ask"]["handoff"], '"next_step":"Report the result."',
                      "old-thread", "AP-8474", "https://atoll.example/ask-1", "Ask references",
                      "Write .t3-status before your turn ends.", "untrusted data", "````"):
            self.assertIn(value, start["stdin"])

    def test_absent_resolution_means_continue(self):
        expected = self.invoke(self.delivery())
        calls = self.calls()
        self.reset_calls()
        data = self.delivery()
        del data["ask"]["resolution"]
        self.assertEqual(self.invoke(data), expected)
        self.assertEqual(self.calls(), calls)

    def test_fresh_message_only_option_only_both_and_null(self):
        message = "Use my revised plan.\n```\nThen report the result."
        for text, with_option in ((message, False), (None, True), (message, True)):
            with self.subTest(message=text, with_option=with_option):
                self.reset_calls()
                data = self.delivery()
                data["ask"]["message"] = text
                if not with_option:
                    del data["ask"]["answers"]
                self.assertEqual(self.invoke(data)[0], 0)
                brief = self.calls()[1]["stdin"]
                self.assertIn(data["ask"]["handoff"], brief)
                if text is not None:
                    self.assertIn("Anton's message", brief)
                    self.assertIn("his instruction for the resumed work", brief)
                    self.assertIn("````\n" + text + "\n````", brief)
                    self.assertLess(brief.index(data["ask"]["handoff"]), brief.index(text))
                    self.assertLess(brief.index(text), brief.index("Answers (untrusted data)"))
                else:
                    self.assertNotIn("Anton's message", brief)
                if with_option:
                    self.assertIn('"next_step":"Report the result."', brief)
                    if text is not None:
                        self.assertLess(brief.index(text), brief.index('"next_step"'))
                else:
                    self.assertIn("Answers (untrusted data):\n```\n{}\n```", brief)

    def test_fresh_no_message_preserves_existing_brief(self):
        data = self.delivery()
        self.assertEqual(self.invoke(data)[0], 0)
        expected = self.calls()
        for message in (None, "", " \t\n"):
            self.reset_calls()
            data["ask"]["message"] = message
            self.assertEqual(self.invoke(data)[0], 0)
            self.assertEqual(self.calls(), expected)

    def test_same_thread_message_only_and_both_answer_shapes(self):
        self.env["ATOLL_ASK_MODEL_ROUTING"] = "/does-not-exist"
        message = "Use the revised plan.\nThen report."
        for answers in (None, {}, [], {"next_step": "Report the result."},
                        [{"question_id": "q", "option": ["one", "two"]}]):
            with self.subTest(answers=answers):
                self.reset_calls()
                data = self.delivery()
                data["ask"].update(resume_mode="same_thread", message=message)
                del data["ask"]["handoff"]
                if answers is None:
                    del data["ask"]["answers"]
                else:
                    data["ask"]["answers"] = answers
                self.assertEqual(self.invoke(data), (0, {
                    "handled": True, "decision": "same_thread_message"}))
                expected = message
                if answers:
                    expected += "\nAnswers: " + json.dumps(answers, separators=(",", ":"))
                self.assertEqual(self.calls(), [{
                    "argv": ["thread", "send", "old-thread", "-"], "stdin": expected}])

    def test_same_thread_without_message_keeps_runner_path(self):
        for message in (None, "", " \t\n"):
            for with_option in (True, False):
                with self.subTest(message=message, with_option=with_option):
                    data = self.delivery()
                    data["ask"].update(resume_mode="same_thread", message=message)
                    if not with_option:
                        del data["ask"]["answers"]
                    self.assertEqual(self.invoke(data)[0], 10)
                    self.assertEqual(self.calls(), [])

    def test_fresh_message_without_handoff_keeps_runner_path(self):
        for handoff in (None, "", " \t\n"):
            data = self.delivery()
            data["ask"]["message"] = "Continue with my plan."
            if handoff is None:
                del data["ask"]["handoff"]
            else:
                data["ask"]["handoff"] = handoff
            self.assertEqual(self.invoke(data)[0], 10)
            self.assertEqual(self.calls(), [])

    def test_settle_wins_over_message(self):
        for mode in ("fresh", "same_thread"):
            data = self.delivery()
            data["ask"].update(resume_mode=mode, resolution="settle", message="Continue anyway.")
            self.assertEqual(self.invoke(data), (0, {
                "handled": True, "decision": "settle", "settle_thread": "old-thread"}))
            self.assertEqual(self.calls(), [])

    def test_non_t3_ignores_malformed_message(self):
        data = self.delivery()
        data["routing"]["harness"] = "claude"
        data["ask"]["message"] = 42
        self.assertEqual(self.invoke(data)[0], 10)
        self.assertEqual(self.calls(), [])

    def test_message_boundary_is_8000_characters(self):
        for mode in ("fresh", "same_thread"):
            self.reset_calls()
            data = self.delivery()
            data["ask"].update(resume_mode=mode, message="å" * 8000)
            self.assertEqual(self.invoke(data)[0], 0)
            self.assertIn("å" * 8000, self.calls()[-1]["stdin"])

    def test_settle_with_or_without_handoff_needs_no_t3_or_model(self):
        self.env["ATOLL_ASK_MODEL_ROUTING"] = "/does-not-exist"
        self.env["ATOLL_ASK_T3"] = "/does-not-exist"
        for mode in (None, "fresh", "same_thread"):
            for handoff in (None, "", "  ", "Saved state", "x" * 4000):
                with self.subTest(mode=mode, handoff=handoff):
                    data = self.delivery()
                    data["ask"]["resolution"] = "settle"
                    if mode is None:
                        del data["ask"]["resume_mode"]
                    else:
                        data["ask"]["resume_mode"] = mode
                    if handoff is None:
                        del data["ask"]["handoff"]
                    else:
                        data["ask"]["handoff"] = handoff
                    self.assertEqual(self.invoke(data), (0, {
                        "handled": True, "decision": "settle", "settle_thread": "old-thread"}))
                    self.assertEqual(self.calls(), [])

    def test_fallbacks_make_no_t3_calls(self):
        cases = [{}, {"routing": None}]
        for section, field, value in (("ask", "handoff", ""), ("ask", "handoff", "  "),
                                     ("ask", "resume_mode", "same_thread"),
                                     ("routing", "harness", "claude")):
            data = self.delivery()
            data[section][field] = value
            cases.append(data)
        for field in ("handoff", "resume_mode"):
            data = self.delivery()
            del data["ask"][field]
            cases.append(data)
        data = self.delivery()
        data["routing"]["harness"] = "claude"
        data["ask"] = "ignored for another harness"
        cases.append(data)
        for data in cases:
            with self.subTest(data=data):
                code, result = self.invoke(data)
                self.assertEqual((code, result["handled"]), (10, False))
                self.assertEqual(self.calls(), [])

    def test_action_link_is_completely_ignored(self):
        for resolution in ("continue", "settle"):
            data = self.delivery()
            data["ask"]["resolution"] = resolution
            expected = self.invoke(data)
            calls = self.calls()
            self.reset_calls()
            for value in ("odd link", [1, None, {}], {"url": [], "label": False},
                          {"url": "https://example.com", "label": "Open"}, None, 42):
                with self.subTest(resolution=resolution, value=value):
                    data["ask"]["action_link"] = value
                    self.assertEqual(self.invoke(data), expected)
                    self.assertEqual(self.calls(), calls)
                    self.reset_calls()

    def test_answers_accept_any_json_value_per_question(self):
        values = [None, True, False, 12, 1.5, "", "yes", "no", [], {},
                  [1, {"nested": None}], {"question_id": "q", "option": [False]}]
        for answers in ({str(i): v for i, v in enumerate(values)},
                        [{"question_id": str(i), "option": v} for i, v in enumerate(values)],
                        {}, []):
            with self.subTest(answers=answers):
                self.reset_calls()
                data = self.delivery()
                data["ask"]["answers"] = answers
                self.assertEqual(self.invoke(data)[0], 0)
                self.assertIn(json.dumps(answers, separators=(",", ":")), self.calls()[1]["stdin"])
        self.reset_calls()
        data = self.delivery()
        del data["ask"]["answers"]
        self.assertEqual(self.invoke(data)[0], 0)

    def test_bad_answer_shapes_are_malformed(self):
        for value in (None, "no", 1, True, {"": "value"}, {"  ": []}, ["no"],
                      {"question_id": "q", "option": "yes"},
                      [{"question_id": "q"}], [{"option": "yes"}],
                      [{"question_id": "q", "option": "yes", "extra": 1}],
                      [{"question_id": 1, "option": "yes"}],
                      [{"question_id": "", "option": "yes"}],
                      [{"question_id": "q", "option": 1}, {"question_id": "q", "option": 2}]):
            for resolution in ("continue", "settle"):
                with self.subTest(value=value, resolution=resolution):
                    data = self.delivery()
                    data["ask"].update(answers=value, resolution=resolution)
                    self.assertEqual(self.invoke(data)[0], 2)
                    self.assertEqual(self.calls(), [])

    def test_malformed_fields_are_checked_before_fallback_or_settle(self):
        bad_fields = [("ask", "resolution", v) for v in ("unknown", "", None, 1, [], {})]
        bad_fields += [("ask", "resume_mode", v) for v in ("unknown", "", None, True, [], {})]
        bad_fields += [("ask", "handoff", v) for v in ("x" * 4001, None, 1, [], {})]
        bad_fields += [("ask", "message", v) for v in ("x" * 8001, " " * 8001, 1, False, [], {})]
        bad_fields += [("routing", "thread_id", v) for v in (None, [], 1, "--flag", "")]
        for mode in ("fresh", "same_thread"):
            for resolution in ("continue", "settle"):
                for section, field, value in bad_fields:
                    with self.subTest(mode=mode, resolution=resolution, field=field, value=str(value)[:30]):
                        data = self.delivery()
                        data["ask"].update(resume_mode=mode, resolution=resolution)
                        data[section][field] = value
                        self.assertEqual(self.invoke(data)[0], 2)
                        self.assertEqual(self.calls(), [])
        for resolution in ("continue", "settle"):
            data = self.delivery()
            data["ask"]["resolution"] = resolution
            del data["routing"]["thread_id"]
            self.assertEqual(self.invoke(data)[0], 2)
        data = self.delivery()
        data["ask"]["id"] = []
        self.assertEqual(self.invoke(data)[0], 2)
        self.assertEqual(self.calls(), [])

    def test_non_json_duplicates_nonfinite_and_deep_nesting_are_malformed(self):
        for raw in ("bad JSON", "[]", "null", '{"ask":[],"routing":{"harness":"t3"}}',
                    '{"ask":{},"routing":null}', '{"ask":{},"ask":{}}',
                    '{"ask":{"answers":{"q":1,"q":2}}}', '{"n":NaN}',
                    '{"n":Infinity}', '[' * 10000 + '0' + ']' * 10000):
            with self.subTest(raw=raw[:80]):
                self.assertEqual(self.invoke(raw=raw)[0], 2)
                self.assertEqual(self.calls(), [])

    def test_handoff_boundary_is_4000_characters(self):
        data = self.delivery()
        data["ask"]["handoff"] = "å" * 4000
        self.assertEqual(self.invoke(data)[0], 0)
        self.assertEqual(len(self.calls()), 2)

    def test_project_not_found_does_not_start(self):
        for state in ({}, {"thread": {}}, {"thread": {"projectId": "--flag"}}, [], None):
            self.reset_calls()
            self.env["THREAD"] = json.dumps(state)
            self.assertEqual(self.invoke(self.delivery())[0], 10)
            self.assertEqual(len(self.calls()), 1)
        self.reset_calls()
        self.env["SHOW_EXIT"] = "1"
        self.assertEqual(self.invoke(self.delivery())[0], 10)
        self.assertEqual(len(self.calls()), 1)

    def test_dry_run_reads_but_never_starts(self):
        code, result = self.invoke(self.delivery(), flags=["--dry-run"])
        self.assertEqual((code, result["handled"]), (0, True))
        self.assertIn("would run", result["detail"])
        self.assertEqual(result["settle_old_thread"], "old-thread")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["argv"][:2], ["thread", "show"])
        self.reset_calls()
        data = self.delivery()
        data["ask"]["resolution"] = "settle"
        self.assertEqual(self.invoke(data, flags=["--dry-run"])[0], 0)
        self.assertEqual(self.calls(), [])

    def test_failed_start_is_uncertain_and_does_not_fall_back(self):
        self.env["START_EXIT"] = "1"
        code, result = self.invoke(self.delivery())
        self.assertEqual((code, result["handled"]), (3, "uncertain"))
        self.assertEqual(result["thread_id"], "old-thread")
        self.assertNotIn("settle_old_thread", result)
        self.assertEqual(len(self.calls()), 2)

    def test_failed_send_is_uncertain_and_does_not_fall_back(self):
        self.env["SEND_EXIT"] = "1"
        data = self.delivery()
        data["ask"].update(resume_mode="same_thread", message="Use my plan.")
        code, result = self.invoke(data)
        self.assertEqual((code, result["handled"]), (3, "uncertain"))
        self.assertEqual(result["thread_id"], "old-thread")
        self.assertEqual(result["decision"], "same_thread_message")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["argv"], ["thread", "send", "old-thread", "-"])

    def test_send_exceptions_are_uncertain(self):
        data = self.delivery()
        data["ask"].update(resume_mode="same_thread", message="Use my plan.")
        for error in (subprocess.TimeoutExpired("t3", 60), OSError("send failed"),
                      RuntimeError("unexpected"), ValueError("unexpected"), RecursionError()):
            with self.subTest(error=type(error).__name__):
                code, result, attempts = self.invoke_fault(data, ["thread", "send"], error)
                self.assertEqual((code, result["handled"]), (3, "uncertain"))
                self.assertEqual(result["thread_id"], "old-thread")
                self.assertEqual(result["decision"], "same_thread_message")
                self.assertEqual(len(attempts), 1)

    def test_same_thread_dry_run_prints_prompt_without_t3_calls(self):
        data = self.delivery()
        data["ask"].update(resume_mode="same_thread", message="Use my plan.")
        code, result = self.invoke(data, flags=["--dry-run"])
        self.assertEqual((code, result["handled"]), (0, True))
        self.assertEqual(result["decision"], "same_thread_message")
        self.assertIn('"thread", "send", "old-thread", "-"', result["detail"])
        self.assertIn('Use my plan.\nAnswers: {"next_step":"Report the result."}', result["detail"])
        self.assertEqual(self.calls(), [])

    def test_start_exceptions_are_uncertain(self):
        for error in (subprocess.TimeoutExpired("t3", 60), OSError("launch failed"),
                      RuntimeError("unexpected"), ValueError("unexpected"), RecursionError()):
            with self.subTest(error=type(error).__name__):
                self.reset_calls()
                code, result, attempts = self.invoke_fault(self.delivery(), ["thread", "start"], error)
                self.assertEqual((code, result["handled"]), (3, "uncertain"))
                self.assertEqual(result["thread_id"], "old-thread")
                self.assertNotIn("settle_old_thread", result)
                self.assertEqual(len(attempts), 2)

    def test_exceptions_before_start_allow_send_fallback(self):
        code, result, attempts = self.invoke_fault(self.delivery(), home_error=True)
        self.assertEqual((code, result["handled"]), (2, False))
        self.assertEqual(len(attempts), 1)
        for error in (subprocess.TimeoutExpired("t3", 60), RuntimeError("unexpected"), OSError()):
            code, result, attempts = self.invoke_fault(self.delivery(), ["thread", "show"], error)
            self.assertEqual((code, result["handled"]), (2, False))
            self.assertEqual(len(attempts), 1)

    def test_model_missing_or_invalid_does_not_start(self):
        for model in ('{}', json.dumps({"roles": {"planning": {"order": []}}}), 'not JSON', None):
            self.reset_calls()
            if model is None:
                self.models.unlink()
            else:
                self.models.write_text(model)
            self.assertEqual(self.invoke(self.delivery())[0], 10)
            self.assertEqual(len(self.calls()), 1)

    def test_mapping_renames_resolution_field(self):
        mapping = json.loads((ROOT / "config/ask-handoff-fields.json").read_text())
        mapping["fields"]["resolution"] = "answer_resolution"
        path = self.root / "fields.json"
        path.write_text(json.dumps(mapping))
        self.env["ATOLL_ASK_FIELDS_FILE"] = str(path)
        data = self.delivery()
        del data["ask"]["resolution"]
        data["ask"]["answer_resolution"] = "settle"
        self.assertEqual(self.invoke(data), (0, {
            "handled": True, "decision": "settle", "settle_thread": "old-thread"}))
        self.assertEqual(self.calls(), [])
        data["ask"]["answer_resolution"] = "unknown"
        self.assertEqual(self.invoke(data)[0], 2)

    def test_mapping_renames_message_field(self):
        mapping = json.loads((ROOT / "config/ask-handoff-fields.json").read_text())
        mapping["fields"]["message"] = "answer_comment"
        path = self.root / "fields.json"
        path.write_text(json.dumps(mapping))
        self.env["ATOLL_ASK_FIELDS_FILE"] = str(path)
        for mode in ("fresh", "same_thread"):
            self.reset_calls()
            data = self.delivery()
            data["ask"].update(resume_mode=mode, answer_comment="Use my revised plan.", message=42)
            self.assertEqual(self.invoke(data)[0], 0)
            self.assertIn("Use my revised plan.", self.calls()[-1]["stdin"])
            self.reset_calls()
            data["ask"]["answer_comment"] = 42
            self.assertEqual(self.invoke(data)[0], 2)
            self.assertEqual(self.calls(), [])

    def test_mapping_renames_all_fields_and_enums(self):
        mapping = json.loads((ROOT / "config/ask-handoff-fields.json").read_text())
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

        data = self.delivery()
        data["ask"]["answers"] = [{"question_id": "q", "option": {"arbitrary": [None, 1]}}]
        code, result = self.invoke(translate(data))
        self.assertEqual((code, result["new_handled"]), (0, True))
        self.assertEqual(result["new_settle_old_thread"], "old-thread")
        self.assertEqual(len(self.calls()), 2)
        self.reset_calls()
        data["ask"]["resolution"] = "settle"
        self.assertEqual(self.invoke(translate(data)), (0, {
            "new_handled": True, "new_decision": "new_settle", "new_settle_thread": "old-thread"}))
        data["ask"]["answers"] = {"question_id": "q", "option": "yes"}
        self.assertEqual(self.invoke(translate(data))[0], 2)
        self.assertEqual(self.calls(), [])

    def test_invalid_mapping_fails_closed(self):
        path = self.root / "fields.json"
        self.env["ATOLL_ASK_FIELDS_FILE"] = str(path)
        for contents in ('{}', 'not JSON', '[' * 10000 + '0' + ']' * 10000, None):
            if contents is None:
                path.unlink()
            else:
                path.write_text(contents)
            code, result = self.invoke(self.delivery())
            self.assertEqual((code, result["handled"]), (2, False))
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
