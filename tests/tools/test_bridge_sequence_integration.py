"""Portable integration regression tests for observer + combined3 preflight stack.

Uses direct imports from tools only, with in-process injected fences and
fail-closed guards forbidding real OS mutexes and child process launches.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from tools import bridge_accepted_queue_preflight as preflight
from tools import bridge_watermark as watermark
from tools import bridge_writer_sequence as observer


def _make_local_fences():
    pub_lock = threading.Lock()
    app_lock = threading.Lock()

    @contextmanager
    def pub():
        with pub_lock:
            yield

    @contextmanager
    def app():
        with app_lock:
            yield

    return pub, app


def _forbid_mutex(*_args, **_kwargs):
    raise AssertionError("real OS mutex creation is forbidden in offline tests")


def _forbid_child(*_args, **_kwargs):
    raise AssertionError("child process launch is forbidden in offline tests")


def _write_seq_entry(
    folder: Path,
    gen: str,
    num: int,
    wal_id: str,
    digest: str,
    *,
    delivered: bool = True,
) -> None:
    raw = f"wd-seq-v1|{gen}|{num}|{wal_id}|{digest}\n".encode("ascii")
    csum = hashlib.sha256(raw).hexdigest().encode("ascii") + b"\n"
    stem = folder / f"{num:019d}"
    stem.with_suffix(".counter").write_bytes(csum)
    stem.with_suffix(".accepted").write_bytes(raw)
    if delivered:
        stem.with_suffix(".delivered").write_bytes(raw)


class BridgeSequenceIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bridge-seq-int-")
        self.root = Path(self._tmp.name) / "bridge"
        self.shared = self.root / "shared"
        self.shared.mkdir(parents=True)
        self.events = self.shared / "events.jsonl"
        self.history_bytes = b'{"seq":1}\n{"seq":2}\n'
        self.events.write_bytes(self.history_bytes)
        self.history_sha = hashlib.sha256(self.history_bytes).hexdigest()

        self.gen1 = "a" * 64
        self.gen2 = "b" * 64
        self.wal1 = "1" * 32
        self.wal2 = "2" * 32
        self.wal3 = "3" * 32
        self.old_unrelated_wal = "e" * 32
        self.wal1_bytes = b'{"seq":1}\n'
        self.wal2_bytes = b'{"seq":2}\n'
        self.wal3_bytes = b'{"seq":3}\n'
        self.wal1_sha = hashlib.sha256(self.wal1_bytes).hexdigest()
        self.wal2_sha = hashlib.sha256(self.wal2_bytes).hexdigest()
        self.wal3_sha = hashlib.sha256(self.wal3_bytes).hexdigest()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _init_accepted_v1(self) -> Path:
        queue = self.root / "spool" / "accepted-v1"
        for sub in ("ready", "pending", "quarantine", "replayed"):
            (queue / sub).mkdir(parents=True, exist_ok=True)
        return queue

    def _init_ordered_journal(self, gen: str, *, entries: int = 2) -> Path:
        queue = self._init_accepted_v1()
        folder = self.root / "spool" / "sequence-v1" / gen
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "genesis").write_bytes((gen + "\n").encode("ascii"))
        specs = (
            (1, self.wal1, self.wal1_bytes, self.wal1_sha),
            (2, self.wal2, self.wal2_bytes, self.wal2_sha),
            (3, self.wal3, self.wal3_bytes, self.wal3_sha),
        )
        for num, wid, raw_bytes, sha in specs[:entries]:
            _write_seq_entry(folder, gen, num, wid, sha, delivered=True)
            (queue / "replayed" / f"bridge-wal-v1-{wid}.jsonl").write_bytes(raw_bytes)
        return folder

    def _call_preflight(self, *, env_mapping: dict[str, str] | None = None):
        pub, _ = _make_local_fences()
        env_obj = {} if env_mapping is None else dict(env_mapping)
        with (
            mock.patch.object(preflight.os, "environ", env_obj),
            mock.patch.object(preflight, "_bridge_queue_publication_lease", pub),
            mock.patch.object(preflight, "create_bridge_named_mutex", side_effect=_forbid_mutex),
            mock.patch.object(preflight.subprocess, "run", side_effect=_forbid_child),
        ):
            return preflight.check_accepted_queue_complete(
                bridge_root=self.root,
                events_path=self.events,
                runner=_forbid_child,
            )

    def _call_shadow(
        self,
        *,
        pin: str,
        accepted: int = 2,
        delivered: int = 2,
        min_seq: int = 1,
        on_capture=None,
    ):
        pub, app = _make_local_fences()
        beat = [1_000_000]

        def capture():
            beat[0] += 10
            if on_capture is not None:
                on_capture(beat[0])
            return watermark.Snapshot(
                generation=pin,
                identity="win-v1:1:2",
                eof=len(self.history_bytes),
                prefix_sha256=self.history_sha,
                accepted=accepted,
                delivered=delivered,
                epoch=1,
                ready=0,
                pending=0,
                unknown=0,
                heartbeat_ns=beat[0],
            )

        return watermark.shadow_sequence_read(
            self.root,
            capture,
            lambda _snap: iter([self.history_bytes]),
            pin=pin,
            expected_identity="win-v1:1:2",
            epoch=1,
            minimum_sequence=min_seq,
            now_ns=lambda: beat[0] + 5,
            max_age_ns=1_000,
            publication=pub,
            append=app,
        )

    def test_unordered_legacy_and_empty_env_via_mocked_mapping(self) -> None:
        # Pure unordered legacy with empty mocked env mapping -> preflight completes, observer holds.
        rep = self._call_preflight(env_mapping={})
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["complete"])
        self.assertIsNone(observer.observed_sequence(self.root, self.gen1, inventory_complete=True))

        # Empty-string WD_BRIDGE_SHADOW_GENERATION in mocked mapping still refuses fail-closed.
        rep_empty_val = self._call_preflight(env_mapping={"WD_BRIDGE_SHADOW_GENERATION": ""})
        self.assertFalse(rep_empty_val["ok"])
        self.assertEqual(rep_empty_val["decision"], "accepted_queue_ordered_unsupported")

        # Non-empty WD_BRIDGE_SHADOW_GENERATION without sequence-v1 dir refuses fail-closed.
        rep_set = self._call_preflight(env_mapping={"WD_BRIDGE_SHADOW_GENERATION": self.gen1})
        self.assertFalse(rep_set["ok"])
        self.assertEqual(rep_set["decision"], "accepted_queue_ordered_unsupported")

    def test_empty_and_nonempty_ordered_journal_with_generation_combinations(self) -> None:
        # Empty sequence-v1 directory (no generation subdir): preflight refuses, shadow holds.
        (self.root / "spool" / "sequence-v1").mkdir(parents=True)
        self._init_accepted_v1()
        rep_empty = self._call_preflight(env_mapping={})
        self.assertFalse(rep_empty["ok"])
        self.assertEqual(rep_empty["decision"], "accepted_queue_ordered_unsupported")
        self.assertFalse(self._call_shadow(pin=self.gen1, accepted=0, delivered=0, min_seq=0).observed)

        # Genesis-only empty journal (count=0): preflight refuses, observer returns 0.
        self._init_ordered_journal(self.gen1, entries=0)
        self.assertEqual(observer.observed_sequence(self.root, self.gen1, inventory_complete=True), 0)
        self.assertFalse(self._call_shadow(pin=self.gen1, accepted=0, delivered=0, min_seq=1).observed)
        self.assertTrue(self._call_shadow(pin=self.gen1, accepted=0, delivered=0, min_seq=0).observed)

        # Nonempty valid journal (gen1, 2 entries): preflight refuses, shadow observes gen1, holds gen2.
        self._init_ordered_journal(self.gen1, entries=2)
        rep_nonempty = self._call_preflight(env_mapping={})
        self.assertFalse(rep_nonempty["ok"])
        self.assertEqual(rep_nonempty["decision"], "accepted_queue_ordered_unsupported")

        seen = self._call_shadow(pin=self.gen1)
        self.assertTrue(seen.observed)
        self.assertEqual(seen.sequence, 2)
        self.assertFalse(seen.authorized)
        self.assertFalse(self._call_shadow(pin=self.gen2).observed)

        # Mixed generations (gen1 + gen2): both preflight refuses and shadow holds.
        (self.root / "spool" / "sequence-v1" / self.gen2).mkdir()
        self.assertEqual(
            self._call_preflight(env_mapping={})["decision"],
            "accepted_queue_ordered_unsupported",
        )
        self.assertFalse(self._call_shadow(pin=self.gen1).observed)

    def test_corrupt_vanished_and_unreadable_ordered_journal(self) -> None:
        folder = self._init_ordered_journal(self.gen1, entries=2)

        # Corrupt genesis: preflight refuses and shadow holds.
        (folder / "genesis").write_bytes(b"corrupt\n")
        self.assertEqual(
            self._call_preflight(env_mapping={})["decision"],
            "accepted_queue_ordered_unsupported",
        )
        self.assertFalse(self._call_shadow(pin=self.gen1).observed)
        (folder / "genesis").write_bytes((self.gen1 + "\n").encode("ascii"))

        # Vanished mid-shadow: genesis removed after first capture -> shadow holds.
        calls = [0]

        def vanish_on_second(_beat):
            calls[0] += 1
            if calls[0] == 2 and (folder / "genesis").exists():
                (folder / "genesis").unlink()

        self.assertFalse(self._call_shadow(pin=self.gen1, on_capture=vanish_on_second).observed)
        (folder / "genesis").write_bytes((self.gen1 + "\n").encode("ascii"))

        # Unreadable sequence-v1: preflight returns ordered_unreadable and observer returns None.
        real_lstat = os.lstat
        seq_root = self.root / "spool" / "sequence-v1"

        def deny_seq_lstat(path, *args, **kwargs):
            if Path(path) == seq_root:
                raise PermissionError("simulated unreadable sequence-v1")
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(preflight.os, "lstat", side_effect=deny_seq_lstat):
            rep_unreadable = self._call_preflight(env_mapping={})
        self.assertFalse(rep_unreadable["ok"])
        self.assertEqual(rep_unreadable["decision"], "accepted_queue_ordered_unreadable")

        with mock.patch.object(Path, "lstat", side_effect=PermissionError("unreadable")):
            self.assertIsNone(observer.observed_sequence(self.root, self.gen1, inventory_complete=True))

    def test_all_and_partial_pruned_replay_archives_still_observe_valid_sequence(self) -> None:
        self._init_ordered_journal(self.gen1, entries=3)
        replayed = self.root / "spool" / "accepted-v1" / "replayed"

        # Partial pruning: remove archives 1 and 3, keep archive 2 intact -> observes 3.
        (replayed / f"bridge-wal-v1-{self.wal1}.jsonl").unlink()
        (replayed / f"bridge-wal-v1-{self.wal3}.jsonl").unlink()
        self.assertEqual(observer.observed_sequence(self.root, self.gen1, inventory_complete=True), 3)

        # Full pruning: empty replayed/ still observes 3 per contract.
        (replayed / f"bridge-wal-v1-{self.wal2}.jsonl").unlink()
        self.assertEqual(observer.observed_sequence(self.root, self.gen1, inventory_complete=True), 3)

    def test_retained_unrelated_old_wal_refuses(self) -> None:
        self._init_ordered_journal(self.gen1, entries=2)
        queue = self.root / "spool" / "accepted-v1"
        old_leaf = f"bridge-wal-v1-{self.old_unrelated_wal}.jsonl"

        # Retained unrelated old WAL in replayed/ (outside current generation's seen set) -> refuses.
        old_replayed = queue / "replayed" / old_leaf
        old_replayed.write_bytes(b'{"legacy":true}\n')
        self.assertIsNone(observer.observed_sequence(self.root, self.gen1, inventory_complete=True))
        self.assertFalse(self._call_shadow(pin=self.gen1).observed)
        old_replayed.unlink()

        # Retained unrelated old WAL in ready/ or pending/ -> refuses.
        for sub in ("ready", "pending"):
            old_path = queue / sub / old_leaf
            old_path.write_bytes(b'{"legacy":true}\n')
            self.assertIsNone(observer.observed_sequence(self.root, self.gen1, inventory_complete=True))
            self.assertFalse(self._call_shadow(pin=self.gen1).observed)
            old_path.unlink()

        # Removing unrelated old WAL restores clean shadow observation.
        self.assertTrue(self._call_shadow(pin=self.gen1).observed)

    def test_pruned_archive_with_drifted_survivor_or_gap_holds(self) -> None:
        folder = self._init_ordered_journal(self.gen1, entries=3)
        replayed = self.root / "spool" / "accepted-v1" / "replayed"

        # Prune archive 1, tamper surviving archive 2 -> HOLD.
        (replayed / f"bridge-wal-v1-{self.wal1}.jsonl").unlink()
        wal2_path = replayed / f"bridge-wal-v1-{self.wal2}.jsonl"
        wal2_path.write_bytes(b'{"seq":2,"drifted":true}\n')
        self.assertIsNone(observer.observed_sequence(self.root, self.gen1, inventory_complete=True))
        wal2_path.write_bytes(self.wal2_bytes)

        # Missing .delivered (gap) even with pruned archive -> HOLD.
        (folder / f"{3:019d}.delivered").unlink()
        self.assertIsNone(observer.observed_sequence(self.root, self.gen1, inventory_complete=True))

    def test_task_observation_remains_strictly_advisory(self) -> None:
        self._init_ordered_journal(self.gen1, entries=2)
        with self.assertRaises(TypeError):
            watermark.TaskObservation("observed", "deadbeef", True)  # type: ignore[call-arg]

        obs_default = watermark.TaskObservation()
        self.assertEqual(obs_default.state, "pending")
        self.assertFalse(obs_default.authorized)
        with self.assertRaises(AttributeError):
            obs_default.authorized = True  # type: ignore[misc]

        pub, app = _make_local_fences()
        beat = [2_000_000]

        def run_obs(row: bytes):
            row_sha = hashlib.sha256(row).hexdigest()

            def cap():
                beat[0] += 10
                return watermark.Snapshot(
                    generation=self.gen1,
                    identity="win-v1:9:9",
                    eof=len(row),
                    prefix_sha256=row_sha,
                    accepted=2,
                    delivered=2,
                    epoch=1,
                    ready=0,
                    pending=0,
                    unknown=0,
                    heartbeat_ns=beat[0],
                )

            return watermark.task_observation(
                self.root,
                cap,
                lambda _s: iter([row]),
                task_id="task-1",
                pr_number=2335,
                author_agent="codex-lead-1",
                merging_agent="codex-lead-1",
                head="1" * 40,
                pin=self.gen1,
                expected_identity="win-v1:9:9",
                epoch=1,
                minimum_sequence=1,
                now_ns=lambda: beat[0] + 5,
                max_age_ns=1_000,
                publication=pub,
                append=app,
            )

        clear_row = (
            b'{"ts_utc":"2026-12-22T10:00:00Z","agent":"claude-rco-1","type":"message",'
            b'"task_id":"task-1","status":"answered","to":"codex-lead-1","message":"ok"}\n'
        )
        res_clear = run_obs(clear_row)
        self.assertEqual(res_clear.state, "observed")
        self.assertIsNotNone(res_clear.digest)
        self.assertFalse(res_clear.authorized)

        veto_row = (
            b'{"ts_utc":"2026-12-22T10:00:01Z","agent":"claude-rco-1","type":"decision",'
            b'"task_id":"task-1","status":"changes_requested","to":"codex-lead-1","message":"veto"}\n'
        )
        res_veto = run_obs(veto_row)
        self.assertEqual(res_veto.state, "veto")
        self.assertFalse(res_veto.authorized)


if __name__ == "__main__":
    unittest.main()
