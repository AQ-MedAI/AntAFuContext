"""Recover a prepared native upgrade without overwriting concurrent user edits."""
from pathlib import Path


def render(path, value):
    """Serialized document text; TOML keeps comments, formatting and native types."""
    from .native_install import dumps
    return dumps(path, value)


def _matches(path, journal_value):
    """Compare the file on disk with a journal entry (text, or legacy parsed value)."""
    from . import native_install as n
    if isinstance(journal_value, str):
        return n.text(path) == journal_value
    return n.read(path) == journal_value


def _restore(path, journal_value):
    from . import native_install as n
    if _matches(path, journal_value):
        return
    if journal_value == '':
        path.unlink(missing_ok=True)
    else:
        n.write(path, journal_value)


def holds(path, expected):
    """Whether the file parses and carries every key/value AFU meant to write."""
    from . import native_install as n
    try:
        tree = n.read(path)
    except (OSError, ValueError):
        return False
    return all(n.get(tree, item['keys']) == (True, item['value']) for item in expected)


def prepare(root, receipt, originals, candidates, pointer=None, pending=None):
    """Journal the transaction before any host file changes.

    ``candidates`` are documents AFU writes itself (their final text is known).
    ``pending`` maps a file to the keys/values another writer (Codex's own
    app-server) is about to put into it: its final text is journaled later by
    ``settle``; until then recovery recognises the write by those keys.
    """
    from .native_install import read, write, text
    record = {
        'host': receipt['host'], 'directory': receipt['directory'],
        'documents': [{'file': str(p), 'before': text(p), 'after': render(p, value)}
                      for p, value in candidates.items()]
                     + [{'file': str(p), 'before': text(p), 'after': None, 'expect': expected}
                        for p, expected in (pending or {}).items()],
        'pointer': str(pointer) if pointer else None,
        'pointer_before': read(pointer) if pointer else None,
        'pointer_after': {'location': root.name} if pointer else None,
    }
    write(root / 'upgrade-pending.json', record)


def settle(root, path, after):
    """Record the final text of a pending document once it is known."""
    from .native_install import read, write
    pending = root / 'upgrade-pending.json'
    record = read(pending)
    for d in record['documents']:
        if Path(d['file']) == path:
            d['after'] = after
            d.pop('expect', None)
    write(pending, record)


def recover(root):
    from . import native_install as n
    pending = root / 'upgrade-pending.json'
    if not pending.exists():
        return 'none'
    record = n.read(pending)
    receipt = n.read(root / 'install.json')
    directory = Path(receipt['directory']).resolve()
    # a recovery record can only address this receipt's two known files
    # and its integration pointer, never arbitrary paths from persisted JSON.
    if record['host'] != receipt['host'] or record['directory'] != receipt['directory']:
        raise ValueError('upgrade_journal_ownership_conflict')
    allowed = {directory / ('settings.json' if receipt['host'] == 'claude' else 'config.toml'), directory / 'hooks.json'}
    docs = record['documents']
    if any(Path(d['file']) not in allowed for d in docs):
        raise ValueError('upgrade_journal_path_conflict')
    pointer = Path(record['pointer']) if record.get('pointer') else None
    if pointer:
        _, default = n.default_paths(receipt['host'], str(directory))
        if pointer != root.parent.parent / 'integrations' / (default.name + '.json'):
            raise ValueError('upgrade_pointer_ownership_conflict')
    unwritten = False
    for d in docs:
        path = Path(d['file'])
        if d.get('after') is not None:
            continue
        # Another writer was to change this file and the journal was never
        # settled: the file either still holds the text from before (nothing
        # was written) or carries the keys that writer was asked to put in.
        if _matches(path, d['before']):
            unwritten = True
        elif holds(path, d.get('expect') or []):
            d['after'] = n.text(path)
            d.pop('expect', None)
            n.write(pending, record)
        else:
            raise ValueError('upgrade_user_edit_conflict')
    for d in docs:
        path = Path(d['file'])
        if d.get('after') is None:
            continue
        if not (_matches(path, d['before']) or _matches(path, d['after'])):
            raise ValueError('upgrade_user_edit_conflict')
    if pointer and n.read(pointer) not in (record['pointer_before'], record['pointer_after']):
        raise ValueError('upgrade_pointer_changed')
    try:
        if unwritten:
            raise ValueError('candidate_incomplete')
        n.start(root)
    except Exception:
        # Roll back only exact values written by this transaction.
        for d in docs:
            if d.get('after') is not None and _matches(Path(d['file']), d['after']):
                _restore(Path(d['file']), d['before'])
        if pointer and n.read(pointer) == record['pointer_after']:
            n.write(pointer, record['pointer_before'])
        n.atomic(root / 'disabled', 'candidate unavailable; original route retained\n')
        from .native_service import disable
        disable(root)
        n.atomic(root / 'upgrade-failed', 'candidate_unavailable\n')
        pending.unlink()
        return 'rolled_back'
    import hashlib
    written = {}
    for d in docs:
        _restore(Path(d['file']), d['after'])
        if Path(d['file']).exists():
            written[d['file']] = hashlib.sha256(Path(d['file']).read_bytes()).hexdigest()
    # Removal restores the user's original bytes only if AFU's text is untouched.
    receipt['written_digest'] = written
    n.write(root / 'install.json', receipt)
    if pointer:
        n.write(pointer, record['pointer_after'])
    previous = receipt.get('previous_generation')
    if previous and Path(previous).resolve().parent == root.resolve().parent:
        n.atomic(Path(previous) / 'retired', 'new sessions use a newer generation\n')
    pending.unlink()
    return 'committed'


def recover_all(state, *, host=None, directory=None):
    from .native_install import lock, read
    with lock(state / 'integrations'):
        results = []
        for pending in (state / 'native').glob('*/upgrade-pending.json'):
            receipt = read(pending.parent / 'install.json')
            if host is not None and receipt.get('host') != host:
                continue
            if directory is not None and Path(receipt.get('directory', '/')).resolve() != directory.resolve():
                continue
            results.append(recover(pending.parent))
        return results
