"""Benign pinned bridge startup and process-isolation contracts."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REBOOT = ROOT / "ops/windows/reboot"
PS = shutil.which("powershell.exe") or shutil.which("pwsh")


def test_tools_initializes_pinned_context_before_consumer():
    source = (REBOOT / "start-wd-tools-consumer.ps1").read_text()
    assert "Initialize-WdBridgeCodeContext" in source
    assert source.count("Initialize-WdBridgeCodeContext") == 1
    assert source.index("Initialize-WdBridgeCodeContext") < source.index("$commonConsumerArguments =")


def test_bridge_output_is_utf8_even_with_legacy_parent_encoding():
    import os
    definition = json.loads((REBOOT / "bridge-code-files.json").read_text())
    environment = dict(os.environ, PYTHONIOENCODING="cp1252")
    environment.update(definition["isolation_environment"])
    result = subprocess.run([sys.executable, "-S", "-B", "-c",
                             "print('\\u03bb\\U0001f41d')"],
                            env=environment, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8").strip() == "\u03bb\U0001f41d"


def test_package_entrypoints_exist_and_include_release_helpers():
    definition = json.loads((REBOOT / "bridge-code-files.json").read_text())
    for name in definition["python_files"]:
        assert (ROOT / name).is_file(), name
    assert set(definition["python_entrypoints"].values()) <= set(definition["python_files"])
    assert "tools/build_bridge_message_template.py" in definition["python_files"]
    assert "tools/agent_next_task.py" in definition["python_files"]


@pytest.mark.skipif(
    PS is None or sys.platform != "win32",
    reason="Exercises the Windows-only fleet launcher's native path checks",
)
def test_fleet_integrity_accepts_hash_pinned_empty_and_binary_files(tmp_path):
    import hashlib

    files = {"__init__.py": b"", "dependency.pyd": bytes(range(256))}
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
    manifest = {"schema_version": 1, "files": {
        name: hashlib.sha256(content).hexdigest().upper() for name, content in files.items()
    }}
    manifest_path = tmp_path / "deployment-manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    anchor = hashlib.sha256(manifest_path.read_bytes()).hexdigest().upper()
    launcher = str(REBOOT / "start-wd-all.ps1").replace("'", "''")
    bundle = str(tmp_path).replace("'", "''")
    script = f"""
    $ErrorActionPreference = 'Stop'
    $ast = [Management.Automation.Language.Parser]::ParseFile('{launcher}',[ref]$null,[ref]$null)
    foreach ($function in $ast.FindAll({{param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst]}},$false)) {{
        . ([scriptblock]::Create($function.Extent.Text.Replace('$PSScriptRoot', "'{bundle}'")))
    }}
    $env:WD_REBOOT_EXPECTED_MANIFEST_HASH = '{anchor}'
    $fleet = [pscustomobject]@{{ deployment = [pscustomobject]@{{ manifest_file='deployment-manifest.json'; required_bundle_files=@('__init__.py','dependency.pyd') }} }}
        if ((Assert-DeployedBundle -Manifest $fleet) -cne 'deployed') {{ throw 'verification failed' }}
    """
    result = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(PS is None, reason="PowerShell unavailable")
def test_discovery_environment_does_not_change_task_python():
    context = str(REBOOT / "BridgeCodeContext.ps1").replace("'", "''")
    definition = str(REBOOT / "bridge-code-files.json").replace("'", "''")
    script = f"""
    $ErrorActionPreference = 'Stop'
    . '{context}'
    $before = $env:PYTHONPATH
    $definition = (Get-WdBridgeCodePackageDefinition -Path '{definition}').Definition
    $map = Get-WdBridgeCodeDiscoveryEnvironment -Definition $definition -BundleRoot 'C:\\bundle' -PythonExecutable 'C:\\python.exe' -PythonSha256 ('A'*64) -Generation ('a'*40) -RuntimeRoot 'C:\\runtime'
    if (@($map.Keys | Where-Object {{ $_ -notlike 'WD_BRIDGE_*' }}).Count) {{ throw 'global Python pollution' }}
    if ($env:PYTHONPATH -cne $before) {{ throw 'task environment changed' }}
    $isolation = Get-WdBridgeCodeIsolationEnvironment -Definition $definition -CodeRoot 'C:\\bundle\\tools-bootstrap'
    if ($isolation.PYTHONSAFEPATH -ne '1') {{ throw 'missing scoped isolation' }}
    'PASS'
    """
    result = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


DEFINITION_SHELLS = list(dict.fromkeys(filter(None, (shutil.which("powershell.exe"), shutil.which("pwsh")))))


def _definition_only_result(tmp_path, shell, definition):
    """Exercise the actual validator, not imports, deployment or a running bridge."""
    path = tmp_path / "definition.json"
    path.write_text(json.dumps(definition), encoding="utf-8")
    context = str(REBOOT / "BridgeCodeContext.ps1").replace("'", "''")
    checked = str(path).replace("'", "''")
    script = f"""
    $ErrorActionPreference = 'Stop'
    . '{context}'
    try {{
        $null = Get-WdBridgeCodePackageDefinition -Path '{checked}'
        'ACCEPT'
    }} catch {{
        $_.Exception.Message
        exit 2
    }}
    """
    return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("shell", DEFINITION_SHELLS)
@pytest.mark.parametrize("module, declared, reason", [
    ("tools.agent_next_task", False, None),
    ("waggledance.core.bridge_log_reader", False, None),
    ("sandbox.mind.capture.capacity_lens", False, None),
    ("sandbox.mind.join_turn", False, None),
    ("sandbox.other.example", True, "unsafe bridge code package smoke module"),
    ("sandbox.mindevil.example", True, "unsafe bridge code package smoke module"),
    ("sandbox.mind.not_packaged", False, "bridge code package smoke module is not packaged"),
    ("sandbox.mind.join_turn;Write-Host injected", False, "unsafe bridge code package smoke module"),
])
def test_native_smoke_namespace_is_narrow_and_still_requires_packaged_membership(tmp_path, shell, module,
                                                                              declared, reason):
    # CI555e failed on3.11/12/13 before discovery because the actual validator rejected the newly shipped Mind
    # modules. Legacy roots stay accepted; packaged foreign/sibling namespaces and an unshipped Mind module do not.
    # Named mutants: M1 legacy-only prefix; M2 broad sandbox prefix; M3 omitted packaged-membership check.
    data = json.loads((REBOOT / "bridge-code-files.json").read_text(encoding="utf-8"))
    data["import_smoke"]["package_modules"] = [module]
    if declared:
        data["python_files"].append(module.replace(".", "/") + ".py")
    result = _definition_only_result(tmp_path, shell, data)
    if reason is None:
        assert result.returncode == 0 and result.stdout.strip() == "ACCEPT", result.stdout + result.stderr
    else:
        assert result.returncode == 2 and result.stdout.startswith(reason + ":"), result.stdout + result.stderr


@pytest.mark.parametrize("shell", DEFINITION_SHELLS)
@pytest.mark.parametrize("field", ["wheel_store_relative", "python_site_relative"])
@pytest.mark.parametrize("directory", ["sandbox", "SANDBOX", "Sandbox"])
def test_native_smoke_namespace_cannot_be_a_dependency_directory(tmp_path, shell, field, directory):
    # M4: adding the namespace but not reserving its root allows dependency/code directory collisions.
    data = json.loads((REBOOT / "bridge-code-files.json").read_text(encoding="utf-8"))
    data["import_smoke"]["package_modules"] = ["tools.agent_next_task"]
    control = _definition_only_result(tmp_path, shell, data)
    assert control.returncode == 0 and control.stdout.strip() == "ACCEPT", control.stdout + control.stderr
    data[field] = directory
    refused = _definition_only_result(tmp_path, shell, data)
    assert refused.returncode == 2 and refused.stdout.startswith(
        "bridge code package directory name is reserved: " + directory), refused.stdout + refused.stderr


def test_stage_only_returns_before_machine_wrappers():
    source = (REBOOT / "Deploy-WdRebootBundle.ps1").read_text()
    stage = source.index("STAGE ONLY: commit-addressed bundle verified")
    assert source.index("return", stage) < source.index("$wrapperSpecs =", stage)
    assert "-not $SkipTaskRegistration -and -not $StageOnly" in source


@pytest.mark.skipif(PS is None, reason="PowerShell unavailable")
def test_python_process_argument_roundtrip():
    context = str(REBOOT / "BridgeCodeContext.ps1").replace("'", "''")
    python = sys.executable.replace("'", "''")
    script = f"""
    $ErrorActionPreference = 'Stop'
    . '{context}'
    foreach ($value in @('C:\\Python\\a folder\\file.json', 'C:\\Python\\a folder\\', 'say "hello"')) {{
        $result = Invoke-WdBridgeCodePython -PythonExecutable '{python}' -Arguments @('-B','-c','import sys; print(sys.argv[1])',$value) -Label 'argument roundtrip'
        if ($result.StdOut.Trim() -cne $value) {{ throw 'argument changed' }}
    }}
    """
    result = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_tool_output_is_not_combined_with_return_code():
    """The exit code travels out of band, and the tool's own output stays
    capturable: these tools emit JSON that callers parse, so routing it to the
    host (Out-Host) would make `$x = & wrapper ...` return nothing."""
    source = (REBOOT / "BridgeCodeContext.ps1").read_text()
    invocation = "& $python.Path @($script:WdBridgeCodePythonFlags) $toolPath @ToolArguments"
    assert invocation in source
    line = next(
        candidate for candidate in source.splitlines() if invocation in candidate
    )
    assert "|" not in line.split("@ToolArguments", 1)[1]
    assert "$script:WdBridgeCodeLastExitCode = $exitCode" in source
    assert "function Get-WdBridgeCodeLastExitCode" in source
    # the function itself must not emit the exit code onto the success stream
    body = source.split("function Invoke-WdBridgePythonTool", 1)[1]
    body = body.split("\nfunction ", 1)[0]
    assert "return $exitCode" not in body


# --- fable-5 additions: closure, pins, ordering, fail-closed, scoped isolation ---

import ast
import base64
import hashlib
import io
import os
import re
import sys
import zipfile

DEFINITION_PATH = REBOOT / "bridge-code-files.json"
DEFINITION = json.loads(DEFINITION_PATH.read_text(encoding="utf-8"))
FLEET = json.loads((REBOOT / "wd-fleet.json").read_text(encoding="utf-8"))
SUPERVISOR = json.loads((REBOOT / "wd_supervisor_loop.json").read_text(encoding="utf-8"))
PWSH = shutil.which("pwsh") or shutil.which("powershell.exe")
BRIDGE_PYTHON = FLEET["bridge_python"]["executable"]
HAS_BRIDGE_PYTHON = Path(BRIDGE_PYTHON).is_file()


def _is_repo_module(module: str) -> bool:
    return (module.split(".")[0] in {"tools", "waggledance"}
            or module == "sandbox.mind" or module.startswith("sandbox.mind."))


def _module_relative(module: str) -> str | None:
    if not _is_repo_module(module):
        return None
    parts = module.split(".")
    for candidate in (
        ROOT.joinpath(*parts).with_suffix(".py"),
        ROOT.joinpath(*parts, "__init__.py"),
    ):
        if candidate.is_file():
            return candidate.relative_to(ROOT).as_posix()
    return None


def _intra_repo_closure(entrypoints):
    seen: set[str] = set()
    third_party: set[str] = set()
    queue = list(entrypoints)
    while queue:
        relative = queue.pop()
        if relative in seen:
            continue
        seen.add(relative)
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
        modules: set[str] = set()
        # This function is invoked only by the separately manifest-verified E5
        # runtime bootstrap. Its site-packages are not bridge dependencies.
        # Do not exempt module-level imports or imports in any other file.
        isolated_imports = set()
        if relative == "tools/wd_mind_e5_worker.py":
            mains = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"]
            if len(mains) == 1:
                isolated_imports = {
                    node for node in ast.walk(mains[0])
                    if (isinstance(node, ast.ImportFrom) and node.level == 0
                        and node.module == "sentence_transformers" and len(node.names) == 1
                        and node.names[0].name == "SentenceTransformer" and node.names[0].asname is None)
                }
        for node in ast.walk(tree):
            if node in isolated_imports:
                continue
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                modules.add(node.module or "")
                for alias in node.names:
                    modules.add(f"{node.module}.{alias.name}")
            elif isinstance(node, ast.ImportFrom):
                # A relative import resolves inside the importing file's own package.
                base = Path(relative).parent
                for _ in range(node.level - 1):
                    base = base.parent
                package = ".".join(base.parts)
                target = f"{package}.{node.module}" if node.module else package
                modules.add(target)
                modules.update(f"{target}.{alias.name}" for alias in node.names)
        for module in modules:
            if not module:
                continue
            top = module.split(".")[0]
            if relative.startswith("sandbox/mind/") and top in {
                "join_card", "join_card_delivery", "lane_view", "lane_view_frozen",
            }:
                # These declared shadow modules also support their documented script-style imports.
                prefix = "sandbox.mind.step1" if top.startswith("lane_view") else "sandbox.mind"
                module = f"{prefix}.{module}"
                top = "sandbox"
            if not _is_repo_module(module) and (ROOT / "tools" / f"{top}.py").is_file():
                # A flat-layout fallback ("from bridge_capacity_advisor import ...") names a sibling
                # tools module: it is intra-repo code and must be packaged, never a third-party name.
                module, top = f"tools.{module}", "tools"
            if _is_repo_module(module):
                target = _module_relative(module)
                if target and target not in seen:
                    queue.append(target)
                parts = module.split(".")
                for index in range(1, len(parts)):
                    init = "/".join(parts[:index]) + "/__init__.py"
                    if (ROOT / init).is_file() and init not in seen:
                        queue.append(init)
            elif top not in sys.stdlib_module_names:
                third_party.add(top)
    return seen, third_party


def test_mind_smoke_closure_follows_unlisted_transitive_and_flat_imports(tmp_path, monkeypatch):
    # M5: dropping sandbox/flat imports instead of traversing them hides missing package files.
    sources = {
        "tools/seed.py": "from sandbox.mind import join_turn\n",
        "sandbox/mind/join_turn.py": "import join_card\n",
        "sandbox/mind/join_card.py": "import lane_view\n",
        "sandbox/mind/step1/lane_view.py": "import jsonschema\nfrom tools import unlisted\n",
        "tools/unlisted.py": "import json\n",
    }
    for relative, source in sources.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    closure, third_party = _intra_repo_closure(["tools/seed.py"])
    assert closure == set(sources)
    assert third_party == {"jsonschema"}
    assert _module_relative("sandbox.mind.join_turn") == "sandbox/mind/join_turn.py"
    foreign = tmp_path / "sandbox/other/example.py"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("", encoding="utf-8")
    assert _module_relative("sandbox.other.example") is None


def test_e5_worker_dependency_exception_is_limited_to_worker(tmp_path, monkeypatch):
    sources = {
        'tools/wd_mind_e5_worker.py': 'def main():\n    from sentence_transformers import SentenceTransformer\n',
        'tools/ordinary_bridge.py': 'from sentence_transformers import SentenceTransformer\n',
    }
    for relative, text in sources.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    monkeypatch.setattr(sys.modules[__name__], 'ROOT', tmp_path)
    _, worker_dependencies = _intra_repo_closure(['tools/wd_mind_e5_worker.py'])
    assert worker_dependencies == set()
    _, other_dependencies = _intra_repo_closure(['tools/ordinary_bridge.py'])
    assert other_dependencies == {'sentence_transformers'}
    worker = tmp_path / 'tools/wd_mind_e5_worker.py'
    worker.write_text('from sentence_transformers import SentenceTransformer\n', encoding='utf-8')
    _, top_level_dependencies = _intra_repo_closure(['tools/wd_mind_e5_worker.py'])
    assert top_level_dependencies == {'sentence_transformers'}
    worker.write_text('def main():\n    import sentence_transformers\n', encoding='utf-8')
    _, different_import = _intra_repo_closure(['tools/wd_mind_e5_worker.py'])
    assert different_import == {'sentence_transformers'}
    worker.write_text('def main():\n    from sentence_transformers import SentenceTransformer\n'
                      'def other():\n    from sentence_transformers import SentenceTransformer\n', encoding='utf-8')
    _, other_function_import = _intra_repo_closure(['tools/wd_mind_e5_worker.py'])
    assert other_function_import == {'sentence_transformers'}


def test_package_closes_over_every_intra_repo_import_and_pins_its_third_party_closure():
    # Seed with every entrypoint AND every module the import smoke loads: the gate modules reach
    # jsonschema only through modules that no entrypoint imports.
    smoke = [_module_relative(module) for module in DEFINITION["import_smoke"]["package_modules"]]
    assert None not in smoke, DEFINITION["import_smoke"]["package_modules"]
    seeds = sorted(set(DEFINITION["python_entrypoints"].values()) | set(smoke))
    closure, third_party = _intra_repo_closure(seeds)
    packaged = set(DEFINITION["python_files"])
    assert closure <= packaged, sorted(closure - packaged)
    assert third_party == {"pydantic", "jsonschema"}, sorted(third_party)
    lock = (ROOT / "requirements.lock.txt").read_text(encoding="utf-8")
    pinned = {
        match.group(1).lower().replace("_", "-"): match.group(2)
        for match in re.finditer(r"^([A-Za-z0-9._-]+)==([^\s;]+)", lock, re.MULTILINE)
    }
    for requirement in DEFINITION["python_requirements"]:
        name = requirement["name"].lower().replace("_", "-")
        assert pinned.get(name) == requirement["version"], (name, pinned.get(name))
        assert re.fullmatch(r"[0-9a-f]{64}", requirement["sha256"]), name
        assert requirement["wheel"].endswith(".whl")
    # pydantic itself must be present; its dependencies travel with it.
    assert any(item["name"] == "pydantic" for item in DEFINITION["python_requirements"])


def test_fleet_pins_the_same_interpreter_and_requires_the_package_definition():
    bridge_python = FLEET["bridge_python"]["executable"]
    assert bridge_python == FLEET["tools_supervisor"]["python_executable"]
    assert bridge_python == SUPERVISOR["tools_consumer"]["python_executable"]
    required = FLEET["deployment"]["required_bundle_files"]
    for name in (
        "BridgeCodeContext.ps1",
        "Invoke-WdBridgePython.ps1",
        "bridge-code-files.json",
    ):
        assert name in required, name
    # The package contents are named once, in the definition: every required
    # bundle file must resolve to a committed source, while wheels and the
    # extracted site are staged by the installer and hashed into the manifest.
    for name in required:
        assert not name.startswith("tools-bootstrap/tools/"), name
        assert not name.startswith("tools-bootstrap/waggledance/"), name
        assert not name.startswith("tools-bootstrap/python-"), name
        source = (
            ROOT / name[len("tools-bootstrap/") :]
            if name.startswith("tools-bootstrap/")
            else REBOOT / name
        )
        assert source.is_file(), name


def test_tools_prompt_uses_the_pinned_wrapper_and_keeps_the_worktree_cwd():
    prompt = SUPERVISOR["tools_consumer"]["prompt"]
    assert "$env:WD_BRIDGE_PYTHON_WRAPPER" in prompt
    assert "tools/bridge_next_action.py" in prompt
    assert "python tools\\bridge_next_action.py" not in prompt
    assert "keep this worktree as their cwd" in prompt


def test_lane_launcher_initializes_context_after_integrity_and_before_cli_launch():
    launcher = (REBOOT / "start-wd-agent.ps1").read_text(encoding="utf-8")
    integrity = launcher.index("Assert-LaneBootstrapIntegrity `")
    initialize = launcher.index("Initialize-WdBridgeCodeContext")
    launch = launcher.index("& $cliPath @launchArguments")
    set_location = launcher.index("Set-Location -LiteralPath $worktree")
    assert integrity < initialize < set_location < launch
    assert "pinned bridge code input is not covered by the anchored bundle" in launcher
    assert "$env:WD_BRIDGE_BIN" in launcher
    assert "$env:WD_BRIDGE_PYTHON_WRAPPER" in launcher
    assert "bridge_python_wrapper = [string]$bridgeCodeContext.python_wrapper" in launcher
    # Discovery only: the lane must not export Python isolation to the model shell.
    for polluting in ("$env:PYTHONPATH =", "$env:PYTHONSAFEPATH =", "$env:PYTHONNOUSERSITE ="):
        assert polluting not in launcher, polluting


def test_reader_prefers_the_pinned_wrapper_without_breaking_explicit_callers():
    reader = (ROOT / ".agent-bridge/bin/Read-AgentBridge.ps1").read_text(encoding="utf-8")
    assert "$env:WD_BRIDGE_PYTHON_WRAPPER" in reader
    assert "-not $PSBoundParameters.ContainsKey('PythonExecutable')" in reader
    assert "& $PythonExecutable $compactTool @compactArgs" in reader


def test_installer_stage_only_and_wheel_staging_are_hash_bound():
    source = (REBOOT / "Deploy-WdRebootBundle.ps1").read_text(encoding="utf-8")
    assert "[switch] $StageOnly" in source
    assert "-not $SkipGrokResolve -and -not $StageOnly" in source
    assert "Install-WdBridgePythonSite" in source
    assert "$bridgeCodeSourceFiles" in source
    context = (REBOOT / "BridgeCodeContext.ps1").read_text(encoding="utf-8")
    assert "'--require-hashes'," in context
    assert "'--only-binary=:all:'," in context
    assert "'--no-compile'," in context
    assert "'--no-index'," in context
    assert "pinned wheel hash mismatch after download" in context
    assert "compiled bytecode in the pinned python site" in context


def _write_fake_wheel(path: Path, name: str, version: str, module: str) -> str:
    dist_info = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{module}/__init__.py", "MARKER = 'pinned'\n")
        archive.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        archive.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{dist_info}/RECORD", "")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_definition(wheel_name: str, sha256: str, module: str) -> dict:
    return {
        "schema": "wd.bridge-code-package.v1",
        "purpose": "test fixture",
        "package_relative_root": "tools-bootstrap",
        "invocation_wrapper_relative": "Invoke-WdBridgePython.ps1",
        "python_files": ["tools/__init__.py", "tools/bridge_next_action.py"],
        "python_entrypoints": {"next_action": "tools/bridge_next_action.py"},
        "python_platform": {
            "implementation": "py",
            "python_version": "3.13",
            "abi": "none",
            "platform": "any",
        },
        "python_requirements": [
            {
                "name": "wdfake",
                "version": "0.1.0",
                "wheel": wheel_name,
                "sha256": sha256,
                "import_path": f"{module}/__init__.py",
            }
        ],
        "wheel_store_relative": "python-wheels",
        "python_site_relative": "python-site",
        "import_smoke": {
            "third_party_module": module,
            "package_modules": ["tools.bridge_next_action"],
        },
        "isolation_environment": {
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONSAFEPATH": "1",
        },
    }


def _run_pwsh(script: str, timeout: int = 300, env: dict[str, str | None] | None = None):
    assert PWSH is not None
    # A live lane session exports the real bundle anchor; fixtures must carry
    # their own so the wrapper's anchor check is exercised, not inherited.
    environment = dict(os.environ)
    environment.pop("WD_REBOOT_EXPECTED_MANIFEST_HASH", None)
    for key, value in (env or {}).items():
        if value is None:
            for existing in [k for k in environment if k.upper() == key.upper()]:
                environment.pop(existing, None)
        else:
            environment[key] = value
    return subprocess.run(
        [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=environment,
    )


def _manifest_anchor(bundle: Path) -> str:
    blob = (bundle / "deployment-manifest.json").read_bytes()
    return hashlib.sha256(blob).hexdigest().upper()


def _stage_fake_bundle(
    tmp_path: Path,
    real_files: tuple[str, ...] = (),
    real_entrypoints: dict[str, str] | None = None,
) -> Path:
    """Build a deployed-shaped bundle with a fake pinned wheel closure.

    ``real_files`` are copied byte-for-byte from this checkout into the package
    and listed in ``python_files``; ``real_entrypoints`` are published next to
    the fake ``next_action`` entrypoint. Both stay hash-anchored like the rest.
    """
    module = "wdfake"
    bundle = tmp_path / ("0" * 40)
    bundle.mkdir(parents=True)
    source_wheels = tmp_path / "src-wheels"
    source_wheels.mkdir()
    wheel_name = "wdfake-0.1.0-py3-none-any.whl"
    sha256 = _write_fake_wheel(source_wheels / wheel_name, "wdfake", "0.1.0", module)
    definition = _fake_definition(wheel_name, sha256, module)
    code_root = bundle / "tools-bootstrap"
    (code_root / "tools").mkdir(parents=True)
    (code_root / "tools" / "__init__.py").write_text("", encoding="utf-8")
    for relative in real_files:
        if relative in definition["python_files"]:
            continue
        target = code_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
        definition["python_files"].append(relative)
    definition["python_entrypoints"].update(real_entrypoints or {})
    (code_root / "tools" / "bridge_next_action.py").write_text(
        "import json, sys, os\n"
        "print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(),\n"
        "                  'pythonpath': os.environ.get('PYTHONPATH', ''),\n"
        "                  'safe_path': bool(getattr(sys.flags, 'safe_path', 0)),\n"
        "                  'no_site': bool(sys.flags.no_site)}))\n",
        encoding="utf-8",
    )
    (bundle / "wd-fleet.json").write_text(
        json.dumps(
            {"schema_version": 2, "bridge_python": {"executable": BRIDGE_PYTHON}}, indent=2
        )
        + chr(10),
        encoding="utf-8",
    )
    shutil.copy2(REBOOT / "BridgeCodeContext.ps1", bundle / "BridgeCodeContext.ps1")
    shutil.copy2(REBOOT / "Invoke-WdBridgePython.ps1", bundle / "Invoke-WdBridgePython.ps1")
    (bundle / "bridge-code-files.json").write_text(
        json.dumps(definition, indent=2) + "\n", encoding="utf-8"
    )
    context = str(REBOOT / "BridgeCodeContext.ps1").replace("'", "''")
    script = f"""
$ErrorActionPreference = 'Stop'
. '{context}'
$definition = (Get-WdBridgeCodePackageDefinition -Path '{str(bundle / "bridge-code-files.json").replace("'", "''")}').Definition
$staged = Install-WdBridgePythonSite `
    -Definition $definition `
    -PythonExecutable '{BRIDGE_PYTHON.replace("'", "''")}' `
    -WheelDirectory '{str(code_root / "python-wheels").replace("'", "''")}' `
    -SiteDirectory '{str(code_root / "python-site").replace("'", "''")}' `
    -WorkDirectory '{str(tmp_path / "work").replace("'", "''")}' `
    -WheelSource '{str(source_wheels).replace("'", "''")}'
$map = [ordered]@{{}}
foreach ($key in @($staged.Wheels.Keys)) {{ $map[$key] = $staged.Wheels[$key] }}
foreach ($key in @($staged.Site.Keys)) {{ $map[$key] = $staged.Site[$key] }}
$map | ConvertTo-Json -Depth 4 -Compress
"""
    result = _run_pwsh(script)
    assert result.returncode == 0, result.stdout + result.stderr
    staged = json.loads([line for line in result.stdout.splitlines() if line.strip()][-1])
    files = {f"tools-bootstrap/{key}": value for key, value in staged.items()}
    for relative in definition["python_files"]:
        blob = (code_root / relative).read_bytes()
        files[f"tools-bootstrap/{relative}"] = hashlib.sha256(blob).hexdigest().upper()
    for name in (
        "BridgeCodeContext.ps1",
        "Invoke-WdBridgePython.ps1",
        "bridge-code-files.json",
        "wd-fleet.json",
    ):
        files[name] = hashlib.sha256((bundle / name).read_bytes()).hexdigest().upper()
    manifest = {"schema_version": 1, "source_commit": "0" * 40, "files": files}
    (bundle / "deployment-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return bundle


@pytest.mark.skipif(
    PWSH is None or not HAS_BRIDGE_PYTHON,
    reason="PowerShell or the pinned bridge interpreter is unavailable",
)
def test_staged_package_verifies_and_fails_closed_on_tampering(tmp_path: Path):
    bundle = _stage_fake_bundle(tmp_path)
    context = str(REBOOT / "BridgeCodeContext.ps1").replace("'", "''")
    bundle_literal = str(bundle).replace("'", "''")
    prelude = f"""
$ErrorActionPreference = 'Stop'
. '{context}'
$deployment = Get-Content -LiteralPath '{bundle_literal}\\deployment-manifest.json' -Raw | ConvertFrom-Json
$definition = (Get-WdBridgeCodePackageDefinition -Path '{bundle_literal}\\bridge-code-files.json').Definition
"""
    ok = _run_pwsh(
        prelude
        + "$r = Assert-WdBridgeCodePackageIntegrity -BundleRoot '"
        + bundle_literal
        + "' -Deployment $deployment -Definition $definition; "
        + "if ($r.WheelCount -ne 1) { throw 'wheel not counted' }; 'PASS'"
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "PASS" in ok.stdout

    site = bundle / "tools-bootstrap" / "python-site"
    cases = []
    # 1. hash mismatch
    tampered = bundle / "tools-bootstrap" / "tools" / "bridge_next_action.py"
    original = tampered.read_bytes()
    tampered.write_bytes(original + b"# tampered\n")
    cases.append(("pinned bridge code hash mismatch", lambda: tampered.write_bytes(original)))
    for expected, undo in cases:
        failed = _run_pwsh(
            prelude
            + "Assert-WdBridgeCodePackageIntegrity -BundleRoot '"
            + bundle_literal
            + "' -Deployment $deployment -Definition $definition"
        )
        assert failed.returncode != 0, failed.stdout
        assert expected in (failed.stdout + failed.stderr), failed.stdout + failed.stderr
        undo()
    # 2. unlisted file
    stray = site / "stray_module.py"
    stray.write_text("x = 1\n", encoding="utf-8")
    unlisted = _run_pwsh(
        prelude
        + "Assert-WdBridgeCodePackageIntegrity -BundleRoot '"
        + bundle_literal
        + "' -Deployment $deployment -Definition $definition"
    )
    assert unlisted.returncode != 0
    assert "unexpected file inside pinned bridge code package" in (unlisted.stdout + unlisted.stderr)
    stray.unlink()
    # 3. bytecode cache
    cache = site / "__pycache__"
    cache.mkdir()
    (cache / "stray.cpython-313.pyc").write_bytes(b"\x00")
    cached = _run_pwsh(
        prelude
        + "Assert-WdBridgeCodePackageIntegrity -BundleRoot '"
        + bundle_literal
        + "' -Deployment $deployment -Definition $definition"
    )
    assert cached.returncode != 0
    assert "bytecode cache inside pinned bridge code package" in (cached.stdout + cached.stderr)
    shutil.rmtree(cache)
    # 4a. an empty manifest cannot even anchor the invocation wrapper
    empty = _run_pwsh(
        prelude
        + "$deployment.files = [pscustomobject]@{}; "
        + "Assert-WdBridgeCodePackageIntegrity -BundleRoot '"
        + bundle_literal
        + "' -Deployment $deployment -Definition $definition"
    )
    assert empty.returncode != 0
    assert "is not covered by the anchored bundle" in (empty.stdout + empty.stderr)
    # 4b. a bundle that predates the package (top-level files anchored, no
    # tools-bootstrap entries) must refuse rather than fall back to local code.
    without_package = _run_pwsh(
        prelude
        + "$kept = [ordered]@{}; "
        + "foreach ($p in @($deployment.files.PSObject.Properties)) { "
        + "  if (-not ([string]$p.Name).StartsWith('tools-bootstrap/')) { $kept[$p.Name] = $p.Value } }; "
        + "$deployment.files = [pscustomobject]$kept; "
        + "Assert-WdBridgeCodePackageIntegrity -BundleRoot '"
        + bundle_literal
        + "' -Deployment $deployment -Definition $definition"
    )
    assert without_package.returncode != 0
    assert "refusing unpinned local helpers" in (
        without_package.stdout + without_package.stderr
    )
    # restore: the verified state must still pass
    again = _run_pwsh(
        prelude
        + "[void](Assert-WdBridgeCodePackageIntegrity -BundleRoot '"
        + bundle_literal
        + "' -Deployment $deployment -Definition $definition); 'PASS'"
    )
    assert again.returncode == 0, again.stdout + again.stderr


@pytest.mark.skipif(
    PWSH is None or not HAS_BRIDGE_PYTHON,
    reason="PowerShell or the pinned bridge interpreter is unavailable",
)
def test_wrapper_isolates_one_call_restores_env_and_refuses_unpackaged_tools(tmp_path: Path):
    bundle = _stage_fake_bundle(tmp_path)
    wrapper = str(bundle / "Invoke-WdBridgePython.ps1").replace("'", "''")
    caller_cwd = tmp_path / "caller"
    caller_cwd.mkdir()
    script = f"""
$ErrorActionPreference = 'Stop'
$env:PYTHONPATH = 'C:\\task\\worktree'
$env:PYTHONIOENCODING = 'cp1252'
$env:PYTHONSAFEPATH = $null
Set-Location -LiteralPath '{str(caller_cwd).replace("'", "''")}'
$output = & '{wrapper}' tools/bridge_next_action.py --agent fable-5
if ($LASTEXITCODE -ne 0) {{ throw "wrapper exit $LASTEXITCODE" }}
$report = $output | ConvertFrom-Json
$restored = [pscustomobject]@{{
    tool = $report
    exit_code = $LASTEXITCODE
    after_pythonpath = [string]$env:PYTHONPATH
    after_encoding = [string]$env:PYTHONIOENCODING
    after_safepath = [string]$env:PYTHONSAFEPATH
    after_cwd = (Get-Location).Path
}}
$restored | ConvertTo-Json -Depth 5 -Compress
"""
    anchor = {
        "WD_REBOOT_EXPECTED_MANIFEST_HASH": _manifest_anchor(bundle),
        "WD_BRIDGE_PYTHON": BRIDGE_PYTHON,
    }
    result = _run_pwsh(script, env=anchor)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads([line for line in result.stdout.splitlines() if line.strip()][-1])
    assert report["tool"]["argv"] == ["--agent", "fable-5"]
    assert report["tool"]["safe_path"] is True
    assert report["tool"]["no_site"] is True
    assert str(bundle / "tools-bootstrap") in report["tool"]["pythonpath"]
    assert report["after_pythonpath"] == "C:\\task\\worktree"
    assert report["after_encoding"] == "cp1252"
    assert report["after_safepath"] == ""
    assert report["after_cwd"].rstrip("\\") == str(caller_cwd).rstrip("\\")
    assert report["exit_code"] == 0
    refused = _run_pwsh(
        f"$ErrorActionPreference='Stop'; & '{wrapper}' tools/not_packaged.py", env=anchor
    )
    assert refused.returncode != 0
    assert "outside the packaged entrypoints" in (refused.stdout + refused.stderr)
    # A deployment manifest that differs from the launcher's external anchor
    # must refuse before any tool runs.
    mismatched = _run_pwsh(
        f"$ErrorActionPreference='Stop'; & '{wrapper}' tools/bridge_next_action.py",
        env={"WD_REBOOT_EXPECTED_MANIFEST_HASH": "B" * 64},
    )
    assert mismatched.returncode != 0
    assert "differs from its external anchor" in (mismatched.stdout + mismatched.stderr)
    # Without WD_BRIDGE_PYTHON the wrapper falls back to the anchored fleet pin.
    fallback = _run_pwsh(
        f"$ErrorActionPreference='Stop'; & '{wrapper}' tools/bridge_next_action.py",
        env={"WD_REBOOT_EXPECTED_MANIFEST_HASH": _manifest_anchor(bundle)},
    )
    assert fallback.returncode == 0, fallback.stdout + fallback.stderr
    assert json.loads(fallback.stdout.strip().splitlines()[-1])["argv"] == []


def test_task_worktree_python_imports_are_unaffected_by_discovery_variables():
    """The model shell only sees WD_BRIDGE_*; ordinary repo imports must not move."""
    environment = dict(os.environ)
    environment.update(
        {
            "WD_BRIDGE_CODE_ROOT": r"C:\bundle\tools-bootstrap",
            "WD_BRIDGE_BIN": r"C:\bundle\tools-bootstrap\.agent-bridge\bin",
            "WD_BRIDGE_PYTHON": sys.executable,
            "WD_BRIDGE_PYTHON_WRAPPER": r"C:\bundle\Invoke-WdBridgePython.ps1",
            "WD_BRIDGE_PYTHON_SITE": r"C:\bundle\tools-bootstrap\python-site",
        }
    )
    for polluting in ("PYTHONPATH", "PYTHONSAFEPATH", "PYTHONNOUSERSITE"):
        environment.pop(polluting, None)
    probe = (
        "import json, waggledance, tools.bridge_next_action as t;"
        "print(json.dumps({'waggledance': waggledance.__file__, 'tool': t.__file__}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        env=environment,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert Path(report["waggledance"]).resolve().is_relative_to(ROOT)
    assert Path(report["tool"]).resolve().is_relative_to(ROOT)


# --- Case-duplicate parent environment (Tools StageOnly PS5 exit 1, 2026-10-06: BridgeCodeContext.ps1:185
# "Cannot index into a null array"). An MSYS or Git Bash parent can pass both Path and PATH. Python's subprocess
# dedupes such keys, so the block is built raw and passed to CreateProcessW.

ENV_SHELLS = [shell for shell in ("powershell.exe", "pwsh.exe") if sys.platform == "win32" and shutil.which(shell)]
PROBES = {f"WD_ENVFIX_PROBE_{index:03d}": f"probe-{index}" for index in range(200)}
FIXTURE_SECRET = "fixture-not-a-secret-value"
CHILD_SOURCE = """import json, os, sys
keys = ("WD_ENVFIX_SECRET", "PIP_REQUIRE_VIRTUALENV", "WD_ENVFIX_CHILD_ONLY", "PYTHONDONTWRITEBYTECODE")
probes = {k: v for k, v in os.environ.items() if k.startswith("WD_ENVFIX_PROBE_")}
print(json.dumps({"probes": probes, "keys": sorted(os.environ), "has_path": bool(os.environ.get("PATH")),
                  **{k: os.environ.get(k) for k in keys}}))
"""


def _start_with_raw_environment(shell: str, command: str, pairs: list[tuple[str, str]]) -> int:
    import base64
    import ctypes
    from ctypes import wintypes

    class StartupInfo(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("reserved", wintypes.LPWSTR), ("desktop", wintypes.LPWSTR),
                    ("title", wintypes.LPWSTR)] + [(name, wintypes.DWORD) for name in
                    ("x", "y", "x_size", "y_size", "x_chars", "y_chars", "fill", "flags")] + [
                    ("show", wintypes.WORD), ("reserved2_size", wintypes.WORD), ("reserved2", ctypes.c_void_p),
                    ("stdin", wintypes.HANDLE), ("stdout", wintypes.HANDLE), ("stderr", wintypes.HANDLE)]

    class ProcessInformation(ctypes.Structure):
        _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                    ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    block = "".join(f"{key}={value}\0" for key, value in pairs) + "\0"
    encoded = base64.b64encode(command.encode("utf-16-le")).decode()
    line = ctypes.create_unicode_buffer(f'"{shell}" -NoProfile -NonInteractive -EncodedCommand {encoded}')
    startup, info = StartupInfo(cb=ctypes.sizeof(StartupInfo)), ProcessInformation()
    if not kernel32.CreateProcessW(None, line, None, None, False, 0x00000400 | 0x08000000,  # unicode env, no window
                                   ctypes.create_unicode_buffer(block, len(block)), None,
                                   ctypes.byref(startup), ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        assert kernel32.WaitForSingleObject(info.process, 180_000) == 0, "child timed out"
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.process, ctypes.byref(code))
        return code.value
    finally:
        kernel32.CloseHandle(info.process)
        kernel32.CloseHandle(info.thread)


@pytest.mark.skipif(not ENV_SHELLS, reason="Windows PowerShell is required")
@pytest.mark.parametrize("shell", ENV_SHELLS, ids=lambda value: value.split(".")[0])
@pytest.mark.parametrize("duplicate", (True, False), ids=("Path_and_PATH", "single_Path"))
def test_python_call_gets_a_complete_isolated_environment_from_a_case_duplicate_parent(
    tmp_path: Path, shell: str, duplicate: bool,
):
    child = tmp_path / "child.py"
    child.write_text(CHILD_SOURCE, encoding="utf-8")
    result_path = tmp_path / "result.json"
    quote = lambda value: str(value).replace("'", "''")  # noqa: E731
    command = f"""
$ErrorActionPreference = 'Stop'
. '{quote(REBOOT / "BridgeCodeContext.ps1")}'
$out = [ordered]@{{ path_keys = @(@([Environment]::GetEnvironmentVariables().Keys) | Where-Object {{ $_ -match '^path$' }}) }}
try {{
    $call = Invoke-WdBridgeCodePython -PythonExecutable '{quote(sys.executable)}' -Arguments @('-B', '{quote(child)}') `
        -Label 'environment fixture' -Environment @{{
            PYTHONDONTWRITEBYTECODE = '1'; PIP_REQUIRE_VIRTUALENV = ''; WD_ENVFIX_SECRET = ''; WD_ENVFIX_CHILD_ONLY = 'child'
        }}
    $out.child = $call.StdOut.Trim()
}} catch {{ $out.error = $_.Exception.Message }}
$out.parent_after = [ordered]@{{}}
foreach ($key in @('WD_ENVFIX_SECRET', 'PIP_REQUIRE_VIRTUALENV', 'WD_ENVFIX_CHILD_ONLY', 'PYTHONDONTWRITEBYTECODE', 'WD_ENVFIX_PROBE_199')) {{
    $out.parent_after[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
}}
[IO.File]::WriteAllText('{quote(result_path)}', ($out | ConvertTo-Json -Depth 5 -Compress), (New-Object Text.UTF8Encoding($false)))
"""
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(("WD_", "PIP_", "PYTHON")) and key.upper() != "PATH"}
    path = os.environ.get("PATH", "")
    pairs = [("Path", path)] + ([("PATH", path)] if duplicate else []) + sorted(environment.items())
    pairs += sorted(PROBES.items()) + [("WD_ENVFIX_SECRET", FIXTURE_SECRET), ("PIP_REQUIRE_VIRTUALENV", "1")]
    assert _start_with_raw_environment(shutil.which(shell), command, pairs) == 0
    report = json.loads(result_path.read_text(encoding="utf-8"))
    assert len(report["path_keys"]) == (2 if duplicate else 1), report     # the fixture really is case-duplicate
    assert "error" not in report, report["error"]
    seen = json.loads(report["child"])
    assert seen["probes"] == PROBES
    # Complete: .NET Framework keeps a PARTIAL copy after the duplicate-key throw (58 of 299 measured), so every
    # parent variable must reach the child, not only the ones that happened to be copied first.
    expected = {key.upper() for key, _ in pairs} - {"WD_ENVFIX_SECRET", "PIP_REQUIRE_VIRTUALENV"}
    assert expected <= {key.upper() for key in seen["keys"]}, sorted(expected - {key.upper() for key in seen["keys"]})
    assert seen["has_path"] is True
    assert seen["WD_ENVFIX_SECRET"] is None          # an empty override still removes a parent variable
    assert seen["PIP_REQUIRE_VIRTUALENV"] is None
    assert seen["WD_ENVFIX_CHILD_ONLY"] == "child"
    assert seen["PYTHONDONTWRITEBYTECODE"] == "1"
    assert report["parent_after"] == {               # only the child's dictionary changed, never this process
        "WD_ENVFIX_SECRET": FIXTURE_SECRET, "PIP_REQUIRE_VIRTUALENV": "1", "WD_ENVFIX_CHILD_ONLY": None,
        "PYTHONDONTWRITEBYTECODE": None, "WD_ENVFIX_PROBE_199": "probe-199",
    }

# --- The one admitted non-.py/.json package file is the exact charter path (Lead v2 2026-10-06).

CHARTER = "docs/architecture/IDLE_AUTONOMY_CHARTER.md"
PACKAGE_PATH_CASES = {
    CHARTER: None,
    "docs/architecture/OTHER.md": "must be .py or .json",
    "README.md": "must be .py or .json",
    "docs/architecture/idle_autonomy_charter.md": "must be .py or .json",
    "Docs/architecture/IDLE_AUTONOMY_CHARTER.md": "must be .py or .json",
    "x/docs/architecture/IDLE_AUTONOMY_CHARTER.md": "must be .py or .json",
    "docs/architecture/IDLE_AUTONOMY_CHARTER.md.txt": "must be .py or .json",
    "docs/architecture/IDLE_AUTONOMY_CHARTER.MD": "must be .py or .json",
    "../docs/architecture/IDLE_AUTONOMY_CHARTER.md": "unsafe bridge code package path",
    "docs/../docs/architecture/IDLE_AUTONOMY_CHARTER.md": "unsafe bridge code package path",
    "docs/./architecture/IDLE_AUTONOMY_CHARTER.md": "unsafe bridge code package path",
    "/docs/architecture/IDLE_AUTONOMY_CHARTER.md": "unsafe bridge code package path",
    "docs\\architecture\\IDLE_AUTONOMY_CHARTER.md": "unsafe bridge code package path",
    "C:/docs/architecture/IDLE_AUTONOMY_CHARTER.md": "unsafe bridge code package path",
    "docs//architecture/IDLE_AUTONOMY_CHARTER.md": "unsafe bridge code package path",
}


@pytest.mark.skipif(not ENV_SHELLS, reason="Windows PowerShell is required")
@pytest.mark.parametrize("shell", ENV_SHELLS, ids=lambda value: value.split(".")[0])
@pytest.mark.parametrize("relative", sorted(PACKAGE_PATH_CASES))
def test_only_the_exact_charter_path_is_admitted_beside_py_and_json(tmp_path: Path, shell: str, relative: str):
    definition = json.loads(json.dumps(DEFINITION))
    definition["python_files"] = [path for path in definition["python_files"] if path != relative] + [relative]
    path = tmp_path / "bridge-code-files.json"
    path.write_text(json.dumps(definition), encoding="utf-8")
    script = (f"$ErrorActionPreference = 'Stop'; . '{str(REBOOT / 'BridgeCodeContext.ps1').replace(chr(39), chr(39) * 2)}'; "
              f"try {{ $d = (Get-WdBridgeCodePackageDefinition -Path '{str(path).replace(chr(39), chr(39) * 2)}').Definition; "
              "'ADMITTED:' + @($d.python_files).Count } catch { 'REFUSED:' + $_.Exception.Message }")
    result = subprocess.run([shutil.which(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, timeout=120)
    lines = [line for line in result.stdout.splitlines() if line.startswith(("ADMITTED:", "REFUSED:"))]
    assert len(lines) == 1, result.stdout + result.stderr
    expected = PACKAGE_PATH_CASES[relative]
    if expected is None:
        assert lines[0] == f"ADMITTED:{len(definition['python_files'])}"
    else:
        assert lines[0].startswith("REFUSED:") and expected in lines[0], lines[0]

# --- Declared data files (charter + schema JSON) are admitted by exact path into the manifest entries and the
# integrity enumeration (Lead P0 2026-10-06: entries returned 90 of 96 for the ca6f664e definition).

DATA_FILES = {
    "docs/architecture/IDLE_AUTONOMY_CHARTER.md": b"# charter fixture\n",
    "schemas/v3_13_0/fixture.v1.json": b'{"type": "object"}\n',
}


def _stage_bundle_with_data(tmp_path: Path) -> Path:
    bundle = _stage_fake_bundle(tmp_path)
    code_root = bundle / "tools-bootstrap"
    definition = json.loads((bundle / "bridge-code-files.json").read_text(encoding="utf-8"))
    manifest = json.loads((bundle / "deployment-manifest.json").read_text(encoding="utf-8"))
    for relative, blob in DATA_FILES.items():
        (code_root / relative).parent.mkdir(parents=True, exist_ok=True)
        (code_root / relative).write_bytes(blob)
        definition["python_files"].append(relative)
        manifest["files"][f"tools-bootstrap/{relative}"] = hashlib.sha256(blob).hexdigest().upper()
    (bundle / "bridge-code-files.json").write_text(json.dumps(definition, indent=2) + "\n", encoding="utf-8")
    manifest["files"]["bridge-code-files.json"] = hashlib.sha256(
        (bundle / "bridge-code-files.json").read_bytes()).hexdigest().upper()
    (bundle / "deployment-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return bundle


def _integrity(bundle: Path, extra: str = "") -> subprocess.CompletedProcess:
    context = str(REBOOT / "BridgeCodeContext.ps1").replace("'", "''")
    literal = str(bundle).replace("'", "''")
    return _run_pwsh(
        f"$ErrorActionPreference = 'Stop'; . '{context}'; "
        f"$deployment = Get-Content -LiteralPath '{literal}\\deployment-manifest.json' -Raw | ConvertFrom-Json; "
        f"$definition = (Get-WdBridgeCodePackageDefinition -Path '{literal}\\bridge-code-files.json').Definition; "
        f"{extra}"
        f"$r = Assert-WdBridgeCodePackageIntegrity -BundleRoot '{literal}' -Deployment $deployment "
        "-Definition $definition; 'FILES:' + $r.FileCount"
    )


@pytest.mark.skipif(
    PWSH is None or not HAS_BRIDGE_PYTHON,
    reason="PowerShell or the pinned bridge interpreter is unavailable",
)
def test_declared_data_files_are_verified_by_exact_path_and_extras_fail_closed(tmp_path: Path):
    bundle = _stage_bundle_with_data(tmp_path)
    code_root = bundle / "tools-bootstrap"
    manifest = json.loads((bundle / "deployment-manifest.json").read_text(encoding="utf-8"))
    package_entries = [name for name in manifest["files"] if name.startswith("tools-bootstrap/")]
    ok = _integrity(bundle)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"FILES:{len(package_entries)}" in ok.stdout          # every declared data file is an entry

    charter = code_root / "docs" / "architecture" / "IDLE_AUTONOMY_CHARTER.md"
    original = charter.read_bytes()
    charter.write_bytes(original + b"tampered\n")
    tampered = _integrity(bundle)
    assert tampered.returncode != 0 and "pinned bridge code hash mismatch: docs/architecture/IDLE_AUTONOMY_CHARTER.md" \
        in tampered.stdout + tampered.stderr
    charter.write_bytes(original)

    for stray in (code_root / "docs" / "architecture" / "OTHER.md", code_root / "docs" / "README.md",
                  code_root / "schemas" / "v3_13_0" / "extra.v1.json"):
        stray.write_bytes(b"extra\n")
        extra = _integrity(bundle)
        assert extra.returncode != 0, stray
        assert "unexpected file inside pinned bridge code package" in extra.stdout + extra.stderr, stray
        stray.unlink()

    # A manifest entry that the definition does not declare is never admitted by its folder.
    undeclared = code_root / "docs" / "architecture" / "UNDECLARED.md"
    undeclared.write_bytes(b"undeclared\n")
    digest = hashlib.sha256(b"undeclared\n").hexdigest().upper()
    listed = _integrity(bundle, "$deployment.files | Add-Member -NotePropertyName "
                                "'tools-bootstrap/docs/architecture/UNDECLARED.md' -NotePropertyValue "
                                f"'{digest}'; ")
    assert listed.returncode != 0
    assert "unexpected file inside pinned bridge code package: docs/architecture/UNDECLARED.md" \
        in listed.stdout + listed.stderr
    undeclared.unlink()

    missing = _integrity(bundle, "$deployment.files.PSObject.Properties.Remove("
                                 "'tools-bootstrap/schemas/v3_13_0/fixture.v1.json'); ")
    assert missing.returncode != 0
    assert "deployed bundle does not carry pinned bridge code file: schemas/v3_13_0/fixture.v1.json" \
        in missing.stdout + missing.stderr

    cache = code_root / "schemas" / "__pycache__"
    cache.mkdir()
    cached = _integrity(bundle)
    assert cached.returncode != 0 and "bytecode cache inside pinned bridge code package" in cached.stdout + cached.stderr
    cache.rmdir()

    target = tmp_path / "outside"
    target.mkdir()
    junction = code_root / "docs" / "linked"
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target)], capture_output=True, text=True)
    assert made.returncode == 0, made.stdout + made.stderr
    try:
        reparse = _integrity(bundle)
        assert reparse.returncode != 0
        assert "reparse point inside pinned bridge code package" in reparse.stdout + reparse.stderr
    finally:
        os.rmdir(junction)

    again = _integrity(bundle)
    assert again.returncode == 0, again.stdout + again.stderr

# --- Byte-reproducible python site (install of 83da16a7 refused python-site/bin/jsonschema.exe, 2026-10-06 18:46Z):
# pip writes a launcher for every wheel console script whose zip entry carries the current time unless
# SOURCE_DATE_EPOCH is set, so stage and install produced different launcher and RECORD hashes.


def _write_console_script_wheel(path: Path, name: str, version: str, module: str) -> str:
    dist_info = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{module}/__init__.py", "def main():\n    return 0\n")
        archive.writestr(f"{dist_info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        archive.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{dist_info}/entry_points.txt", f"[console_scripts]\n{module}-cli = {module}:main\n")
        archive.writestr(f"{dist_info}/RECORD", "")
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.skipif(not ENV_SHELLS or not HAS_BRIDGE_PYTHON,
                    reason="Windows PowerShell and the pinned bridge interpreter are required")
@pytest.mark.parametrize("shell", ENV_SHELLS, ids=lambda value: value.split(".")[0])
def test_python_site_is_byte_reproducible_including_console_script_launchers(tmp_path: Path, shell: str):
    module = "wdscript"
    source = tmp_path / "src-wheels"
    source.mkdir()
    wheel = "wdfake-0.1.0-py3-none-any.whl"   # _fake_definition pins the distribution name wdfake
    sha256 = _write_console_script_wheel(source / wheel, "wdfake", "0.1.0", module)
    definition_path = tmp_path / "bridge-code-files.json"
    definition_path.write_text(json.dumps(_fake_definition(wheel, sha256, module)), encoding="utf-8")
    quote = lambda value: str(value).replace("'", "''")  # noqa: E731
    runs = [tmp_path / "run1", tmp_path / "run2"]
    install = (
        "Install-WdBridgePythonSite -Definition $definition -PythonExecutable '{python}' "
        "-WheelDirectory '{run}\\wheels' -SiteDirectory '{run}\\site' -WorkDirectory '{run}\\work' -WheelSource '{src}'"
    )
    script = f"""
$ErrorActionPreference = 'Stop'
. '{quote(REBOOT / "BridgeCodeContext.ps1")}'
$definition = (Get-WdBridgeCodePackageDefinition -Path '{quote(definition_path)}').Definition
$first = {install.format(python=quote(BRIDGE_PYTHON), run=quote(runs[0]), src=quote(source))}
Start-Sleep -Seconds 3
$env:SOURCE_DATE_EPOCH = '1700000000'
$second = {install.format(python=quote(BRIDGE_PYTHON), run=quote(runs[1]), src=quote(source))}
$out = [ordered]@{{ first = [ordered]@{{}}; second = [ordered]@{{}} }}
foreach ($key in @($first.Site.Keys)) {{ $out.first[$key] = $first.Site[$key] }}
foreach ($key in @($second.Site.Keys)) {{ $out.second[$key] = $second.Site[$key] }}
'SITES:' + ($out | ConvertTo-Json -Depth 4 -Compress)
"""
    # Each shell builds its own default module path: a pwsh 7 PSModulePath inherited by Windows PowerShell 5.1
    # hides Microsoft.PowerShell.Utility (Get-FileHash).
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() not in ("SOURCE_DATE_EPOCH", "PSMODULEPATH")}
    result = subprocess.run([shutil.which(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-Command", script], capture_output=True, text=True, timeout=600, env=environment)
    lines = [line for line in result.stdout.splitlines() if line.startswith("SITES:")]
    assert result.returncode == 0 and len(lines) == 1, result.stdout + result.stderr
    sites = json.loads(lines[0].removeprefix("SITES:"))
    launcher = f"python-site/bin/{module}-cli.exe"
    assert launcher in sites["first"], sorted(sites["first"])        # the fixture really generates a launcher
    assert any(key.endswith(".dist-info/RECORD") for key in sites["first"])
    # Every file, launcher and RECORD included, hashes the same across a clock tick and despite an inherited
    # SOURCE_DATE_EPOCH: the site the installer re-materializes matches the staged manifest.
    assert sites["first"] == sites["second"]
    blob = (runs[0] / "site" / "bin" / f"{module}-cli.exe").read_bytes()
    stamped = zipfile.ZipFile(io.BytesIO(blob[blob.find(b"PK\x03\x04"):]))
    assert stamped.infolist()[0].date_time == (1980, 1, 1, 0, 0, 0)   # the fixed epoch, not the clock


# --- RCO checker entrypoints (Rule 9a gate checks through the pinned wrapper) ---

RCO_CHECKER_ENTRYPOINTS = {
    "rco_changes_requested": "tools/check_bridge_changes_requested.py",
    "rco_pass_present": "tools/check_rco_pass_present.py",
}


def test_rco_checkers_are_published_entrypoints_and_import_smoked():
    """The pinned wrapper refuses any tool outside python_entrypoints, so an
    RCO asked to run a checker "via WD_BRIDGE_PYTHON_WRAPPER" gets native exit
    1 before Python starts unless both checkers are published here."""
    entrypoints = DEFINITION["python_entrypoints"]
    for name, path in RCO_CHECKER_ENTRYPOINTS.items():
        assert entrypoints.get(name) == path, (name, entrypoints.get(name))
        assert path in DEFINITION["python_files"], path
    smoke = DEFINITION["import_smoke"]["package_modules"]
    for module in ("tools.check_bridge_changes_requested", "tools.check_rco_pass_present"):
        assert module in smoke, module
    # Publishing is per path, never a pattern: no other check_* tool rides along.
    published_checkers = {
        path for path in entrypoints.values() if Path(path).name.startswith("check_")
    }
    assert published_checkers == set(RCO_CHECKER_ENTRYPOINTS.values())


def _rco_pass_event(head: str, task_id: str) -> dict:
    # Same minimal shape as tests/tools/test_check_rco_pass_present.py CLI tests.
    return {
        "ts_utc": "2026-06-03T12:00:00Z",
        "agent": "claude-rco-1",
        "agent_uuid": "2b2f6ff9-06c2-4ec8-b526-f10071ce7103",
        "type": "decision",
        "status": "rco_pass",
        "task_id": task_id,
        "message": f"RCO_PASS present at exact head {head}",
        "payload": {},
        "severity": "",
        "to": "",
        "paths": [],
        "write_scope": [],
        "run_id": "",
        "pid": 0,
        "cwd": "",
    }


@pytest.mark.skipif(
    PWSH is None or not HAS_BRIDGE_PYTHON,
    reason="PowerShell or the pinned bridge interpreter is unavailable",
)
def test_pinned_wrapper_runs_both_rco_checkers_with_their_native_exit_codes(tmp_path: Path):
    """Both checkers run through a disposable hash-anchored package built from
    THIS checkout's definition: entrypoint names and the packaged closure come
    from bridge-code-files.json, the bytes from the committed sources."""
    entrypoints = {
        name: path
        for name, path in DEFINITION["python_entrypoints"].items()
        if path in RCO_CHECKER_ENTRYPOINTS.values()
    }
    assert set(entrypoints.values()) == set(RCO_CHECKER_ENTRYPOINTS.values()), entrypoints
    closure, third_party = _intra_repo_closure(sorted(entrypoints.values()))
    assert third_party == set(), sorted(third_party)
    assert closure <= set(DEFINITION["python_files"]), sorted(closure - set(DEFINITION["python_files"]))
    real_files = tuple(sorted(closure)) + ("configs/bridge_identity_registry.json",)
    bundle = _stage_fake_bundle(tmp_path, real_files=real_files, real_entrypoints=entrypoints)
    wrapper = str(bundle / "Invoke-WdBridgePython.ps1").replace("'", "''")
    head = "abcdef1234567890abcdef1234567890abcdef12"
    task = "waggledance/fable-5/checker-entrypoint-fixture"
    with_pass = tmp_path / "with-pass.jsonl"
    with_pass.write_text(json.dumps(_rco_pass_event(head, task), sort_keys=True) + "\n", encoding="utf-8")
    silent = tmp_path / "silent.jsonl"
    silent.write_text("", encoding="utf-8")
    # An EXISTING (empty) spool/accepted-v1 sends the accepted-queue preflight
    # past its absent-namespace fast path, which is the only branch that takes
    # the host-wide Global publication mutex, straight to its missing drain
    # helper refusal. No mutex, no PowerShell child (P1808-T1).
    empty_root = tmp_path / "empty-bridge-root"
    (empty_root / "shared").mkdir(parents=True)
    (empty_root / "spool" / "accepted-v1").mkdir(parents=True)
    caller_cwd = tmp_path / "caller"
    caller_cwd.mkdir()

    def literal(value) -> str:
        if value == "-VerifyPackage":
            return value              # the wrapper's own switch, never quoted
        return "'" + str(value).replace("'", "''") + "'"

    cases = {
        "pass_at_head": ["tools/check_rco_pass_present.py", "--task-id", task, "--head", head,
                         "--events", str(with_pass), "--author-agent", "codex-lead-1"],
        "pass_at_head_verified": ["-VerifyPackage", "tools/check_rco_pass_present.py", "--task-id", task,
                                  "--head", head, "--events", str(with_pass),
                                  "--author-agent", "codex-lead-1"],
        "pass_absent": ["tools/check_rco_pass_present.py", "--task-id", task, "--head", head,
                        "--events", str(silent), "--author-agent", "codex-lead-1"],
        "malformed_head": ["tools/check_rco_pass_present.py", "--task-id", task, "--head", "ABC",
                           "--events", str(with_pass), "--author-agent", "codex-lead-1"],
        "self_review": ["tools/check_rco_pass_present.py", "--task-id", task, "--head", head,
                        "--events", str(with_pass), "--rco-agent", "claude-rco-1",
                        "--author-agent", "claude-rco-1"],
        "changes_help": ["tools/check_bridge_changes_requested.py", "--help"],
        "changes_unverified_queue": ["tools/check_bridge_changes_requested.py", "--task-id", task,
                                     "--from-agent", "codex-lead-1", "--bridge-root", str(empty_root),
                                     "--json"],
    }
    runs = "\n".join(
        # Join records with LF ourselves: Out-String could wrap a long JSON line.
        f"$out = @(& '{wrapper}' {' '.join(literal(arg) for arg in argv)} 2>&1 | "
        "ForEach-Object { [string]$_ }) -join \"`n\"\n"
        f"$results[{literal(name)}] = [ordered]@{{ exit = $LASTEXITCODE; out = $out }}"
        for name, argv in cases.items()
    )
    script = f"""
$ErrorActionPreference = 'Stop'
$env:PYTHONPATH = 'C:\\task\\worktree'
$env:PYTHONDONTWRITEBYTECODE = $null
Set-Location -LiteralPath {literal(caller_cwd)}
$results = [ordered]@{{}}
{runs}
$results['after'] = [ordered]@{{
    pythonpath = [string]$env:PYTHONPATH
    dontwrite = [string]$env:PYTHONDONTWRITEBYTECODE
    cwd = (Get-Location).Path
}}
$results | ConvertTo-Json -Depth 4 -Compress
"""
    # This fixture runs against disposable synthetic event logs that carry no
    # history descriptor; narrowly clear any inherited WD_BRIDGE_EXPECTED_HISTORY
    # in this child without touching parent env or weakening history checks.
    anchor: dict[str, str | None] = {
        "WD_REBOOT_EXPECTED_MANIFEST_HASH": _manifest_anchor(bundle),
        "WD_BRIDGE_PYTHON": BRIDGE_PYTHON,
        "WD_BRIDGE_EXPECTED_HISTORY": None,
    }
    result = _run_pwsh(script, env=anchor)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads([line for line in result.stdout.splitlines() if line.strip()][-1])
    # Native exit codes travel through the wrapper unchanged.
    assert report["pass_at_head"]["exit"] == 0, report["pass_at_head"]
    assert "RCO_PASS present at exact head" in report["pass_at_head"]["out"]
    assert report["pass_absent"]["exit"] == 3, report["pass_absent"]
    assert report["malformed_head"]["exit"] == 2, report["malformed_head"]
    assert report["self_review"]["exit"] != 0, report["self_review"]
    assert report["changes_help"]["exit"] == 0, report["changes_help"]
    assert "--from-agent" in report["changes_help"]["out"]
    # The fixture package ships no Drain-AcceptedBridgeQueue.ps1, so with an
    # existing queue namespace the peer-block checker refuses on the missing
    # drain helper (exit 2) and never reports clear_to_merge. This is a
    # fixture-only refusal: the PowerShell drain child, BridgeNamedMutex.ps1 and
    # the PATH-resolved interpreter are NOT exercised here (P1808-R1).
    unverified = report["changes_unverified_queue"]
    assert unverified["exit"] == 2, unverified
    verdict = json.loads(
        [line for line in unverified["out"].splitlines() if line.startswith("{")][-1]
    )
    assert verdict["clear_to_merge"] is False, verdict
    assert verdict["decision"] == "accepted_queue_preflight_failed", verdict
    assert (
        verdict["accepted_queue_preflight"]["decision"]
        == "accepted_queue_drain_helper_missing"
    ), verdict
    assert report["pass_at_head_verified"]["exit"] == 0, report["pass_at_head_verified"]
    # Caller environment and cwd are restored after every call.
    assert report["after"]["pythonpath"] == "C:\\task\\worktree"
    assert report["after"]["dontwrite"] == ""
    assert report["after"]["cwd"].rstrip("\\") == str(caller_cwd).rstrip("\\")
    # -B and PYTHONDONTWRITEBYTECODE: no bytecode cache anywhere in the package.
    assert not list(bundle.rglob("__pycache__")), list(bundle.rglob("__pycache__"))
    assert not list(bundle.rglob("*.pyc"))
    # A packaged module that is NOT a published entrypoint is still refused.
    sibling = _run_pwsh(
        f"$ErrorActionPreference='Stop'; & '{wrapper}' tools/bridge_named_mutex.py", env=anchor
    )
    assert sibling.returncode != 0
    assert "outside the packaged entrypoints" in (sibling.stdout + sibling.stderr)
    # Non-weakening control: when a synthetic history pin IS explicitly set on
    # this child, the checker still refuses the unpinned fixture log (exit 2).
    pin_cmd = " ".join(literal(arg) for arg in cases["pass_at_head"])
    pinned = _run_pwsh(
        f"$ErrorActionPreference='Stop'; $out = @(& '{wrapper}' {pin_cmd} 2>&1 | "
        "ForEach-Object { [string]$_ }) -join \"`n\"; "
        "[ordered]@{ exit = $LASTEXITCODE; out = $out } | ConvertTo-Json -Compress",
        env={**anchor, "WD_BRIDGE_EXPECTED_HISTORY": "wd-history-v1-1-2-" + ("a" * 64)},
    )
    assert pinned.returncode == 0, pinned.stdout + pinned.stderr
    pinned_report = json.loads([line for line in pinned.stdout.splitlines() if line.strip()][-1])
    assert pinned_report["exit"] == 2, pinned_report
    assert "missing or inconsistent bridge history pin" in pinned_report["out"], pinned_report


def _instrumented_preflight(monkeypatch):
    """Import the committed preflight with every mutex and child-process seam
    replaced by recorders, so no test here touches a live Global mutex."""
    monkeypatch.syspath_prepend(str(ROOT))
    import contextlib

    import tools.bridge_accepted_queue_preflight as preflight

    calls: list[str] = []

    @contextlib.contextmanager
    def recording_lease(label):
        calls.append(label)
        yield

    def refuse(label):
        def _refuse(*args, **kwargs):
            calls.append(label)
            raise AssertionError(f"{label} must not be reached")
        return _refuse

    monkeypatch.setattr(
        preflight, "_bridge_queue_publication_lease",
        lambda: recording_lease("queue_publication_mutex"))
    monkeypatch.setattr(
        preflight, "_bridge_append_mutex_lease",
        lambda: recording_lease("append_mutex"))
    monkeypatch.setattr(preflight, "create_bridge_named_mutex", refuse("named_mutex"))
    monkeypatch.setattr(preflight.subprocess, "run", refuse("subprocess"))
    return preflight, calls


def test_wrapper_fixture_queue_shape_never_reaches_the_live_publication_mutex(
    tmp_path: Path, monkeypatch
):
    """P1808-T1 isolation proof on the committed source, never on the live
    mutex: the fixture's queue shape (existing empty spool/accepted-v1, no
    drain helper) refuses before any lease or PowerShell child. The twin, an
    ABSENT namespace, does take the publication lease here (a recorder), so the
    instrumentation is shown to observe that branch."""
    preflight, calls = _instrumented_preflight(monkeypatch)
    missing_helper = tmp_path / "no-bin" / "Drain-AcceptedBridgeQueue.ps1"

    fixture_root = tmp_path / "fixture-shape"
    (fixture_root / "shared").mkdir(parents=True)
    (fixture_root / "spool" / "accepted-v1").mkdir(parents=True)
    report = preflight.check_accepted_queue_complete(
        bridge_root=fixture_root, drain_script=missing_helper)
    assert report["ok"] is False and report["complete"] is False, report
    assert report["decision"] == "accepted_queue_drain_helper_missing", report
    assert calls == [], calls

    absent_root = tmp_path / "absent-shape"
    (absent_root / "shared").mkdir(parents=True)
    twin = preflight.check_accepted_queue_complete(
        bridge_root=absent_root, drain_script=missing_helper)
    assert twin["decision"] == "accepted_queue_absent", twin
    assert calls == ["queue_publication_mutex"], calls


@pytest.mark.skipif(not HAS_BRIDGE_PYTHON or not PWSH, reason="Windows bundle fixture")
@pytest.mark.parametrize("shell", sorted({PS, PWSH}))
def test_launcher_delivers_only_manifest_bound_history(tmp_path, monkeypatch, shell):
    monkeypatch.setitem(globals(), "PWSH", shell)
    monkeypatch.delenv("PSModulePath", raising=False)
    bundle = _stage_fake_bundle(tmp_path)
    token = "wd-history-v1-9-17-" + "a" * 64
    name = "wd-mind-history-prefix.json"
    descriptor = bundle / name
    descriptor.write_text(json.dumps({
        "schema": "wd.mind-history-prefix.v1", "generation": token,
        "offset": 17, "prefix_sha256": "a" * 64,
        "file_identity": "windows-v1:12345678:0123456789abcdef",
    }), encoding="utf-8")
    manifest = json.loads((bundle / "deployment-manifest.json").read_bytes())
    manifest["files"][name] = hashlib.sha256(descriptor.read_bytes()).hexdigest().upper()
    (bundle / "deployment-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    script = f"""
$ErrorActionPreference = 'Stop'
$root = '{str(bundle).replace("'", "''")}'
. (Join-Path $root 'BridgeCodeContext.ps1')
$deployment = (Read-WdBridgeCodeJsonSnapshot (Join-Path $root 'deployment-manifest.json')).Object
$env:WD_BRIDGE_EXPECTED_HISTORY = $null
$argsMap = @{{
    BundleRoot=$root; Deployment=$deployment; DefinitionPath=(Join-Path $root 'bridge-code-files.json')
    PythonExecutable='{BRIDGE_PYTHON}'; Generation=('0'*40); RuntimeRoot=(Join-Path $root 'runtime')
    SkipImportSmoke=$true
}}
$listed = $deployment.files
$deployment.files = [pscustomobject]@{{}}
if ($null -ne (Get-WdBridgeHistoryPin $root $deployment)) {{ throw 'unexpected pin' }}
$env:WD_BRIDGE_EXPECTED_HISTORY = 'old'
try {{ Get-WdBridgeHistoryPin $root $deployment; throw 'accepted stale pin' }}
catch {{ if ($_.Exception.Message -notmatch 'unexpected inherited history pin') {{ throw }} }}
$env:WD_BRIDGE_EXPECTED_HISTORY = $null
$deployment.files = $listed
$deployment.files.'{name}' = $deployment.files.'{name}'.ToLowerInvariant()
$context = Initialize-WdBridgeCodeContext @argsMap
if ($env:WD_BRIDGE_EXPECTED_HISTORY -cne '{token}' -or
    $context.discovery_environment['WD_BRIDGE_EXPECTED_HISTORY'] -cne '{token}') {{ throw 'history not exported' }}
$env:WD_BRIDGE_EXPECTED_HISTORY = 'different'
try {{ Initialize-WdBridgeCodeContext @argsMap | Out-Null; throw 'accepted conflict' }}
catch {{ if ($_.Exception.Message -notmatch 'history pin conflict') {{ throw }} }}
$env:WD_BRIDGE_EXPECTED_HISTORY = $null
[IO.File]::AppendAllText((Join-Path $root '{name}'), ' ')
try {{ Initialize-WdBridgeCodeContext @argsMap | Out-Null; throw 'accepted tampering' }}
catch {{ if ($_.Exception.Message -notmatch 'history descriptor hash') {{ throw }} }}
if ($env:WD_BRIDGE_EXPECTED_HISTORY) {{ throw 'leaked history' }}
foreach ($bad in @('wd-history-v1-17-17-', 'wd-history-v1-1-671088641-')) {{
    $file = Join-Path $root '{name}'
    $content = @{{schema='wd.mind-history-prefix.v1';generation=($bad + ('a'*64))}}
    [IO.File]::WriteAllText($file, ($content | ConvertTo-Json -Compress))
    $deployment.files.'{name}' = (Get-FileHash $file).Hash
    try {{ Get-WdBridgeHistoryPin $root $deployment; throw 'accepted bounds' }}
    catch {{ if ($_.Exception.Message -notmatch 'history descriptor generation') {{ throw }} }}
}}
[IO.File]::WriteAllText($file, ('x'*4097))
try {{ Get-WdBridgeHistoryPin $root $deployment; throw 'accepted oversize' }}
catch {{ if ($_.Exception.Message -notmatch 'history descriptor size') {{ throw }} }}
Write-Output 'verified'
"""
    result = _run_pwsh(script, env={"WD_REBOOT_EXPECTED_MANIFEST_HASH": _manifest_anchor(bundle)})
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("verified")
