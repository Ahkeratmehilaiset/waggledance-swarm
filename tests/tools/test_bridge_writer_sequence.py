"""Check the read-only queue journal with in-process fences and synthetic files."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import tempfile
import threading
import unittest

from tools import bridge_watermark as WM
from tools import bridge_writer_sequence as BWS


def _make_local_fences():
    pub_lock = threading.Lock()
    app_lock = threading.Lock()
    entries = {"pub": 0, "app": 0}

    @contextmanager
    def pub():
        with pub_lock:
            entries["pub"] += 1
            yield

    @contextmanager
    def app():
        with app_lock:
            entries["app"] += 1
            yield

    return pub, app, entries


def _write_seq_entry(folder: Path, generation: str, number: int, wal_id: str, digest: str, *, delivered: bool = True):
    raw = f"wd-seq-v1|{generation}|{number}|{wal_id}|{digest}\n".encode("ascii")
    checksum = hashlib.sha256(raw).hexdigest().encode("ascii") + b"\n"
    stem = folder / f"{number:019d}"
    stem.with_suffix(".counter").write_bytes(checksum)
    stem.with_suffix(".accepted").write_bytes(raw)
    if delivered:
        stem.with_suffix(".delivered").write_bytes(raw)


class RealShadowSequenceReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="zw-e74-shadow-")
        self.root = Path(self._tmp.name) / "sim_bridge"
        self.pin = "a" * 64
        self.identity = "windows-v1:1234:5678"
        self.history_bytes = b'{"seq":1}\n{"seq":2}\n'
        self.history_sha = hashlib.sha256(self.history_bytes).hexdigest()

        self.seq_dir = self.root / "spool" / "sequence-v1" / self.pin
        self.queue_dir = self.root / "spool" / "accepted-v1"
        self.seq_dir.mkdir(parents=True)
        for sub in ("ready", "pending", "quarantine", "replayed"):
            (self.queue_dir / sub).mkdir(parents=True)
        (self.seq_dir / "genesis").write_bytes((self.pin + "\n").encode("ascii"))

        self.wal1_id = "1" * 32
        self.wal2_id = "2" * 32
        self.wal1_bytes = b'{"seq":1}\n'
        self.wal2_bytes = b'{"seq":2}\n'
        self.wal1_sha = hashlib.sha256(self.wal1_bytes).hexdigest()
        self.wal2_sha = hashlib.sha256(self.wal2_bytes).hexdigest()

        _write_seq_entry(self.seq_dir, self.pin, 1, self.wal1_id, self.wal1_sha, delivered=True)
        _write_seq_entry(self.seq_dir, self.pin, 2, self.wal2_id, self.wal2_sha, delivered=True)
        (self.queue_dir / "replayed" / f"bridge-wal-v1-{self.wal1_id}.jsonl").write_bytes(self.wal1_bytes)
        (self.queue_dir / "replayed" / f"bridge-wal-v1-{self.wal2_id}.jsonl").write_bytes(self.wal2_bytes)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_shadow(self, *, accepted: int = 2, delivered: int = 2):
        pub, app, entries = _make_local_fences()
        beat = [1_000_000]

        def capture():
            beat[0] += 10
            return WM.Snapshot(
                generation=self.pin,
                identity=self.identity,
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

        def history(_snap):
            yield self.history_bytes

        res = WM.shadow_sequence_read(
            self.root,
            capture,
            history,
            pin=self.pin,
            expected_identity=self.identity,
            epoch=1,
            minimum_sequence=1,
            now_ns=lambda: beat[0] + 5,
            max_age_ns=1_000,
            publication=pub,
            append=app,
        )
        return res, entries

    def test_read_only_surface_has_no_reserve_or_confirm(self) -> None:
        self.assertFalse(hasattr(BWS, "reserve"))
        self.assertFalse(hasattr(BWS, "confirm"))
        self.assertFalse(hasattr(BWS, "_write"))
        self.assertIsNone(BWS.observed_sequence(self.root, self.pin, inventory_complete=False))

    def test_valid_contiguous_sequence_observes_shadow_without_authority(self) -> None:
        res, entries = self._run_shadow()
        self.assertTrue(res.observed)
        self.assertEqual(res.sequence, 2)
        self.assertEqual(res.eof, len(self.history_bytes))
        self.assertFalse(res.authorized)
        self.assertEqual(entries["pub"], 4)
        self.assertEqual(entries["app"], 4)

    def test_hold_on_unknown_inventory_and_unbound_marker(self) -> None:
        # Unbound marker sitting in ready/ must hold.
        marker = self.queue_dir / "ready" / f".bridge-wal-v1-{self.wal1_id}.jsonl.pending-recovery-blocked"
        marker.write_text('{"schema":"waggledance.bridge.accepted-pending-block.v1"}\n', encoding="utf-8")
        res, _ = self._run_shadow()
        self.assertFalse(res.observed)
        marker.unlink()

        # Unknown extra directory under spool/ must hold.
        extra = self.root / "spool" / "legacy-extra"
        extra.mkdir()
        res2, _ = self._run_shadow()
        self.assertFalse(res2.observed)
        extra.rmdir()

        # Unknown file inside replayed/ must hold.
        stray = self.queue_dir / "replayed" / "failed-append-legacy.jsonl"
        stray.write_bytes(b"{}\n")
        res3, _ = self._run_shadow()
        self.assertFalse(res3.observed)

    def test_hold_on_sequence_gap_mixed_generation_and_digest_drift(self) -> None:
        # Gap: remove seq 2 .delivered -> count(2) != frontier(1) -> HOLD.
        deliv2 = self.seq_dir / f"{2:019d}.delivered"
        saved_deliv2 = deliv2.read_bytes()
        deliv2.unlink()
        res_gap, _ = self._run_shadow()
        self.assertFalse(res_gap.observed)
        deliv2.write_bytes(saved_deliv2)

        # Mixed generation: add second generation dir under sequence-v1/ -> HOLD.
        other_gen = self.root / "spool" / "sequence-v1" / ("b" * 64)
        other_gen.mkdir()
        res_mix, _ = self._run_shadow()
        self.assertFalse(res_mix.observed)
        other_gen.rmdir()

        # Digest drift: mutate replayed WAL 2 bytes -> HOLD.
        wal2_path = self.queue_dir / "replayed" / f"bridge-wal-v1-{self.wal2_id}.jsonl"
        wal2_path.write_bytes(b'{"seq":2,"tampered":true}\n')
        res_drift, _ = self._run_shadow()
        self.assertFalse(res_drift.observed)

    def test_exact_ordinal(self):
        path = self.seq_dir / f"{1:019d}.accepted"
        raw = path.read_bytes()
        bad = raw.replace(b"|1|", b"|01|")
        self.assertNotEqual(bad, raw)
        path.write_bytes(bad)
        path.with_suffix(".delivered").write_bytes(bad)
        path.with_suffix(".counter").write_bytes(hashlib.sha256(bad).hexdigest().encode() + b"\n")
        self.assertFalse(self._run_shadow()[0].observed)

    def test_invalid_replay_remains_untouched(self):
        wal = self.queue_dir / "replayed" / f"bridge-wal-v1-{self.wal1_id}.jsonl"
        wal.write_bytes(b"wrong\n")

        def contents():
            return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                    for p in self.root.rglob("*")}

        before = contents()
        self.assertIsNone(BWS.observed_sequence(self.root, self.pin, inventory_complete=True))
        self.assertFalse(self._run_shadow()[0].observed)
        self.assertEqual(contents(), before)
