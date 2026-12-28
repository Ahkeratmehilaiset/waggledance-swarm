"""Synthetic four-vendor reconciliation against frozen Stage 0 adapters."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

HERE = Path(__file__).resolve().parents[2] / "tools" / "study_w1_c4"
ROOT = HERE.parent / "study_w1"


def events(v, sid, i):
    if v == "codex":
        def counts(n):
            return dict(input_tokens=10*n, output_tokens=3*n, total_tokens=13*n,
                        cached_input_tokens=2*n, reasoning_output_tokens=n)
        return [dict(type="event_msg", payload=dict(type="token_count",
                info=dict(total_token_usage=counts(i+1), last_token_usage=counts(1))))]
    if v == "grok":
        return [dict(msg="shell.turn.inference_done", sid=sid, loop_index=i,
                     prompt_tokens=10*(i+1), cached_prompt_tokens=2,
                     completion_tokens=2, reasoning_tokens=1, model_elapsed_ms=1)]
    if v == "gemini":
        return [dict(type="PLANNER_RESPONSE", model="fixture", status="DONE",
                     step_index=i, input_tokens=8, cache_read_tokens=2, output_tokens=3)]
    cache = dict(ephemeral_1h_input_tokens=1, ephemeral_5m_input_tokens=0)
    counts = dict(input_tokens=7, cache_creation_input_tokens=1,
                  cache_read_input_tokens=2, output_tokens=3, cache_creation=cache)
    usage = dict(counts, output_tokens_details=dict(thinking_tokens=1),
                 server_tool_use=dict(web_search_requests=0, web_fetch_requests=0),
                 service_tier="standard", inference_geo="not_available", speed="standard",
                 fallback_credit=None, iterations=[dict(counts, type="message")])
    ref = f"{sid}-{i}"
    return [dict(type="api-request", sessionId=sid, version="1", id=ref),
            dict(type="assistant", sessionId=sid, version="1", requestRef=ref,
                 message=dict(id=ref, model="fixture", usage=usage, stop_reason="end_turn"))]


def fixture():
    pins, attempts = {}, []
    for vendor in ("codex", "claude", "gemini", "grok"):
        pin = dict(account="fake-"+vendor, model="fixture", version="1")
        pins[vendor] = pin
        total = 100
        for n, outcome in enumerate(("ok", "retry", "ok", "over_cap", "killed")):
            scenario = ("normal", "retry", "retry", "over_cap", "kill")[n]
            sid = f"{vendor}-{n}"
            rounds = []
            for i in range(2):
                start = n*100 + 10*i
                def sample(at, value):
                    return dict(account=pin["account"], session=sid, at_ms=at, tokens=value)
                rounds.append(dict(before=sample(start, total), after=sample(start+9, total+13),
                                   start_ms=start+1, stop_ms=start+8, exclusive=True, settled=True,
                                   events=events(vendor, sid, i)))
                total += 13
            attempts.append(dict(pin, vendor=vendor, scenario=scenario, attempt=int(n == 2),
                                 session=sid, outcome=outcome, rounds=rounds,
                                 limit_ms=(16 if n == 3 else 17 if n == 4 else 20)))
    return dict(schema="wd.study.c4.synthetic.v1", synthetic=True, pins=pins, attempts=attempts)


class C4(unittest.TestCase):
    def run_cli(self, value, code=2):
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        proc = subprocess.run([sys.executable, "-I", "-B", "-S", str(HERE/"wd_study_c4.py"),
                               "--adapter-root", str(ROOT)], input=data, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, code, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertFalse(result["live_authorized"])
        if code:
            self.assertEqual(result["status"], "unknown")
            self.assertIsNone(result["total_tokens"])
        return result

    def test_supervisor_cutoff_and_token_overrun_are_separate(self):
        import runpy
        supervisor = runpy.run_path(str(ROOT / "wd_study_meter.py"))["Supervisor"]
        for vendor in fixture()["pins"]:
            for mode in ("normal", "over_cap", "unknown_at_cutoff"):
                with self.subTest(vendor=vendor, mode=mode):
                    clock = [0]
                    pins = {vendor: ("fixture", "1")}
                    sid = vendor + "-synthetic"
                    meter = supervisor(100, pins, budget_ms=20, clock=lambda: clock[0])
                    attempt = dict(task_id="fixture", arm="A1", slot=0, pass_index=0,
                                   attempt=0, session_id=sid, vendor=vendor, model="fixture",
                                   version="1", account=vendor, exclusive=True,
                                   worst_case=12 if mode == "over_cap" else 20)
                    import functools
                    parse = runpy.run_path(str(ROOT / {
                        "codex": "wd_study_meter.py", "grok": "wd_meter_grok.py",
                        "claude": "wd_meter_claude.py", "gemini": "wd_meter_gemini.py"
                    }[vendor]))["parse_" + vendor]
                    if vendor == "claude":
                        parse = functools.partial(parse, expect_cli_version="1",
                                                  expect_model="fixture", expect_session_id=sid)
                    if vendor == "gemini":
                        parse = functools.partial(parse, expected_model="fixture")
                    meter.parsers[vendor] = parse
                    deadline = meter.begin(**attempt)
                    expired = []
                    cutoff = mode == "unknown_at_cutoff"
                    clock[0] = deadline if cutoff else 5
                    meter.expire(expired.append)
                    self.assertEqual(expired, [sid] if cutoff else [])
                    meter.stop(sid)
                    row = meter.finish(sid, events(vendor, sid, 0), None if cutoff else 13)
                    self.assertEqual(row["status"], "unknown" if cutoff else "ok", row)
                    self.assertEqual(meter.stopped, mode != "normal")
                    if mode == "over_cap":
                        self.assertIn(":overrun+1", row["reason"])
                    if mode != "normal":
                        with self.assertRaises(ValueError):
                            meter.begin(**dict(attempt, session_id=sid+"-next", task_id="other"))

    def test_exact(self):
        r = self.run_cli(fixture(), 0)
        self.assertEqual(r["status"], "synthetic_match")
        self.assertEqual(r["total_tokens"], 520)
        self.assertEqual(r["vendor_totals"], dict.fromkeys(("codex","claude","gemini","grok"), 130))
        self.assertEqual(len(r["checks"]), 40)
        self.assertTrue(all(c["delta"] == c["meter"] == 13 for c in r["checks"]))

    def test_reject(self):
        for name, change in (
            ("missing vendor", lambda a: a.__delitem__(slice(15,None))),
            ("missing retry", lambda a: a.pop(2)),
            ("duplicate", lambda a: a.append(a[0])),
            ("wrong outcome", lambda a: a[3].update(outcome="ok")),
            ("bad cutoff", lambda a: a[4].update(limit_ms=100)),
            ("one round", lambda a: a[-1]["rounds"].pop()),
            ("session reuse", lambda a: a[2].update(session=a[1]["session"])),
            ("version", lambda a: a[1].update(version="2")),
            ("model", lambda a: a[10]["rounds"][0]["events"][0].update(model="other")),
            ("unsettled kill", lambda a: a[4]["rounds"][1].update(settled=False)),
            ("shared", lambda a: a[0]["rounds"][0].update(exclusive=1)),
            ("bool counter", lambda a: a[0]["rounds"][0]["before"].update(tokens=True)),
            ("wrong account", lambda a: a[0]["rounds"][1]["after"].update(account="x")),
            ("wrong session", lambda a: a[-1]["rounds"][0]["events"][0].update(sid="x")),
            ("overlap", lambda a: a[0]["rounds"][1]["before"].update(at_ms=5)),
            ("outside", lambda a: a[0]["rounds"][0].update(stop_ms=10)),
            ("counter gap", lambda a: a[1]["rounds"][0]["before"].update(tokens=200)),
            ("unknown usage", lambda a: a[5]["rounds"][0]["events"].pop()),
            ("invalid codex", lambda a: a[0]["rounds"][0]["events"][0].update(extra=True)),
            ("duplicate loop", lambda a: a[15]["rounds"][1]["events"][0].update(loop_index=0)),
            ("sum prompts", lambda a: a[-1]["rounds"][1]["after"].update(tokens=240)),
        ):
            with self.subTest(case=name):
                doc = fixture()
                change(doc["attempts"])
                self.run_cli(doc)

    def test_compensating_errors(self):
        doc = fixture()
        r1, r2 = doc["attempts"][15]["rounds"]
        r1["after"]["tokens"] = r2["before"]["tokens"] = 114
        result = self.run_cli(doc)
        self.assertEqual(result["reason"], "delta_mismatch")
        self.assertEqual(result["failed_at"], dict(row=15, vendor="grok", scenario="normal", attempt=0, round=0))
        self.assertEqual(len(result["checks"]), 30)

    def test_gemini_metadata_excludes_transcript_fields(self):
        for kind, key in (("PLANNER_RESPONSE", "content"), ("PLANNER_RESPONSE", "thinking"),
                          ("PLANNER_RESPONSE", "tool_calls"), ("CHECKPOINT", "content")):
            with self.subTest(kind=kind, key=key):
                doc = fixture()
                event = doc["attempts"][10]["rounds"][1]["events"][0]
                event["type"] = kind
                self.run_cli(doc, 0)
                event[key] = "SYNTHETIC-TRANSCRIPT-CANARY"
                result = self.run_cli(doc)
                self.assertEqual(result["reason"], "non_metadata")
                self.assertNotIn("SYNTHETIC-TRANSCRIPT-CANARY", json.dumps(result))

    def test_unknown_stops_each_vendor(self):
        for i in (0, 5, 10, 15):
            doc = fixture()
            doc["attempts"][i]["rounds"][0]["events"][-1]["unexpected"] = "PRIVATE-MARKER"
            result = self.run_cli(doc)
            self.assertEqual(result["failed_at"]["row"], i)
            self.assertEqual(len(result["checks"]), 2*i)
            self.assertNotIn("PRIVATE-MARKER", json.dumps(result))

    def test_invalid_json_and_non_synthetic(self):
        valid = json.dumps(fixture()).encode()
        duplicate = valid.replace(b'"synthetic": true', b'"synthetic": false, "synthetic": true')
        self.assertEqual(self.run_cli(duplicate)["reason"], "duplicate_key")
        for raw in (b'{"a":NaN}', b'[]', b'\xff', dict(fixture(), synthetic=False)):
            self.run_cli(raw)


class FrozenInventory(unittest.TestCase):
    def test_driver_bytes(self):
        import hashlib
        root = Path(__file__).resolve().parents[2]
        folder = root / "tools/study_w1_c4"
        doc = json.loads((folder / "MANIFEST-C4.json").read_bytes())
        expected = [folder / ".gitattributes", folder / "wd_study_c4.py", Path(__file__).resolve()]
        self.assertIs(doc["synthetic_only"], True)
        self.assertIs(doc["live_authorized"], False)
        self.assertEqual(doc["sha256"], {
            p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in expected
        })


if __name__ == "__main__":
    unittest.main()
