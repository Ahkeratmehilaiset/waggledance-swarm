# SPDX-License-Identifier: BUSL-1.1
"""Logical Bridge tails and deltas for the Windows launcher contract."""
import hashlib
import json
import sys

import pytest

import test_bridge_chain_source as m
from tools import bridge_compact_view as view, bridge_next_action as action


@pytest.fixture(autouse=True)
def launcher_identity(monkeypatch):
    # The launcher accepts Windows IDs only. Keep real file identity checks
    # on Windows and map the platform's stable file ID for synthetic CI data.
    if sys.platform != "win32":
        original = m.bridge._file_identity

        def identity(stream):
            digest = hashlib.sha256(original(stream).encode("ascii")).hexdigest()
            return f"windows-v1:{digest[:8]}:{digest[8:24]}"

        monkeypatch.setattr(m.bridge, "_file_identity", identity)


PIN_VARIABLE = 'WD_BRIDGE_EXPECTED_HISTORY'
UNAVAILABLE = 'chain_history_unavailable'
STALE = 'position_cursor_unavailable_fresh_snapshot_required'
LATER = m._rows(100, 103)


def layout(root, segments, active_rows):
    active, manifest, _, fid = m._write_rolling_layout(root, segments, active_rows)
    return active, manifest, fid


def descriptor(active, manifest):
    """What an explicit launcher bind records at this moment: generation|identity|offset|sha."""
    whole = history(active, manifest)
    return '|'.join((f"wd-history-chain-v1-{manifest['total_bytes']}-{manifest['head']}",
                     m._file_id(active), str(len(whole)), hashlib.sha256(whole).hexdigest()))


def history(active, manifest):
    archive = active.parent / 'archive'
    return b''.join((archive / (entry['sha256'] + '.jsonl')).read_bytes()
                    for entry in manifest['entries']) + active.read_bytes()


def expect(raw):
    """Rows as the view's own parser returns them, for comparison."""
    from tools.bridge_next_action import _parse_selected_bridge_row
    out = []
    for line in raw.splitlines():
        out.extend(_parse_selected_bridge_row(line.decode('utf-8')))
    return out


def _read(monkeypatch, active, pin, tail=0, after=''):
    monkeypatch.setenv(PIN_VARIABLE, pin)
    return view._read_view_rows(active, tail, after)


def test_first_tail_then_append_then_resume(tmp_path, monkeypatch):
    active, manifest, _ = layout(tmp_path, [m.SEG0], m.SEG1)
    pin = descriptor(active, manifest)
    rows, token, stats = _read(monkeypatch, active, pin)
    assert rows == expect(m.SEG0 + m.SEG1) and token.startswith('bc2.')     # sealed rows are in the view
    assert stats['unconsumed_bytes'] == 0 and stats['position'] == len(m.SEG0 + m.SEG1)
    with active.open('ab') as stream:
        stream.write(m.SEG2)
    rows, token2, stats = _read(monkeypatch, active, pin, after=token)         # same descriptor, longer file
    assert rows == expect(m.SEG2) and stats['unconsumed_bytes'] == 0
    rows, token3, _ = _read(monkeypatch, active, pin, after=token2)
    assert rows == [] and token3 == token2


def test_bounded_first_tail_and_row_capped_resume(tmp_path, monkeypatch):
    active, manifest, _ = layout(tmp_path, [m.SEG0, m.SEG1], m.SEG2)
    pin = descriptor(active, manifest)
    rows, token, _ = _read(monkeypatch, active, pin, tail=2)
    assert rows == expect(m._rows(8, 9))                                    # the last two rows only
    with active.open('ab') as stream:
        stream.write(LATER)
    first, token, stats = _read(monkeypatch, active, pin, tail=3, after=token)
    assert first == expect(m._rows(100, 102)) and stats['unconsumed_bytes'] == len(m._rows(103, 103))
    second, _, stats = _read(monkeypatch, active, pin, tail=3, after=token)
    assert second == expect(m._rows(103, 103)) and stats['unconsumed_bytes'] == 0


def test_after_a_seal_the_old_descriptor_is_unavailable_until_rebound(tmp_path, monkeypatch):
    before, manifest0, _ = layout(tmp_path / 'before', [m.SEG0], m.SEG1)
    old_pin = descriptor(before, manifest0)
    _, token, _ = _read(monkeypatch, before, old_pin)
    after, manifest1, _ = layout(tmp_path / 'after', [m.SEG0, m.SEG1 + LATER], m.SEG2)
    for cursor in ('', token):                                                 # first tail and resume alike
        with pytest.raises(view.CompactViewError, match=UNAVAILABLE):
            _read(monkeypatch, after, old_pin, after=cursor)
    new_pin = descriptor(after, manifest1)                                  # the explicit rebind
    rows, _, stats = _read(monkeypatch, after, new_pin, after=token)           # the OLD cursor continues
    assert rows == expect(LATER + m.SEG2) and stats['unconsumed_bytes'] == 0


def test_rebind_in_place_keeps_an_older_cursor_valid(tmp_path, monkeypatch):
    active, manifest, _ = layout(tmp_path, [m.SEG0], m.SEG1)
    _, token, _ = _read(monkeypatch, active, descriptor(active, manifest))
    with active.open('ab') as stream:
        stream.write(m.SEG2)
    rebound = descriptor(active, manifest)                                  # larger offset, new digest
    rows, _, _ = _read(monkeypatch, active, rebound, after=token)              # cursor lies before the descriptor
    assert rows == expect(m.SEG2)


def test_cursor_from_another_history_is_refused_under_a_valid_descriptor(tmp_path, monkeypatch):
    one, manifest1, _ = layout(tmp_path / 'one', [m.SEG0], m.SEG1)
    _, token, _ = _read(monkeypatch, one, descriptor(one, manifest1))
    two, manifest2, _ = layout(tmp_path / 'two', [m.SEG0], m._rows(4, 5) + m._rows(60, 60))
    with pytest.raises(view.CompactViewError, match=STALE):
        _read(monkeypatch, two, descriptor(two, manifest2), after=token)


def _chain(root):
    active, manifest, _ = layout(root, [m.SEG0], m.SEG1)
    return active, manifest, descriptor(active, manifest).split('|')


def _both(monkeypatch, active, good_pin, bad_pin):
    """A bad descriptor must give the same code on a first tail and on a resume."""
    monkeypatch.setenv(PIN_VARIABLE, good_pin)
    _, token, _ = view._read_view_rows(active, 0, '')
    if bad_pin is None:
        monkeypatch.delenv(PIN_VARIABLE)
    else:
        monkeypatch.setenv(PIN_VARIABLE, bad_pin)
    for cursor in ('', token):
        with pytest.raises(view.CompactViewError) as caught:
            view._read_view_rows(active, 0, cursor)
        assert str(caught.value) == UNAVAILABLE


def _change(index, make):
    def changed(parts):
        out = list(parts)
        out[index] = make(parts)
        return '|'.join(out)
    return changed


def _flip(text):                                             # same length, still lower-case hex
    return ('1' if text[0] != '1' else '2') + text[1:]


CASES = {
    'absent': lambda parts: None,
    'legacy generation only': lambda parts: 'wd-history-v1-10-20-' + 'a' * 64,
    'three fields': lambda parts: '|'.join(parts[:3]),
    'five fields': lambda parts: '|'.join(parts + ['x']),
    'trailing newline': lambda parts: '|'.join(parts) + '\n',
    'upper-case digest': _change(3, lambda p: p[3].upper()),
    'offset with leading zero': _change(2, lambda p: '0' + p[2]),
    'offset zero': _change(2, lambda p: '0'),
    'offset below sealed bytes': _change(2, lambda p: str(len(m.SEG0) - 1)),
    'offset one past the end': _change(2, lambda p: str(int(p[2]) + 1)),
    'offset not on a row end': _change(2, lambda p: str(int(p[2]) - 1)),
    'offset on an earlier row end, digest of the later one': _change(2, lambda p: str(len(m.SEG0))),
    'wrong digest': _change(3, lambda p: _flip(p[3])),
    'identity of another file': _change(1, lambda p: p[1][:-1] + ('0' if p[1][-1] != '0' else '1')),
    'identity in a wrong form': _change(1, lambda p: 'posix-v1:1:2'),
    'generation with wrong sealed bytes': _change(0, lambda p: p[0].replace('-%d-' % len(m.SEG0), '-%d-' % (len(m.SEG0) - 1))),
    'generation digest not in the chain': _change(0, lambda p: p[0][:-64] + _flip(p[0][-64:])),
}


@pytest.mark.parametrize('case', sorted(CASES))
def test_absent_or_mismatched_descriptor_gives_one_code(tmp_path, monkeypatch, case):
    active, _, parts = _chain(tmp_path)
    _both(monkeypatch, active, '|'.join(parts), CASES[case](parts))


def test_chain_descriptor_without_a_chain_manifest_is_unavailable(tmp_path, monkeypatch):
    active, _, parts = _chain(tmp_path / 'chain')
    plain = tmp_path / 'plain' / 'events.jsonl'
    plain.parent.mkdir()
    plain.write_bytes(m.SEG0)
    monkeypatch.setenv(PIN_VARIABLE, '|'.join(parts))
    with pytest.raises(view.CompactViewError) as caught:
        view._read_view_rows(plain, 0, '')
    assert str(caught.value) == UNAVAILABLE


def test_the_source_is_never_opened_for_a_malformed_descriptor(tmp_path, monkeypatch):
    active, _, parts = _chain(tmp_path)
    monkeypatch.setattr(m.source, '_opened_verified_chain', lambda *a, **k: pytest.fail('source was opened'))
    monkeypatch.setenv(PIN_VARIABLE, '|'.join(parts[:3]))
    with pytest.raises(view.CompactViewError, match=UNAVAILABLE):
        view._read_view_rows(active, 0, '')


def test_wrong_kind_cursors_keep_the_cursor_code(tmp_path, monkeypatch):
    active, _, parts = _chain(tmp_path / 'chain')
    monkeypatch.setenv(PIN_VARIABLE, '|'.join(parts))
    _, bc2, _ = view._read_view_rows(active, 0, '')
    plain = tmp_path / 'plain' / 'events.jsonl'
    plain.parent.mkdir()
    plain.write_bytes(m.SEG0)
    monkeypatch.delenv(PIN_VARIABLE)
    _, bc1, _ = view._read_view_rows(plain, 0, '')
    assert bc1.startswith('bc1.')
    with pytest.raises(view.CompactViewError, match=STALE):
        view._read_view_rows(plain, 0, bc2)                  # chain cursor, no chain
    monkeypatch.setenv(PIN_VARIABLE, '|'.join(parts))
    with pytest.raises(view.CompactViewError, match=STALE):
        view._read_view_rows(active, 0, bc1)                 # legacy cursor, chain layout
    with pytest.raises(view.CompactViewError, match='position_cursor_invalid'):
        view._read_view_rows(active, 0, 'bc2.!!!!')


def test_plain_and_split_layouts_behave_as_before(tmp_path, monkeypatch):
    monkeypatch.delenv(PIN_VARIABLE, raising=False)
    plain = tmp_path / 'plain' / 'events.jsonl'
    plain.parent.mkdir()
    plain.write_bytes(m.SEG0)
    rows, token, _ = view._read_view_rows(plain, 0, '')
    assert rows == expect(m.SEG0) and token.startswith('bc1.')
    split = tmp_path / 'split'
    (split / 'archive').mkdir(parents=True)
    row = m._rows(1, 1)
    digest = hashlib.sha256(row * 2).hexdigest()
    generation = f'wd-history-v1-{len(row)}-{2 * len(row)}-{digest}'
    (split / 'archive' / (digest + '.jsonl')).write_bytes(row)
    (split / 'events.generation.json').write_text(json.dumps({'generation': generation}))
    (split / 'events.jsonl').write_bytes(row)
    monkeypatch.setenv(PIN_VARIABLE, generation)          # the launcher's legacy pin has one field
    rows, token, _ = view._read_view_rows(split / 'events.jsonl', 0, '')
    assert rows == expect(row) and token.startswith('bc1.')
    with (split / 'events.jsonl').open('ab') as stream:
        stream.write(m._rows(2, 2))
    rows, _, _ = view._read_view_rows(split / 'events.jsonl', 0, token)
    assert rows == expect(m._rows(2, 2))


def _bound_layout(root, segments, live):
    path, manifest, _ = layout(root, segments, live)
    return path, descriptor(path, manifest)


def test_tail_then_append_rebind_and_resume(tmp_path, monkeypatch):
    path, pin = _bound_layout(tmp_path / 'old', [m.SEG0], m.SEG1)
    monkeypatch.setenv(PIN_VARIABLE, pin)
    seen, token, info = view._read_view_rows(path, 4, '')
    assert [r['seq'] for r in seen] == [3,4,5,6]
    assert token.startswith('bc2.') and info['unconsumed_bytes']==0
    with path.open('ab') as stream:
        stream.write(m.SEG2)
    batch, second, info = view._read_view_rows(path, 1, token)
    assert [r['seq'] for r in batch]==[7]
    assert info['unconsumed_bytes']==len(m._rows(8,9))
    new, fresh = _bound_layout(tmp_path / 'new', [m.SEG0, m.SEG1 + m.SEG2], m.ACTIVE_TAIL)
    with pytest.raises(view.CompactViewError):
        view._read_view_rows(new, 50, second)
    monkeypatch.setenv(PIN_VARIABLE, fresh)
    rest, final, info = view._read_view_rows(new, 50, second)
    assert [r['seq'] for r in rest] == [8,9,10,11,12]
    assert view._read_view_rows(new, 50, final)[:2] == ([], final)


@pytest.mark.parametrize('bad', ['generation','identity','length','digest','missing'])
def test_unavailable_on_first_and_resume(tmp_path,monkeypatch,bad):
    path,pin=_bound_layout(tmp_path,[m.SEG0],m.SEG1)
    monkeypatch.setenv(PIN_VARIABLE,pin)
    _,token,_=view._read_view_rows(path,50,'')
    fields=pin.split('|')
    if bad=='missing':
        monkeypatch.delenv(PIN_VARIABLE)
    else:
        n=['generation','identity','length','digest'].index(bad)
        fields[n]=fields[n][:-1]+('1' if fields[n][-1]=='0' else '0')
        monkeypatch.setenv(PIN_VARIABLE,'|'.join(fields))
    for cursor in ('',token):
        with pytest.raises(view.CompactViewError,match='chain_history_unavailable'):
            view._read_view_rows(path,50,cursor)
    with pytest.raises(action.BridgeNextActionError):
        action.read_events_covering(path,tail=50,covers_since=None)


def test_no_short_pin_without_manifest(tmp_path,monkeypatch):
    path=tmp_path/'events.jsonl'
    path.write_bytes(m.SEG0)
    monkeypatch.setenv(PIN_VARIABLE,'wd-history-chain-v1-10-'+'0'*64)
    with pytest.raises(view.CompactViewError):
        view._read_view_rows(path,50,'')


def test_no_false_idle_when_byte_limited(tmp_path,monkeypatch):
    path,pin=_bound_layout(tmp_path,[m.SEG0],m.SEG1)
    monkeypatch.setenv(PIN_VARIABLE,pin)
    monkeypatch.setattr(m.source.bridge,'MAX_MAX_BYTES',10)
    with pytest.raises(view.CompactViewError):
        view._read_view_rows(path,1,'')


@pytest.mark.parametrize("name", ["events.chain.json", "events.seal-intent.json"])
def test_race_during_legacy_read(tmp_path, monkeypatch, name):
    monkeypatch.delenv(PIN_VARIABLE,raising=False)
    path=tmp_path/'events.jsonl'
    path.write_bytes(m.SEG0)
    old=m.source.bridge.read_bridge_log_tail_lines
    def race(*args,**kwargs):
        result=old(*args,**kwargs)
        path.with_name(name).write_bytes(b'{}')
        return result
    monkeypatch.setattr(m.source.bridge,'read_bridge_log_tail_lines',race)
    with pytest.raises(view.CompactViewError):
        view._read_view_rows(path,50,'')


def test_exact_delta_cap(tmp_path, monkeypatch):
    path, pin = _bound_layout(tmp_path, [m.SEG0], m.SEG1)
    monkeypatch.setenv(PIN_VARIABLE, pin)
    _, token, _ = view._read_view_rows(path, 0, "")
    first, later = m._rows(7, 7), m._rows(8, 8)
    with path.open("ab") as stream:
        stream.write(first + later)
    monkeypatch.setattr(m.bridge, "MAX_MAX_BYTES", len(first))
    rows, cursor, info = view._read_view_rows(path, 2, token)
    assert rows == expect(first)
    assert info["bytes_read"] == len(first)
    assert info["unconsumed_bytes"] == len(later)
    monkeypatch.setattr(m.bridge, "MAX_MAX_BYTES", len(later) - 1)
    with pytest.raises(view.CompactViewError, match=UNAVAILABLE):
        view._read_view_rows(path, 2, cursor)
    monkeypatch.setattr(m.bridge, "MAX_MAX_BYTES", len(later))
    assert view._read_view_rows(path, 2, cursor)[0] == expect(later)


def test_invalid_delta_never_publishes_a_cursor(tmp_path, monkeypatch, capsys):
    path, pin = _bound_layout(tmp_path, [m.SEG0], m.SEG1)
    monkeypatch.setenv(PIN_VARIABLE, pin)
    _, token, _ = view._read_view_rows(path, 0, "")
    with path.open("ab") as stream:
        stream.write(m.SEG2 + b"bad-private-sentinel\n")
    assert view.main(["--events", str(path), "--after", token]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "bad-private-sentinel" not in output.err
    assert "cursor" not in json.loads(output.err)


def test_noncanonical_cursor_rejected_before_publication(tmp_path, monkeypatch):
    path, pin = _bound_layout(tmp_path, [m.SEG0], m.SEG1)
    monkeypatch.setenv(PIN_VARIABLE, pin)
    _, cursor, _ = view._read_view_rows(path, 0, "")
    for bad in (cursor + "=", "bc2.", "bc2." + "a" * 513):
        with pytest.raises(view.CompactViewError, match="position_cursor_invalid"):
            view._read_view_rows(path, 0, bad)


def _delta_after(tmp_path, monkeypatch, appended):
    active, manifest, _ = layout(tmp_path, [m.SEG0], m.SEG1)
    monkeypatch.setenv(PIN_VARIABLE, descriptor(active, manifest))
    _, token, _ = view._read_view_rows(active, 0, '')
    with active.open('ab') as stream:
        stream.write(appended)
    return active, token


@pytest.mark.parametrize('bad', [b'null\n', b'\n', b' \t\n', b'\r\n', b'{"broken":\n', b'[1]\n', b'\xff\xfe\n'])
def test_unparsable_new_row_never_moves_the_cursor(tmp_path, monkeypatch, bad):
    active, token = _delta_after(tmp_path, monkeypatch, bad + m.SEG2)
    try:
        rows, moved, _ = view._read_view_rows(active, 0, token)
    except ValueError:                       # CompactViewError or the parser's own error: no cursor was handed out
        return
    pytest.fail('delta returned %d rows and a cursor beyond the unparsable row: %s'
                % (len(rows), moved != token))


def test_good_rows_before_an_unparsable_row_in_a_row_capped_batch(tmp_path, monkeypatch):
    """With a row cap the batch can end before the bad row; then the cursor may move, but only up to it."""
    active, token = _delta_after(tmp_path, monkeypatch, m.SEG2 + b'null\n' + LATER)
    rows, moved, stats = view._read_view_rows(active, 3, token)
    assert rows == expect(m.SEG2)
    assert stats['unconsumed_bytes'] == len(b'null\n' + LATER)
    with pytest.raises(ValueError):
        view._read_view_rows(active, 3, moved)


@pytest.mark.parametrize("name", ["events.chain.json", "events.seal-intent.json"])
def test_split_delta_fenced_after_read(tmp_path, monkeypatch, name):
    (tmp_path / "archive").mkdir()
    row = m._rows(1, 1)
    digest = hashlib.sha256(row * 2).hexdigest()
    pin = f"wd-history-v1-{len(row)}-{2 * len(row)}-{digest}"
    (tmp_path / "archive" / (digest + ".jsonl")).write_bytes(row)
    (tmp_path / "events.generation.json").write_text(json.dumps({"generation": pin}))
    path = tmp_path / "events.jsonl"
    path.write_bytes(row)
    monkeypatch.setenv(PIN_VARIABLE, pin)
    _, token, _ = view._read_view_rows(path, 0, "")
    assert token.startswith("bc1.")
    with path.open("ab") as stream:
        stream.write(m._rows(2, 2))
    original = m.bridge.read_bridge_log

    def race(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result.status == m.bridge.BridgeReadStatus.OK
        assert result.candidate_cursor is not None
        (tmp_path / name).write_bytes(b"{}")
        return result

    monkeypatch.setattr(m.bridge, "read_bridge_log", race)
    with pytest.raises(view.CompactViewError, match=UNAVAILABLE):
        view._read_view_rows(path, 0, token)
    assert (tmp_path / name).exists()


@pytest.mark.parametrize("name", ["events.chain.json", "events.seal-intent.json"])
def test_plain_tail_refusal_before_read(tmp_path, monkeypatch, name):
    monkeypatch.delenv(PIN_VARIABLE, raising=False)
    path = tmp_path / "events.jsonl"
    path.write_bytes(m.SEG0)
    (tmp_path / name).write_bytes(b"{}")

    def unexpected(*args, **kwargs):
        pytest.fail("read without chain binding")

    monkeypatch.setattr(action, "read_bridge_log_tail_lines", unexpected)
    result = action._read_tail_snapshot(path, 10)
    assert result.status == m.bridge.BridgeReadStatus.BLOCKED
    assert not result.lines and result.end_offset is None and result.bytes_read == 0
