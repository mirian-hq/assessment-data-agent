#!/usr/bin/env python3
"""Fetch the pinned database archive before the timed assessment (stdlib only)."""
from __future__ import annotations
import argparse
import hashlib
import json
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

REVISION = 'd76b1c99790d2b97b04be5884a31a3e9c3a293b7'
URL = f'https://media.githubusercontent.com/media/hex-inc/ai-eng-takehome/{REVISION}/hecks.duckdb.zip'
SIZE = 272492831
SHA256 = '045086355a104bd7e8fabb680510123f323e3b8c024c66629a8443a0c467dfc2'


def verify(path: Path) -> None:
    if path.stat().st_size != SIZE:
        raise ValueError(f'Archive size mismatch: {path.stat().st_size}; expected {SIZE}. An LFS pointer is not the archive.')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() != SHA256:
        raise ValueError('Archive SHA-256 mismatch; refusing extraction.')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, help='Use an existing archive; do not download.')
    parser.add_argument('--verify-only', action='store_true', help='Verify an archive that is already present; never download or extract. Fails if the archive is missing.')
    parser.add_argument('--dry-run', action='store_true', help='Show pinned setup information; no network or writes.')
    args = parser.parse_args()
    starter = Path(__file__).resolve().parent / 'starter'
    pointer = starter / 'hecks.duckdb.zip.lfs-pointer'
    if pointer.exists():
        text = pointer.read_text()
        if f'oid sha256:{SHA256}' not in text or f'size {SIZE}' not in text:
            raise ValueError('Preserved LFS metadata does not match this bootstrap.')
    archive = args.archive.resolve() if args.archive else starter / 'hecks.duckdb.zip'
    if args.dry_run:
        print(json.dumps({'url': URL, 'archive': str(archive), 'expected_bytes': SIZE, 'sha256': SHA256, 'target': str(starter / 'hecks.duckdb'), 'network_called': False}, indent=2))
        return 0
    if not archive.exists():
        if args.archive:
            raise FileNotFoundError(archive)
        if args.verify_only:
            raise FileNotFoundError(f'{archive} is missing; --verify-only makes no network request. Run without --verify-only to download it.')
        partial = archive.with_suffix(archive.suffix + '.download')
        request = urllib.request.Request(URL, headers={'User-Agent': 'Mirian-Assessment-Setup/1.0'})
        total = 0
        try:
            with urllib.request.urlopen(request, timeout=60) as response, partial.open('wb') as output:
                while block := response.read(1024 * 1024):
                    total += len(block)
                    if total > SIZE:
                        raise ValueError('Download exceeds the pinned archive size.')
                    output.write(block)
            verify(partial)
            partial.replace(archive)
        except Exception:
            partial.unlink(missing_ok=True)
            raise
    verify(archive)
    print(f'Archive verified: {SIZE} bytes, SHA-256 {SHA256}')
    if args.verify_only:
        return 0
    target = starter / 'hecks.duckdb'
    temporary = target.with_suffix(target.suffix + '.download')
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = [entry for entry in bundle.infolist() if entry.filename == 'hecks.duckdb' and not entry.is_dir()]
            if len(members) != 1:
                raise ValueError('Expected exactly one root hecks.duckdb file; refusing archive extraction.')
            with bundle.open(members[0]) as source, temporary.open('wb') as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    print(f'Database extracted to {target}. Setup is ready for dependency/API checks.')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        print(f'Setup failed: {error}\nContact the interviewer before starting the timed assessment.', file=sys.stderr)
        raise SystemExit(1)
