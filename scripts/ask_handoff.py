"""Shared strict input parsing for the optional local Atoll ask hooks."""
import argparse
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
REPO_PATTERN = r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+"
SCRIPT_PATTERN = r"[a-z0-9][a-z0-9-]{0,63}"


def object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def bad_constant(_value):
    raise ValueError("non-finite JSON number")


def parse_json(text):
    return json.loads(text, object_pairs_hook=object_pairs, parse_constant=bad_constant)


def load_json(path):
    return parse_json(Path(path).read_text(encoding="utf-8"))


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def arguments():
    parser = Parser(description=__doc__)
    parser.add_argument("--file", help="Read JSON from this file instead of stdin")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def payload(args):
    data = load_json(args.file) if args.file else parse_json(sys.stdin.read())
    require(isinstance(data, dict), "payload must be an object")
    return data


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def string(value):
    return isinstance(value, str) and bool(value.strip())


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


class Contract:
    def __init__(self, path=None):
        default = ROOT / "config/ask-handoff-fields.json"
        self.mapping = load_json(path or os.environ.get("ATOLL_ASK_FIELDS_FILE", default))
        require(isinstance(self.mapping, dict), "field mapping must be an object")
        schema = load_json(default)
        require(set(self.mapping) == set(schema), "invalid field mapping sections")
        for section in ("fields", "statuses", "resume_modes", "action_types",
                        "merge_methods", "harnesses"):
            values = self.mapping.get(section)
            require(isinstance(values, dict) and bool(values), "invalid field mapping section")
            require(set(values) == set(schema[section]), "invalid field mapping keys")
            require(all(string(v) for v in values.values()), "invalid mapped name")
            require(len(set(values.values())) == len(values), "duplicate mapped name")

    def key(self, semantic):
        return self.mapping["fields"][semantic]

    def value(self, section, semantic):
        return self.mapping[section][semantic]

    def get(self, data, semantic, default=None):
        return data.get(self.key(semantic), default)

    def has(self, data, semantic):
        return self.key(semantic) in data

    def output(self, **values):
        print(json.dumps({self.key(k): v for k, v in values.items()},
                         separators=(",", ":"), ensure_ascii=True))

    def answers(self, value):
        if isinstance(value, dict):
            require(set(value) != {self.key("question_id"), self.key("option")},
                    "single answer entry must be in a list")
            require(all(string(k) for k in value), "invalid answer question id")
            return value
        require(isinstance(value, list), "answers must be an object or list")
        result = {}
        for answer in value:
            require(isinstance(answer, dict) and set(answer) == {
                self.key("question_id"), self.key("option")}, "invalid answer entry")
            question, option = self.get(answer, "question_id"), self.get(answer, "option")
            require(string(question), "invalid answer question id")
            require(question not in result, "duplicate answer question id")
            result[question] = option
        return result


def output(contract, **values):
    """Use standard wire names when no valid mapping could be loaded."""
    if contract is None:
        print(json.dumps(values, separators=(",", ":"), ensure_ascii=True))
    else:
        contract.output(**values)


def allowlist():
    """The local policy schema is fixed, separate from the Atoll wire mapping."""
    try:
        data = load_json(os.environ.get("ATOLL_ASK_STANDING_OKS", ROOT / "config/standing-oks.json"))
        require(isinstance(data, dict) and set(data) == {"merge_pr", "run_script"}, "invalid policy")
        merge, script = data["merge_pr"], data["run_script"]
        require(isinstance(merge, dict) and set(merge) == {"repos"}, "invalid merge policy")
        require(isinstance(script, dict) and set(script) == {"scripts"}, "invalid script policy")
        repos, scripts = merge["repos"], script["scripts"]
        require(isinstance(repos, list) and all(matches(REPO_PATTERN, r) for r in repos), "invalid repos")
        require(len(set(repos)) == len(repos), "duplicate repo")
        require(isinstance(scripts, dict), "invalid scripts")
        require(all(matches(SCRIPT_PATTERN, n) and isinstance(p, str)
                    and Path(p).is_absolute() and "\x00" not in p
                    for n, p in scripts.items()), "invalid script entry")
        return repos, scripts
    except (OSError, ValueError, TypeError):
        return [], {}


def fenced(label, value):
    """A data value cannot close its own fence, even with embedded backticks."""
    runs = re.findall(r"`+", value)
    fence = "`" * max(3, 1 + max((len(run) for run in runs), default=0))
    return f"{label} (untrusted data):\n{fence}\n{value}\n{fence}"
