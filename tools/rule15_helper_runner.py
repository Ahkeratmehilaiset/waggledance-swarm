"""Rule 15 helper runner: asks one third-platform helper for a full-diff review of one change.

Status: BUILD PART, INACTIVE. Rule 15 is not in force. This module runs only from the pinned workflow
`.github/workflows/rule15-helper.yml` on `main`; it is never run on a lane host and no lane text
reaches the helper through it.

What it does, in order (contract: docs/architecture/RULE15_HELPER_RUNNER_V1.md):

1. Inputs are the base commit, the head commit and the provider key of the policy. Nothing else.
2. It fetches the two commits into an empty bare repository (no checkout, no hooks, no code of the change
   is run) and derives the change from the two trees: the change manifest (every changed path with both
   blob ids) and the rendered unified diff.
3. It refuses to send (outcome "refused", no request leaves the runner) when any path is outside the
   helper scope, when any part of a path (a directory name or the file name) matches a never-send name,
   when a file is binary, a symbolic link or a submodule, when the diff holds credential-like text or
   personal data, or when the diff is larger than the limit. The diff is never truncated.
4. It builds the request from the fixed template and the full diff. The request is immutable: its digest
   covers provider, model, template, base, head, both change digests and the generation settings.
5. A substantive answer (pass, negative, or a received answer that is not a valid verdict) is final for
   that provider and that head. Only a transport failure may be retried, with the same request digest.
6. It writes one row per attempt. The row binds provider, model, base, head, the change manifest digest,
   the digest and byte count of the diff that was sent, the digest of the raw response and the times.

Only the Python standard library is used. The provider key is read from the environment variable named in
the policy and is never written to a row, a log line or an exception text.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request

POLICY_SCHEMA = "wd.rule15.helper-policy.v1"
ROW_SCHEMA = "wd.rule15.helper-row.v1"
VERDICT_PREFIX = "RULE15-HELPER-VERDICT:"
# Any line that looks like a verdict line, whatever its case or its separators. An answer that holds two
# such lines is ambiguous and is never a pass, even when one of them is the exact line.
VERDICT_LIKE = re.compile(r"(?i)rule\W{0,3}15\W{0,3}helper\W{0,3}verdict")
SUBSTANTIVE = ("pass", "negative", "invalid")       # final for one provider at one head
RETRYABLE = ("transport_failure",)                  # may be sent again with the same request digest
OUTCOMES = SUBSTANTIVE + RETRYABLE + ("refused",)
APIS = ("openai-chat", "gemini-generate-content")
COMMIT_ID = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_POLICY_KEYS = {"schema", "sendable_path_patterns", "never_send_name_patterns", "content_refusal_patterns",
                "limits", "generation", "providers", "template_path", "template_sha256"}
_LIMIT_KEYS = {"max_files", "max_diff_bytes", "max_attempts", "timeout_seconds", "max_response_bytes"}
_GENERATION_KEYS = {"temperature", "max_output_tokens"}
_PROVIDER_KEYS = {"platform", "api", "endpoint", "model", "key_env"}
_REGULAR_MODES = ("100644", "100755", "000000")
_PLACEHOLDERS = ("{base}", "{head}", "{change_manifest_sha256}", "{diff_sha256}", "{diff_bytes}", "{diff}")


class PolicyError(ValueError):
    """The policy file is not usable; nothing is sent."""


class RunnerError(RuntimeError):
    """The runner could not establish the change; nothing is sent."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


# --------------------------------------------------------------------------------------------------
# policy
# --------------------------------------------------------------------------------------------------


def _exact_keys(name: str, value: object, keys: set[str]) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        got = sorted(value) if isinstance(value, dict) else type(value).__name__
        raise PolicyError(f"{name} must have exactly the keys {sorted(keys)}; got {got}")
    return value


def _positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PolicyError(f"{name} must be a positive integer")
    return value


def _pattern_list(name: str, value: object) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(p, str) and p for p in value):
        raise PolicyError(f"{name} must be a non-empty list of non-empty strings")
    if len(set(value)) != len(value):
        raise PolicyError(f"{name} holds a duplicate")
    for pattern in value:
        if pattern.startswith("/") or "\\" in pattern or ".." in pattern.split("/"):
            raise PolicyError(f"{name}: pattern {pattern!r} is not a repository-relative path pattern")
    return value


def _name_pattern_list(name: str, value: object) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(p, str) and p for p in value):
        raise PolicyError(f"{name} must be a non-empty list of non-empty strings")
    if len({p.lower() for p in value}) != len(value):
        raise PolicyError(f"{name} holds a duplicate")
    for pattern in value:
        if "/" in pattern or "\\" in pattern or "**" in pattern or not pattern.strip("*") or not pattern.isascii():
            raise PolicyError(f"{name}: pattern {pattern!r} is not a pattern for one part of a path")
    return value


def validate_policy(policy: object) -> dict:
    """Return the policy unchanged when its shape is exact; raise PolicyError otherwise.

    Unknown keys are refused, so a field the runner does not understand can never loosen it silently.
    """
    policy = _exact_keys("policy", policy, _POLICY_KEYS)
    if policy["schema"] != POLICY_SCHEMA:
        raise PolicyError(f"policy schema must be {POLICY_SCHEMA}")
    _pattern_list("sendable_path_patterns", policy["sendable_path_patterns"])
    _name_pattern_list("never_send_name_patterns", policy["never_send_name_patterns"])
    rules = policy["content_refusal_patterns"]
    if not isinstance(rules, list) or not rules:
        raise PolicyError("content_refusal_patterns must be a non-empty list")
    seen = set()
    for rule in rules:
        rule = _exact_keys("content_refusal_patterns entry", rule, {"id", "regex"})
        if not isinstance(rule["id"], str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", rule["id"]) or rule["id"] in seen:
            raise PolicyError("content_refusal_patterns ids must be unique lower-case names")
        seen.add(rule["id"])
        try:
            re.compile(rule["regex"])
        except (re.error, TypeError) as exc:
            raise PolicyError(f"content_refusal_patterns {rule['id']}: bad regex") from exc
    limits = _exact_keys("limits", policy["limits"], _LIMIT_KEYS)
    for key in sorted(_LIMIT_KEYS):
        _positive_int(f"limits.{key}", limits[key])
    generation = _exact_keys("generation", policy["generation"], _GENERATION_KEYS)
    if generation["temperature"] != 0 or isinstance(generation["temperature"], bool):
        raise PolicyError("generation.temperature must be 0")
    _positive_int("generation.max_output_tokens", generation["max_output_tokens"])
    providers = policy["providers"]
    if not isinstance(providers, dict) or not providers:
        raise PolicyError("providers must be a non-empty object")
    platforms = set()
    for key, provider in providers.items():
        if not re.fullmatch(r"[a-z][a-z0-9]{1,15}", key):
            raise PolicyError(f"provider key {key!r} must be a short lower-case name")
        provider = _exact_keys(f"providers.{key}", provider, _PROVIDER_KEYS)
        if provider["api"] not in APIS:
            raise PolicyError(f"providers.{key}.api must be one of {APIS}")
        for field in ("platform", "endpoint", "key_env"):
            if not isinstance(provider[field], str) or not provider[field]:
                raise PolicyError(f"providers.{key}.{field} must be a non-empty string")
        if not isinstance(provider["model"], str):
            raise PolicyError(f"providers.{key}.model must be a string (empty = not configured)")
        if not provider["endpoint"].startswith("https://"):
            raise PolicyError(f"providers.{key}.endpoint must be an https URL")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{3,60}", provider["key_env"]):
            raise PolicyError(f"providers.{key}.key_env must be an environment variable name")
        if provider["platform"] in platforms:
            raise PolicyError("two provider entries name the same platform; a platform counts once")
        platforms.add(provider["platform"])
    for field in ("template_path", "template_sha256"):
        if not isinstance(policy[field], str) or not policy[field]:
            raise PolicyError(f"{field} must be a non-empty string")
    if not SHA256_HEX.fullmatch(policy["template_sha256"]):
        raise PolicyError("template_sha256 must be 64 lower-case hex digits")
    return policy


def load_policy(path: Path) -> tuple[dict, str]:
    """Read and validate the policy file. Returns (policy, sha256 of the file bytes)."""
    raw = Path(path).read_bytes()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PolicyError("policy file is not UTF-8 JSON") from exc
    return validate_policy(parsed), sha256_hex(raw)


def load_template(policy: dict, repo_root: Path) -> bytes:
    """Read the fixed prompt template and check it against the digest the policy pins."""
    raw = (Path(repo_root) / policy["template_path"]).read_bytes()
    if sha256_hex(raw) != policy["template_sha256"]:
        raise PolicyError("prompt template does not match template_sha256 of the policy")
    text = raw.decode("utf-8")
    for placeholder in _PLACEHOLDERS:
        if placeholder not in text:
            raise PolicyError(f"prompt template must hold {placeholder}")
    if text.count("{diff}") != 1:
        raise PolicyError("prompt template must hold {diff} exactly once")
    return raw


# --------------------------------------------------------------------------------------------------
# path and content classification (pure)
# --------------------------------------------------------------------------------------------------


def pattern_to_regex(pattern: str) -> re.Pattern:
    """`**` matches any characters including `/`; `*` matches any characters except `/`; no other wildcard."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def path_matches(path: str, patterns: list[str]) -> bool:
    return any(pattern_to_regex(p).fullmatch(path) for p in patterns)


def never_send_part(path: str, patterns: list[str]) -> str | None:
    """The first part of `path` (a directory name or the file name) that a never-send name matches.

    Case is ignored: the lane hosts treat `MEMORY/` and `memory/` as one directory, and a name such as
    `Get-WdMindSecret.ps1` is as much a never-send name as `secret.txt`. Every part is tested, so a file
    with an ordinary name below a directory called `secrets` or `private` is never sent either.
    """
    regexes = [re.compile("".join("[^/]*" if ch == "*" else re.escape(ch) for ch in p), re.IGNORECASE)
               for p in patterns]
    for part in path.split("/"):
        if any(regex.fullmatch(part) for regex in regexes):
            return part
    return None


def path_shape_problem(path: str) -> str | None:
    """A path the runner will not try to classify. None when the shape is ordinary."""
    if not path or path != path.strip():
        return "empty or padded path"
    if path.startswith("/") or "\\" in path or ":" in path:
        return "not a plain repository-relative path"
    if any(part in ("", ".", "..") for part in path.split("/")):
        return "path has an empty, '.' or '..' part"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return "path has a control character"
    if not path.isascii():
        # A letter that only looks like an ASCII letter would pass a name pattern unseen.
        return "path has a character outside ASCII"
    return None


def classify_entries(entries: list[dict], policy: dict) -> list[dict]:
    """Return the refusals for a change manifest. An empty list means every path may be sent.

    Each entry is {"status", "old_mode", "new_mode", "old_id", "new_id", "path"}. Renames are not
    detected, so both names of a rename are entries of their own and both are classified.
    """
    refusals = []
    if not entries:
        return [{"path": "", "reason": "empty_change"}]
    if len(entries) > policy["limits"]["max_files"]:
        return [{"path": "", "reason": "too_many_files"}]
    for entry in entries:
        path = entry["path"]
        problem = path_shape_problem(path)
        if problem:
            refusals.append({"path": path, "reason": "unclassifiable_path", "detail": problem})
        elif never_send_part(path, policy["never_send_name_patterns"]) is not None:
            refusals.append({"path": path, "reason": "never_send_path"})
        elif not path_matches(path, policy["sendable_path_patterns"]):
            refusals.append({"path": path, "reason": "outside_helper_scope"})
        elif entry["old_mode"] not in _REGULAR_MODES or entry["new_mode"] not in _REGULAR_MODES:
            refusals.append({"path": path, "reason": "not_a_regular_file"})
    return refusals


def scan_content(diff: bytes, policy: dict) -> list[dict]:
    """Refusals for credential-like or otherwise never-send text inside the rendered diff."""
    try:
        text = diff.decode("utf-8")
    except UnicodeDecodeError:
        return [{"path": "", "reason": "diff_not_utf8"}]
    refusals = []
    for rule in policy["content_refusal_patterns"]:
        if re.search(rule["regex"], text):
            refusals.append({"path": "", "reason": "content_pattern", "detail": rule["id"]})
    return refusals


# --------------------------------------------------------------------------------------------------
# change from two trees (git plumbing in an empty bare repository; no checkout)
# --------------------------------------------------------------------------------------------------


def parse_raw_tree_diff(raw: bytes) -> list[dict]:
    """Parse `git diff-tree -r -z --no-renames --full-index <base> <head>` output."""
    entries = []
    fields = raw.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        raise RunnerError("raw tree diff has an odd number of fields")
    for meta, path in zip(fields[0::2], fields[1::2]):
        match = re.fullmatch(rb":(\d{6}) (\d{6}) ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) ([ADMT])", meta)
        if not match:
            raise RunnerError("raw tree diff has a record the runner does not understand")
        try:
            name = path.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RunnerError("a changed path is not UTF-8") from exc
        old_mode, new_mode, old_id, new_id, status = (part.decode("ascii") for part in match.groups())
        entries.append({"status": status, "old_mode": old_mode, "new_mode": new_mode,
                        "old_id": old_id, "new_id": new_id, "path": name})
    entries.sort(key=lambda e: e["path"].encode("utf-8"))
    if len({e["path"] for e in entries}) != len(entries):
        raise RunnerError("raw tree diff names a path twice")
    return entries


def change_manifest(entries: list[dict]) -> bytes:
    """Canonical bytes of the change: one line per changed path, sorted by path bytes.

    The manifest depends only on the two trees, so any party that holds base and head computes the same
    digest, on any host and with any Git version. It binds every changed blob by its object id, binary
    files included.
    """
    lines = []
    for e in sorted(entries, key=lambda e: e["path"].encode("utf-8")):
        lines.append(f"{e['status']} {e['old_mode']} {e['new_mode']} {e['old_id']} {e['new_id']} {e['path']}\n")
    return "".join(lines).encode("utf-8")


def count_diff_headers(diff: bytes) -> int:
    return len(re.findall(rb"(?m)^diff --git ", diff))


_GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}


def _git(repo: Path, *args: str, timeout: int = 300) -> bytes:
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "HOME", "TMP", "TEMP", "TMPDIR")}
    env.update(_GIT_ENV)
    done = subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=" + os.devnull, "-c", "core.quotepath=false",
                           "-c", "core.fsmonitor=false", *args],
                          capture_output=True, env=env, timeout=timeout, check=False)
    if done.returncode != 0:
        command = next((arg for arg in args if not arg.startswith("-")), "")
        raise RunnerError(f"git {command} failed with exit {done.returncode}")
    return done.stdout


def read_entries(repo: Path, base: str, head: str) -> list[dict]:
    """The changed paths between two commits, from the two trees alone. Nothing is rendered."""
    return parse_raw_tree_diff(_git(repo, "diff-tree", "-r", "-z", "--no-renames", "--full-index", base, head))


def read_change(repo: Path, base: str, head: str) -> dict:
    """Derive the change between two commits that are present in `repo` (a bare repository).

    A bare repository reads no attribute file by itself, so the attributes of the head commit are named
    as the source: a file that the repository declares binary or not diffable is then reported as binary
    here, as it is everywhere else, and its content is not rendered.
    """
    entries = read_entries(repo, base, head)
    attributes = "--attr-source=" + head
    numstat = _git(repo, attributes, "diff", "--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                   base, head)
    binary = sorted(rec.split(b"\t", 2)[2].decode("utf-8") for rec in numstat.split(b"\0")
                    if rec.startswith(b"-\t-\t"))
    diff = _git(repo, attributes, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                "--full-index", "--diff-algorithm=myers", "-U3", base, head)
    return {"entries": entries, "binary_paths": binary, "diff": diff}


def fetch_commits(repo: Path, remote_url: str, commits: list[str]) -> None:
    """Create an empty bare repository and fetch exactly the named commits. Nothing is checked out."""
    if not commits or not all(COMMIT_ID.fullmatch(c) for c in commits):
        raise RunnerError("commits must be full commit ids")
    repo.mkdir(parents=True, exist_ok=False)
    _git(repo, "init", "--bare", "--quiet")
    _git(repo, "fetch", "--quiet", "--no-tags", "--depth=1", remote_url, *commits, timeout=900)
    for commit in commits:
        resolved = _git(repo, "rev-parse", "--verify", commit + "^{commit}").decode("ascii").strip()
        if resolved != commit:
            raise RunnerError("a fetched commit does not resolve to the id that was asked for")


# --------------------------------------------------------------------------------------------------
# request, answer, finality (pure)
# --------------------------------------------------------------------------------------------------


def build_prompt(template: bytes, base: str, head: str, manifest_sha256: str, diff: bytes) -> bytes:
    """Fill the fixed template. The diff is inserted whole; no other text is added."""
    values = {"{base}": base, "{head}": head, "{change_manifest_sha256}": manifest_sha256,
              "{diff_sha256}": sha256_hex(diff), "{diff_bytes}": str(len(diff))}
    text = template.decode("utf-8")
    before, after = text.split("{diff}")
    for key, value in values.items():
        before, after = before.replace(key, value), after.replace(key, value)
    return before.encode("utf-8") + diff + after.encode("utf-8")


def request_digest(provider_key: str, provider: dict, policy: dict, policy_sha256: str, base: str, head: str,
                   manifest_sha256: str, diff: bytes) -> str:
    """Digest of everything that defines the request. A retry must reproduce it exactly."""
    return sha256_hex(canonical_json({
        "provider": provider_key, "platform": provider["platform"], "api": provider["api"],
        "endpoint": provider["endpoint"], "model": provider["model"],
        "policy_sha256": policy_sha256, "template_sha256": policy["template_sha256"],
        "generation": policy["generation"], "base": base, "head": head,
        "change_manifest_sha256": manifest_sha256, "diff_sha256": sha256_hex(diff), "diff_bytes": len(diff)}))


def expected_verdict_lines(head: str, diff_sha256: str) -> dict:
    tail = f" head={head} diff_sha256={diff_sha256}"
    return {"pass": f"{VERDICT_PREFIX} PASS{tail}", "negative": f"{VERDICT_PREFIX} NEGATIVE{tail}"}


def parse_answer(text: str, head: str, diff_sha256: str) -> tuple[str, str]:
    """Classify a received answer as ("pass" | "negative" | "invalid", reason).

    A pass needs exactly one verdict line in the whole answer, as its last non-empty line, quoting the
    head and the digest of the diff that was sent. Anything else that mentions a verdict is invalid: a
    second verdict line in any case or spelling, a wrong head or digest, extra words on the line, or a
    verdict that is not last.
    """
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    verdict_lines = [line for line in lines if VERDICT_PREFIX in line or VERDICT_LIKE.search(line)]
    if not verdict_lines:
        return "invalid", "no verdict line"
    if len(verdict_lines) != 1:
        return "invalid", "more than one verdict line"
    non_empty = [line for line in lines if line]
    if non_empty[-1] != verdict_lines[0]:
        return "invalid", "the verdict line is not the last line"
    expected = expected_verdict_lines(head, diff_sha256)
    for outcome in ("pass", "negative"):
        if verdict_lines[0] == expected[outcome]:
            return outcome, "exact verdict line"
    return "invalid", "the verdict line does not quote this head and diff digest exactly"


def decide_send(prior_rows: list[dict], provider_key: str, head: str, request_sha256: str, max_attempts: int) -> dict:
    """Decide from the earlier rows of this provider at this head whether a request may be sent.

    Returns {"send": bool, "attempt": int, "reason": str}. A substantive earlier row is final, whatever its
    base or request digest was: the rule binds finality to the helper and the head.
    """
    mine = [row for row in prior_rows if row.get("provider") == provider_key and row.get("head") == head]
    for row in mine:
        if row.get("outcome") in SUBSTANTIVE:
            return {"send": False, "attempt": 0, "reason": f"final: an earlier row is {row.get('outcome')}"}
    for row in mine:
        if row.get("outcome") not in OUTCOMES:
            return {"send": False, "attempt": 0, "reason": "an earlier row has an outcome the runner does not know"}
    sent = [row for row in mine if row.get("outcome") in RETRYABLE]
    if any(row.get("request_sha256") != request_sha256 for row in sent):
        return {"send": False, "attempt": 0, "reason": "an earlier attempt at this head used a different request"}
    if len(sent) >= max_attempts:
        return {"send": False, "attempt": 0, "reason": "attempt limit reached"}
    return {"send": True, "attempt": len(sent) + 1, "reason": "no substantive earlier row"}


# --------------------------------------------------------------------------------------------------
# provider call
# --------------------------------------------------------------------------------------------------


def provider_request(provider: dict, policy: dict, prompt: str, api_key: str) -> tuple[str, dict, bytes]:
    """Return (url, headers, body) for the provider's API. The key appears only in the headers."""
    generation = policy["generation"]
    if provider["api"] == "openai-chat":
        body = {"model": provider["model"], "temperature": generation["temperature"],
                "max_tokens": generation["max_output_tokens"], "stream": False,
                "messages": [{"role": "user", "content": prompt}]}
        return provider["endpoint"], {"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}, canonical_json(body)
    if provider["api"] == "gemini-generate-content":
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": generation["temperature"],
                                     "maxOutputTokens": generation["max_output_tokens"]}}
        url = provider["endpoint"].rstrip("/") + "/" + provider["model"] + ":generateContent"
        return url, {"x-goog-api-key": api_key, "Content-Type": "application/json"}, canonical_json(body)
    raise PolicyError("unknown provider api")


def read_provider_answer(provider: dict, raw: bytes) -> dict:
    """Extract the answer text and its completion state from a 200 response body.

    Returns {"text": str | None, "complete": bool, "model": str, "problem": str}. A response that is not
    the documented shape, that was cut off, or that holds no text has text None or complete False, and the
    caller records it as an invalid answer.
    """
    out = {"text": None, "complete": False, "model": "", "problem": ""}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        out["problem"] = "response is not UTF-8 JSON"
        return out
    try:
        if provider["api"] == "openai-chat":
            choice = data["choices"][0]
            out["model"] = str(data.get("model", ""))
            out["text"] = choice["message"]["content"]
            out["complete"] = len(data["choices"]) == 1 and choice.get("finish_reason") == "stop"
        else:
            candidate = data["candidates"][0]
            out["model"] = str(data.get("modelVersion", ""))
            out["text"] = "".join(part["text"] for part in candidate["content"]["parts"] if "text" in part)
            out["complete"] = len(data["candidates"]) == 1 and candidate.get("finishReason") == "STOP"
    except (KeyError, IndexError, TypeError):
        out["text"] = None
        out["problem"] = "response does not have the documented shape"
        return out
    if not isinstance(out["text"], str) or not out["text"].strip():
        out["text"] = None
        out["problem"] = "response holds no answer text"
    elif not out["complete"]:
        out["problem"] = "the answer was cut off or did not end normally"
    return out


def http_post(url: str, headers: dict, body: bytes, timeout: int, max_bytes: int) -> tuple[int, bytes]:
    """POST and return (status, body). No redirect is followed.

    Raises OSError (or an http.client exception) when no complete response arrived: that is a transport
    failure and may be retried. A body that ends before its declared length is such a failure too; without
    this check it would be read as a short answer and recorded as final. A body longer than `max_bytes` is
    returned with one byte more than the limit, so the caller can see that an answer did arrive and was
    too large.
    """
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # noqa: D401 - a redirect would carry the key elsewhere
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with opener.open(request, timeout=timeout) as response:
            data = response.read(max_bytes + 1)
            status = response.status
            declared = response.headers.get("Content-Length")
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    if len(data) <= max_bytes and declared is not None and declared.strip().isdigit() and len(data) < int(declared):
        raise OSError("the response ended before its declared length")
    return status, data


# --------------------------------------------------------------------------------------------------
# one run: prepare (nothing is sent), then send
# --------------------------------------------------------------------------------------------------


def prepare(*, policy: dict, policy_sha256: str, provider_key: str, base: str, head: str, change: dict,
            prior_rows: list[dict], store_anomalies: list[str], key_present: bool, runner: dict,
            clock=utc_now) -> dict:
    """Decide whether a request may be sent. Sends nothing.

    Returns a complete row. Its outcome is "refused" (stored as it is; nothing may be sent in this run) or
    "ready" (not a stored outcome: the caller records the start of the attempt and then calls send()).
    """
    if provider_key not in policy["providers"]:
        raise PolicyError("provider is not in the policy")
    if not COMMIT_ID.fullmatch(base) or not COMMIT_ID.fullmatch(head) or base == head:
        raise RunnerError("base and head must be two different full commit ids")
    provider = policy["providers"][provider_key]
    entries, diff = change["entries"], change["diff"]
    manifest_sha256 = sha256_hex(change_manifest(entries))
    row = {"schema": ROW_SCHEMA, "provider": provider_key, "platform": provider["platform"],
           "api": provider["api"], "endpoint": provider["endpoint"], "model": provider["model"],
           "base": base, "head": head, "change_manifest_sha256": manifest_sha256, "changed_paths": len(entries),
           "diff_sha256": sha256_hex(diff), "diff_bytes": len(diff),
           "policy_sha256": policy_sha256, "template_sha256": policy["template_sha256"],
           "request_sha256": "", "attempt": 0, "outcome": "refused", "refusal_class": "", "reason": "",
           "refusals": [], "sent": False, "http_status": 0, "response_sha256": "", "response_bytes": 0,
           "response_model": "", "verdict_line": "", "started_utc": clock(), "finished_utc": "",
           "runner": runner}

    def refuse(refusal_class: str, reason: str) -> dict:
        row["outcome"], row["refusal_class"], row["reason"] = "refused", refusal_class, reason
        row["finished_utc"] = clock()
        return row

    refusals = classify_entries(entries, policy)
    refusals += [{"path": p, "reason": "binary_change"} for p in change["binary_paths"]]
    if not refusals:
        if len(diff) > policy["limits"]["max_diff_bytes"]:
            refusals.append({"path": "", "reason": "diff_too_large"})
        elif count_diff_headers(diff) != len(entries):
            refusals.append({"path": "", "reason": "rendered_diff_incomplete"})
        elif b"\0" in diff:
            # Git calls a file binary from its first bytes only; a NUL further in is still not text.
            refusals.append({"path": "", "reason": "diff_holds_nul_byte"})
        else:
            refusals += scan_content(diff, policy)
    if refusals:
        row["refusals"] = refusals[:50]
        return refuse("never_send", "the change is never sent to a helper: " + refusals[0]["reason"])
    if store_anomalies:
        return refuse("store_anomaly", "the record of earlier attempts at this head is not consistent: "
                      + store_anomalies[0][:200])
    if not provider["model"]:
        return refuse("not_configured", "the provider has no model configured")
    if not key_present:
        return refuse("not_configured", "the provider key is not available to this run")
    row["request_sha256"] = request_digest(provider_key, provider, policy, policy_sha256, base, head,
                                           manifest_sha256, diff)
    decision = decide_send(prior_rows, provider_key, head, row["request_sha256"], policy["limits"]["max_attempts"])
    if not decision["send"]:
        return refuse("final" if decision["reason"].startswith("final") else "not_retryable", decision["reason"])
    row["attempt"], row["outcome"], row["reason"] = decision["attempt"], "ready", decision["reason"]
    return row


def send(row: dict, *, policy: dict, template: bytes, change: dict, api_key: str,
         post=http_post, clock=utc_now) -> tuple[dict, bytes]:
    """Send the prepared request once and classify the answer. Returns (row, raw response bytes)."""
    if row.get("outcome") != "ready" or not row.get("request_sha256") or not api_key:
        raise RunnerError("send() needs a prepared row and the provider key")
    provider = policy["providers"][row["provider"]]
    diff = change["diff"]
    if (sha256_hex(diff) != row["diff_sha256"]
            or sha256_hex(change_manifest(change["entries"])) != row["change_manifest_sha256"]):
        raise RunnerError("the change is not the one that was prepared")

    def done(outcome: str, reason: str, raw: bytes = b"") -> tuple[dict, bytes]:
        row["outcome"], row["reason"], row["finished_utc"] = outcome, reason, clock()
        return row, raw

    prompt = build_prompt(template, row["base"], row["head"], row["change_manifest_sha256"], diff).decode("utf-8")
    url, headers, body = provider_request(provider, policy, prompt, api_key)
    row["sent"] = True
    try:
        status, raw = post(url, headers, body, policy["limits"]["timeout_seconds"],
                           policy["limits"]["max_response_bytes"])
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        # A dropped or cut connection and a malformed HTTP reply are transport failures: no answer arrived.
        return done("transport_failure", "no response: " + type(exc).__name__)
    row["http_status"] = status
    if status != 200:
        return done("transport_failure", f"provider returned HTTP {status}")
    if len(raw) > policy["limits"]["max_response_bytes"]:
        # An answer did arrive. It is not kept and it is final, like any other answer that is not a verdict.
        return done("invalid", "the response is larger than the limit")
    row["response_sha256"], row["response_bytes"] = sha256_hex(raw), len(raw)
    answer = read_provider_answer(provider, raw)
    row["response_model"] = answer["model"][:120]
    if answer["text"] is None or not answer["complete"]:
        return done("invalid", answer["problem"], raw)
    if answer["model"] != provider["model"]:
        return done("invalid", "the response names another model than the policy", raw)
    outcome, reason = parse_answer(answer["text"], row["head"], row["diff_sha256"])
    if outcome != "invalid":
        row["verdict_line"] = expected_verdict_lines(row["head"], row["diff_sha256"])[outcome]
    return done(outcome, reason, raw)


def repeats_recorded_refusal(row: dict, prior_rows: list[dict]) -> bool:
    """True when an earlier row already records this same refusal for this provider at this head.

    Such a row is not written again. Every request label would otherwise add one row, and a head with more
    rows than the verifier reads can no longer obtain a seat; a refusal that is already on record adds
    nothing. Rows of requests that were sent are always written.
    """
    if row.get("outcome") != "refused" or row.get("sent"):
        return False
    return any(old.get("provider") == row["provider"] and old.get("head") == row["head"]
               and old.get("outcome") == "refused" and old.get("refusal_class") == row["refusal_class"]
               and old.get("reason") == row["reason"] for old in prior_rows if isinstance(old, dict))


def head_subject(head: str) -> bytes:
    """The attestation subject that indexes every row of one head, whatever the provider or the base."""
    return ("rule15-helper-head:" + head + "\n").encode("ascii")


def write_outputs(out_dir: Path, row: dict, raw: bytes, change: dict) -> None:
    """Write the row, the raw response, the change manifest and the attestation subject list."""
    if row["outcome"] not in OUTCOMES:
        raise RunnerError("only a finished row is stored")
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = change_manifest(change["entries"])
    (out_dir / "row.json").write_bytes(canonical_json(row) + b"\n")
    (out_dir / "response.bin").write_bytes(raw)
    (out_dir / "change-manifest.txt").write_bytes(manifest)
    (out_dir / "head-subject.txt").write_bytes(head_subject(row["head"]))
    subjects = (f"{sha256_hex(head_subject(row['head']))}  rule15-helper-head-{row['head']}\n"
                f"{sha256_hex(manifest)}  rule15-helper-change-{row['base']}-{row['head']}\n")
    (out_dir / "subjects.sha256").write_bytes(subjects.encode("ascii"))


def _load_inputs(args: argparse.Namespace) -> tuple[dict, str, bytes, dict, dict]:
    repo_root = Path(args.repo_root)
    policy, policy_sha256 = load_policy(repo_root / args.policy)
    template = load_template(policy, repo_root)
    if args.provider not in policy["providers"]:
        raise PolicyError("provider is not in the policy")
    runner = json.loads(Path(args.runner_json).read_text(encoding="utf-8"))
    if not isinstance(runner, dict):
        raise RunnerError("runner facts must be an object")
    bare = Path(args.work_dir) / "change.git"
    if not bare.exists():
        fetch_commits(bare, args.remote_url, [args.base, args.head])
    change = read_change(bare, args.base, args.head)
    return policy, policy_sha256, template, runner, change


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("mode", choices=("prepare", "send"))
    parser.add_argument("--repo-root", required=True, help="checkout of main that holds the policy and the template")
    parser.add_argument("--policy", default="configs/rule15_helper_policy.json")
    parser.add_argument("--remote-url", required=True, help="https URL of the repository to fetch the commits from")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--prior", required=True, help='JSON file {"rows": [...], "anomalies": [...]} for this head')
    parser.add_argument("--runner-json", required=True, help="JSON file: facts of this workflow run")
    parser.add_argument("--work-dir", required=True, help="directory kept between prepare and send")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--expect-request-sha256", default="", help="send: the digest that prepare printed")
    args = parser.parse_args(argv)
    policy, policy_sha256, template, runner, change = _load_inputs(args)
    prior = json.loads(Path(args.prior).read_text(encoding="utf-8"))
    if (not isinstance(prior, dict) or not isinstance(prior.get("rows"), list)
            or not isinstance(prior.get("anomalies"), list)):
        raise RunnerError("the prior file must hold a list of rows and a list of anomalies")
    api_key = os.environ.get(policy["providers"][args.provider]["key_env"], "")
    row = prepare(policy=policy, policy_sha256=policy_sha256, provider_key=args.provider, base=args.base,
                  head=args.head, change=change, prior_rows=prior["rows"],
                  store_anomalies=[str(a) for a in prior["anomalies"]], key_present=bool(api_key), runner=runner)
    raw = b""
    if args.mode == "send":
        if row["outcome"] != "ready" or row["request_sha256"] != args.expect_request_sha256:
            raise RunnerError("the request is not the one that prepare announced; nothing was sent")
        row, raw = send(row, policy=policy, template=template, change=change, api_key=api_key)
    record = row["outcome"] != "ready" and not repeats_recorded_refusal(row, prior["rows"])
    if record:
        write_outputs(Path(args.out_dir), row, raw, change)
    shown = ["provider", "base", "head", "attempt", "sent", "request_sha256", "change_manifest_sha256",
             "diff_sha256", "diff_bytes"]
    if args.mode == "prepare":
        shown += ["outcome", "refusal_class", "reason"]
    # After a request was sent, the answer is not printed here: the run log shows it only once the row
    # is attested, so that no reader of the log learns the answer before it is on record.
    print(json.dumps(dict({k: row[k] for k in shown}, record=record), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
