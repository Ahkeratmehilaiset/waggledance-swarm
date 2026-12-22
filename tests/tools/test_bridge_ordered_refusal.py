# SPDX-License-Identifier: BUSL-1.1
"""Synthetic preflight checks. Never acquire a system mutex or launch a child."""
from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import bridge_accepted_queue_preflight as gate


def forbidden(*args, **kwargs):
    raise AssertionError("unexpected lock, inventory or child")


class OrderedRefusal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.spool = self.root / "spool"
        self.spool.mkdir()
        self.marker = self.spool / "sequence-v1"
        # A plain mapping preserves empty values even on hosts that unset them.
        env = dict(os.environ)
        env.pop("WD_BRIDGE_SHADOW_GENERATION", None)
        self.enterContext(patch.object(os, "environ", env))
        for name in ("_bridge_queue_publication_lease", "_bridge_append_mutex_lease",
                     "create_bridge_named_mutex", "_accepted_namespace_inventory"):
            self.enterContext(patch.object(gate, name, forbidden))

    def check(self):
        return gate.check_accepted_queue_complete(bridge_root=self.root, runner=forbidden)

    def refused(self, decision="accepted_queue_ordered_unsupported"):
        report = self.check()
        self.assertIs(report["ok"], False)
        self.assertIs(report["complete"], False)
        self.assertEqual(report["decision"], decision)

    def test_ordered_before_absence_or_inventory(self):
        self.marker.mkdir()
        self.refused()
        (self.spool / "accepted-v1").mkdir()
        self.refused()

    def test_non_directory_marker(self):
        self.marker.touch()
        self.refused()

    def test_empty_generation_is_not_absence(self):
        os.environ["WD_BRIDGE_SHADOW_GENERATION"] = ""
        self.refused()

    def test_generation_only(self):
        for value in ("a" * 64, "invalid", " "):
            os.environ["WD_BRIDGE_SHADOW_GENERATION"] = value
            self.refused()

    def test_unreadable(self):
        original = os.lstat

        def probe(path, *args, **kwargs):
            if path == self.marker:
                raise PermissionError
            return original(path, *args, **kwargs)

        with patch.object(os, "lstat", probe):
            self.refused("accepted_queue_ordered_unreadable")

    def test_legacy_absent(self):
        os.environ["WD_BRIDGE_QUEUE_DRAINER"] = "external"
        with patch.object(gate, "_bridge_queue_publication_lease", nullcontext):
            self.assertEqual(self.check()["decision"], "accepted_queue_absent")

    def test_appears_at_absence_fence(self):
        @contextmanager
        def enter():
            self.marker.mkdir()
            yield

        with patch.object(gate, "_bridge_queue_publication_lease", enter):
            self.refused()

    def test_existing_queue_switches_mode(self):
        (self.spool / "accepted-v1").mkdir()
        self.enterContext(patch.object(gate, "_is_pinned_package_root", return_value=False))
        self.enterContext(patch.object(gate, "_powershell_executable", return_value="stub"))
        self.enterContext(patch.object(gate, "_validate_receipt", return_value=[]))
        self.enterContext(patch.object(gate, "_receipt_inventory_binding_error", return_value=None))

        def run(*args, **kwargs):
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        @contextmanager
        def enter():
            self.marker.mkdir()
            yield

        for early in (True, False):
            def inventory(_):
                if early:
                    self.marker.mkdir()
                return {}, None

            with patch.object(gate, "_accepted_namespace_inventory", inventory), patch.object(
                gate, "_bridge_queue_publication_lease", forbidden if early else enter
            ):
                report = gate.check_accepted_queue_complete(
                    bridge_root=self.root, drain_script=Path(__file__),
                    runner=forbidden if early else run,
                )
                self.assertEqual(report["decision"], "accepted_queue_ordered_unsupported")
                self.assertIs(report["complete"], False)
                self.marker.rmdir()


if __name__ == "__main__":
    unittest.main()
