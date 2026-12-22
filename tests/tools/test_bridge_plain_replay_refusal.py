# SPDX-License-Identifier: BUSL-1.1
"""Source checks for the plain Drain and Restore ordered-replay refusal.

The checks read script text and count braces. They do not start a process,
import a bridge module, or take a mutex.
"""
from __future__ import annotations

from pathlib import Path

DRAIN_NAME = "Drain-AcceptedBridgeQueue.ps1"
RESTORE_NAME = "Restore-BridgeSpool.ps1"
DRAIN_THROW = "plain queue drain refused: ordered replay required"
RESTORE_THROW = "uncoordinated spool replay refused: ordered replay required"
RECHECK = "Recheck after the unlocked canonical scan, before committing replay."
LEGACY_RETURN = "if ($null -eq $mode -and -not $journalPresent) { return }"
DRAIN_REFUSAL = (
    "    if ($null -ne [Environment]::GetEnvironmentVariable("
    "'WD_BRIDGE_SHADOW_GENERATION') -or\n"
    "        (Test-BridgeSequenceJournal)) {\n"
    "        throw 'plain queue drain refused: ordered replay required'\n"
    "    }\n"
)
RESTORE_FUNCTION = (
    "function Assert-BridgeReplayMode {\n"
    "    $mode = [Environment]::GetEnvironmentVariable("
    "'WD_BRIDGE_SHADOW_GENERATION')\n"
    "    $journalPresent = Test-BridgeSequenceJournal\n"
    "    if ($null -eq $mode -and -not $journalPresent) { return }\n"
    "    throw 'uncoordinated spool replay refused: ordered replay required'\n"
    "}\n"
)
JOURNAL_CATCH = (
    "    } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {\n"
    "        return $false\n"
    "    }\n"
)


def bridge_root(anchor: Path | None = None) -> Path:
    """Find the repo root that holds both scripts, starting at the test file."""
    start = (anchor or Path(__file__)).resolve()
    seed = start if start.is_dir() else start.parent
    for candidate in (seed, *seed.parents):
        bin_dir = candidate / ".agent-bridge" / "bin"
        if (bin_dir / DRAIN_NAME).is_file() and (bin_dir / RESTORE_NAME).is_file():
            return candidate
    raise AssertionError("Drain and Restore were not found above the anchor")


def _read(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    text = data.decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _scripts(root: Path) -> tuple[str, str]:
    bin_dir = root / ".agent-bridge" / "bin"
    return _read(bin_dir / DRAIN_NAME), _read(bin_dir / RESTORE_NAME)


def _function_body(text: str, name: str) -> str:
    marker = "function %s {" % name
    start = text.index(marker)
    depth = 0
    seen = False
    for index in range(start, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
            seen = True
        elif char == "}":
            depth -= 1
            if seen and depth == 0:
                return text[start:index + 1]
    raise AssertionError("unbalanced function %s" % name)


def _balanced(text: str) -> None:
    assert text.count("{") == text.count("}"), "brace count"


def _call_sites(restore: str) -> list[int]:
    sites = []
    for number, line in enumerate(restore.split("\n"), start=1):
        if line.strip() == "Assert-BridgeReplayMode":
            sites.append(number)
    return sites


def _line(text: str, number: int) -> str:
    return text.split("\n")[number - 1]


def check_drain_refusal(root: Path) -> None:
    drain, _restore = _scripts(root)
    body = _function_body(drain, "Test-BridgeSequenceJournal")
    _balanced(body)
    assert "GetAttributes" in body
    assert "Test-Path" not in body
    assert "Exists(" not in body
    assert JOURNAL_CATCH in body
    assert drain.count(DRAIN_THROW) == 1
    assert DRAIN_REFUSAL in drain
    refusal_at = drain.index(DRAIN_REFUSAL)
    window = drain[refusal_at:refusal_at + len(DRAIN_REFUSAL)]
    assert "DryRun" not in window
    assert "SingleDrainOwner" not in window
    assert "pending-recovery-blocked" not in window
    assert "MoveFileEx" not in window
    root_at = drain.index("    if (-not (Test-Path -LiteralPath $BridgeRoot)) {")
    assert refusal_at < root_at


def check_restore_refusal(root: Path) -> None:
    _drain, restore = _scripts(root)
    body = _function_body(restore, "Assert-BridgeReplayMode")
    _balanced(body)
    assert body == RESTORE_FUNCTION.rstrip("\n")
    for banned in (
        "orderedTarget",
        "replayHeld",
        "orderedCaller",
        "Get-Variable",
        "PSCommandPath",
    ):
        assert banned not in body
        assert banned not in restore
    assert restore.count(RESTORE_THROW) == 1
    sites = _call_sites(restore)
    assert sites == [246, 2322, 2649]
    # The entry call sits on the line before the spool-directory test.
    assert _line(restore, sites[0] + 1).startswith(
        "if (-not (Test-Path -LiteralPath $spoolDir -PathType Container))"
    )


def check_lock_order_and_recheck(root: Path) -> None:
    drain, restore = _scripts(root)
    enter = drain.index("$singleDrainOwnerLease = Enter-BridgeSingleDrainOwnerLease")
    publication = drain.index(
        "$publicationMutex = New-BridgeNamedMutex "
        "-Name 'Global\\WaggleDanceBridgeAcceptedQueuePublicationV1'"
    )
    split_guard = drain.index(
        "$splitGuard = New-BridgeNamedMutex "
        "-Name 'Global\\WaggleDanceBridgeSpoolReplayV1'"
    )
    refusal = drain.index(DRAIN_THROW)
    bridge_root_test = drain.index("if (-not (Test-Path -LiteralPath $BridgeRoot))")
    assert enter < publication < split_guard < refusal < bridge_root_test
    assert "if (-not $DryRun -and $SingleDrainOwner) {" in drain
    ending = (
        "} finally {\n"
        "    Exit-BridgeSingleDrainOwnerLease -Lease $singleDrainOwnerLease\n"
        "}"
    )
    assert drain.rstrip("\n").endswith(ending)
    assert restore.count(RECHECK) == 1
    sites = _call_sites(restore)
    recheck_line = restore.index(RECHECK)
    recheck_at = restore[:recheck_line].count("\n") + 2
    assert sites[-1] == recheck_at
    assert _line(restore, sites[1] + 1) == (
        "    $pin = [Environment]::GetEnvironmentVariable("
        "'WD_BRIDGE_EXPECTED_HISTORY')"
    )
    assert _line(restore, sites[-1] + 1) == "    if ($split) {"
    assert "Assert-BridgeUnsplitReplayHistory -EventsPath $eventsPath" in "\n".join(
        restore.split("\n")[sites[-1]:sites[-1] + 5]
    )


def check_legacy_no_marker(root: Path) -> None:
    drain, restore = _scripts(root)
    body = _function_body(restore, "Assert-BridgeReplayMode")
    assert body.count("return") == 1
    assert LEGACY_RETURN in body
    assert "-or" in DRAIN_REFUSAL
    assert drain.count("automatic replay is forbidden") == 2
    assert "-LegacyBulk" in restore
    assert restore.count("Assert-BridgeUnsplitReplayHistory") >= 1
    journal = _function_body(drain, "Test-BridgeSequenceJournal")
    assert journal.count("catch ") == 1
    assert "UnauthorizedAccessException" not in journal


def test_drain_refusal_source() -> None:
    check_drain_refusal(bridge_root())


def test_restore_refusal_source() -> None:
    check_restore_refusal(bridge_root())


def test_lock_order_and_final_recheck() -> None:
    check_lock_order_and_recheck(bridge_root())


def test_legacy_no_marker_path() -> None:
    check_legacy_no_marker(bridge_root())
