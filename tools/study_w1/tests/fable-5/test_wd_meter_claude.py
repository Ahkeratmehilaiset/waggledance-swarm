"""Synthetic only. No account, no CLI, no real session log, no network.

Run from any directory:
    python -I -B tests/fable-5/test_wd_meter_claude.py
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import wd_meter_claude as m  # noqa: E402
import make_fixtures as gen  # noqa: E402

FIX = os.path.join(HERE, "fixtures")
with open(os.path.join(HERE, "expected.json"), encoding="utf-8") as _f:
    EXPECTED = json.load(_f)
VER = EXPECTED["expect_cli_version"]
MARKER = EXPECTED["marker"]


def run_fixture(name):
    exp = EXPECTED["fixtures"][name]
    paths = [os.path.join(FIX, n) for n in exp["logs"]]
    model = None
    if "--expect-model" in exp["args"]:
        model = exp["args"][exp["args"].index("--expect-model") + 1]
    return exp, m.meter_logs(paths, VER, expect_model=model)


class FixtureSet(unittest.TestCase):
    def test_fixtures_on_disk_are_the_generated_ones(self):
        files, exp = gen.build()
        self.assertEqual(sorted(os.listdir(FIX)), sorted(files))
        for name, text in files.items():
            with open(os.path.join(FIX, name), "rb") as f:
                self.assertEqual(f.read(), text.encode("utf-8"), name)
        self.assertEqual(exp, EXPECTED["fixtures"])

    def test_both_kinds_are_present(self):
        kinds = [e["status"] for e in EXPECTED["fixtures"].values()]
        self.assertEqual(kinds.count("ok"), 7)
        self.assertEqual(kinds.count("unknown"), 34)


class EveryFixture(unittest.TestCase):
    def test_each_fixture_gives_the_expected_result(self):
        for name in sorted(EXPECTED["fixtures"]):
            with self.subTest(fixture=name):
                exp, got = run_fixture(name)
                self.assertEqual(got["status"], exp["status"])
                self.assertEqual(got["reasons"], exp["reasons"])
                if exp["status"] == "ok":
                    self.assertEqual(got["calls_counted"], exp["calls_counted"])
                    for key, value in exp["totals"].items():
                        self.assertEqual(got["native"][key], value, key)
                    t = exp["totals"]
                    all_in = (t["input_tokens"] + t["cache_creation_input_tokens"]
                              + t["cache_read_input_tokens"])
                    self.assertEqual(got["usage"], {
                        "input_tokens": all_in,
                        "output_tokens": t["output_tokens"],
                        "total_tokens": all_in + t["output_tokens"]})
                    self.assertEqual(got["reason"], "ok")
                else:
                    # An unknown run carries no number anywhere a sum could use.
                    self.assertIsNone(got["usage"])
                    self.assertIsNone(got["native"])
                    self.assertIsNone(got["calls_counted"])
                    self.assertTrue(got["reason"])

    def test_unknown_is_never_zero(self):
        for name, exp in EXPECTED["fixtures"].items():
            if exp["status"] != "unknown":
                continue
            _, got = run_fixture(name)
            text = json.dumps({k: got[k] for k in ("usage", "native", "calls_counted")})
            self.assertNotIn("0", text, name)


class NamedTraps(unittest.TestCase):
    def test_repeated_rows_are_counted_once(self):
        exp, got = run_fixture("t02_repeated_rows_per_message_id")
        self.assertEqual(got["detail"]["usage_rows"], exp["usage_rows"])
        self.assertEqual(got["detail"]["duplicate_rows_folded"], exp["duplicate_rows_folded"])
        self.assertLess(got["native"]["output_tokens"], exp["naive_row_sum_output_tokens"])
        _, plain = run_fixture("t01_normal_one_row_per_call")
        self.assertEqual(got["usage"], plain["usage"])

    def test_thinking_is_reported_but_not_added(self):
        _, got = run_fixture("t01_normal_one_row_per_call")
        n = got["native"]
        self.assertGreater(n["thinking_tokens"], 0)
        self.assertEqual(got["usage"]["output_tokens"], n["output_tokens"])
        self.assertEqual(got["usage"]["total_tokens"],
                         n["input_tokens"] + n["cache_creation_input_tokens"]
                         + n["cache_read_input_tokens"] + n["output_tokens"])

    def test_started_call_without_usage_is_unknown(self):
        _, got = run_fixture("t11_call_started_without_usage_row")
        self.assertEqual(got["reasons"], ["started_call_without_usage"])
        self.assertEqual(got["detail"]["request_start_rows"], 4)
        self.assertEqual(got["detail"]["distinct_messages"], 3)

    def test_content_never_reaches_the_result(self):
        for name in sorted(EXPECTED["fixtures"]):
            exp, got = run_fixture(name)
            self.assertNotIn(MARKER, json.dumps(got), name)
        with open(os.path.join(FIX, "t04_content_is_never_emitted.jsonl"), "rb") as f:
            raw = f.read()
        self.assertIn(MARKER.encode(), raw)
        for line in raw.splitlines():
            self.assertNotIn(MARKER, json.dumps(m._parse_line(line)))

    def test_session_split_over_two_files_is_summed(self):
        exp, got = run_fixture("t05_session_in_two_files")
        self.assertEqual(len(got["sources"]), 2)
        self.assertEqual(got["calls_counted"], 3)

    def test_same_file_given_twice_is_refused(self):
        p = os.path.join(FIX, "t01_normal_one_row_per_call.jsonl")
        got = m.meter_logs([p, p], VER)
        self.assertEqual(got["reasons"], ["request_link_conflict"])
        self.assertIsNone(got["usage"])

    def test_file_order_does_not_change_the_result(self):
        exp = EXPECTED["fixtures"]["t05_session_in_two_files"]
        paths = [os.path.join(FIX, n) for n in exp["logs"]]
        a = m.meter_logs(paths, VER)
        b = m.meter_logs(paths[::-1], VER)
        self.assertEqual(a["usage"], b["usage"])
        self.assertEqual(a["native"], b["native"])

    def test_sources_are_bound_by_digest(self):
        _, got = run_fixture("t01_normal_one_row_per_call")
        src = got["sources"][0]
        with open(src["path"], "rb") as f:
            blob = f.read()
        import hashlib
        self.assertEqual(src["sha256"], hashlib.sha256(blob).hexdigest())
        self.assertEqual(src["bytes"], len(blob))


class Expectations(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(FIX, "t01_normal_one_row_per_call.jsonl")

    def test_wrong_expected_version_is_refused(self):
        got = m.meter_logs([self.path], "0.0.0")
        self.assertEqual(got["reasons"], ["cli_version_mismatch"])
        self.assertIsNone(got["usage"])

    def test_wrong_expected_model_is_refused(self):
        got = m.meter_logs([self.path], VER, expect_model="another-model")
        self.assertEqual(got["reasons"], ["model_mismatch"])

    def test_right_expected_model_is_accepted(self):
        got = m.meter_logs([self.path], VER, expect_model=gen.MODEL)
        self.assertEqual(got["status"], "ok")
        self.assertEqual(got["model"], gen.MODEL)

    def test_wrong_expected_session_is_refused(self):
        got = m.meter_logs([self.path], VER, expect_session_id="some-other-session")
        self.assertEqual(got["reasons"], ["session_mismatch"])

    def test_right_expected_session_is_accepted(self):
        got = m.meter_logs([self.path], VER, expect_session_id=gen.SID)
        self.assertEqual(got["status"], "ok")
        self.assertEqual(got["session_id"], gen.SID)

    def test_no_log_given_is_unknown(self):
        self.assertEqual(m.meter_logs([], VER)["reasons"], ["log_unreadable"])

    def test_windows_line_ends_are_read(self):
        with open(self.path, "rb") as f:
            blob = f.read().replace(b"\n", b"\r\n")
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "crlf.jsonl")
            with open(p, "wb") as f:
                f.write(blob)
            got = m.meter_logs([p], VER)
        self.assertEqual(got["status"], "ok")

    def test_not_utf8_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bad.jsonl")
            with open(p, "wb") as f:
                f.write(b"\xff\xfe{}\n")
            got = m.meter_logs([p], VER)
        self.assertEqual(got["reasons"], ["invalid_line"])


class SupervisorContract(unittest.TestCase):
    """parse_claude has the form of the supervisor's parse_codex: dict or None."""

    def rows(self, name):
        with open(os.path.join(FIX, name + ".jsonl"), "rb") as f:
            return [m._parse_line(line) for line in f.read().splitlines()]

    def test_ok_gives_three_counts(self):
        got = m.parse_claude(self.rows("t02_repeated_rows_per_message_id"), VER)
        self.assertEqual(sorted(got), ["input_tokens", "output_tokens", "total_tokens"])
        self.assertEqual(got["total_tokens"], got["input_tokens"] + got["output_tokens"])

    def test_unknown_gives_none(self):
        for name in ("t10_error_row_with_zero_usage", "t11_call_started_without_usage_row",
                     "t12_unknown_usage_field", "t15_repeated_rows_disagree"):
            self.assertIsNone(m.parse_claude(self.rows(name), VER), name)
        for junk in ([], [None], [{}], [{"type": 5}], "text", [{"type": "assistant"}]):
            self.assertIsNone(m.parse_claude(junk, VER), repr(junk))

    def test_internal_error_gives_none(self):
        self.assertIsNone(m.parse_claude(5, VER))

    def test_loader_feeds_the_parser_and_refuses_bad_files(self):
        import functools
        parse = functools.partial(m.parse_claude, expect_cli_version=VER)
        good = m.load_claude_events([os.path.join(FIX, "t02_repeated_rows_per_message_id.jsonl")])
        self.assertEqual(parse(good)["total_tokens"],
                         m.meter_logs([os.path.join(FIX, "t02_repeated_rows_per_message_id.jsonl")],
                                      VER)["usage"]["total_tokens"])
        self.assertNotIn(MARKER, json.dumps(good))
        for name in ("t17_last_line_cut_off", "t29_same_key_twice_in_one_object",
                     "t33_blank_line_inside", "t35_not_a_number"):
            self.assertIsNone(m.load_claude_events([os.path.join(FIX, name + ".jsonl")]), name)
        self.assertIsNone(m.load_claude_events([os.path.join(FIX, "no-such-file.jsonl")]))
        self.assertIsNone(m.load_claude_events([]))


class CommandLine(unittest.TestCase):
    def call(self, *args):
        return subprocess.run([sys.executable, "-I", "-B", os.path.join(ROOT, "wd_meter_claude.py")]
                              + list(args), capture_output=True, text=True, timeout=120)

    def test_exit_codes(self):
        ok = self.call("--log", os.path.join(FIX, "t01_normal_one_row_per_call.jsonl"),
                       "--expect-cli-version", VER)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["status"], "ok")
        bad = self.call("--log", os.path.join(FIX, "t10_error_row_with_zero_usage.jsonl"),
                        "--expect-cli-version", VER)
        self.assertEqual(bad.returncode, 2)
        self.assertIsNone(json.loads(bad.stdout)["usage"])
        self.assertEqual(self.call("--log", "x").returncode, 3)

    def test_out_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "row.json")
            got = self.call("--log", os.path.join(FIX, "t01_normal_one_row_per_call.jsonl"),
                            "--expect-cli-version", VER, "--out", out)
            self.assertEqual(got.returncode, 0, got.stderr)
            self.assertEqual(got.stdout, "")
            with open(out, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["status"], "ok")


class NoOutsideCode(unittest.TestCase):
    def test_only_standard_library_is_imported(self):
        import ast
        with open(os.path.join(ROOT, "wd_meter_claude.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertEqual(names, {"argparse", "hashlib", "json", "sys"})

    def test_no_network_or_process_calls(self):
        with open(os.path.join(ROOT, "wd_meter_claude.py"), encoding="utf-8") as f:
            text = f.read()
        for word in ("socket", "urllib", "http.client", "subprocess", "os.system", "requests"):
            self.assertNotIn("import " + word, text)


if __name__ == "__main__":
    unittest.main(verbosity=1)
