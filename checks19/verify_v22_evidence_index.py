"""Verify indexed v22 evidence without replaying any command from an archive."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import zipfile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def path_parts(name):
    path = PurePosixPath(name)
    require(bool(path.parts) and not path.is_absolute() and '..' not in path.parts
            and '\\' not in name and ':' not in name, f'invalid evidence path: {name}')
    return path.parts


def local_read(root, name):
    path = root.joinpath(*path_parts(name)).resolve(strict=True)
    require(path.is_relative_to(root) and path.is_file(), f'evidence outside root: {name}')
    return path.read_bytes()


def verify_receipt(entry, read):
    identity = entry['receipt']
    body = read(identity['path'])
    require(hashlib.sha256(body).hexdigest() == identity['sha256'], 'receipt hash mismatch')
    receipt = json.loads(body)
    field = identity.get('attachment_field')
    attachments = receipt[field] if field else {}
    require(len(attachments) == identity['attachment_count'], 'attachment count mismatch')
    parent = PurePosixPath(identity['path']).parent
    for name, digest in attachments.items():
        relative = parent.joinpath(*path_parts(name)).as_posix()
        require(hashlib.sha256(read(relative)).hexdigest() == digest, f'attachment hash mismatch: {name}')
    return len(attachments)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('index', type=Path)
    parser.add_argument('--id')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--root', type=Path, help='root containing local evidence')
    source.add_argument('--archive', type=Path, help='one downloaded GitHub Actions ZIP')
    args = parser.parse_args()
    index = json.loads(args.index.read_bytes())
    require(index['schema'] == 'v22-evidence-index-r2-v1', 'unsupported evidence index')
    entries = [entry for entry in index['entries']
               if entry['id'] == args.id or (args.id is None and entry['archive']['kind'] == 'local')]
    require(bool(entries), 'no matching evidence entries')
    if args.archive and len(entries) != 1:
        parser.error('--archive requires one --id')
    checked = []
    archive_sha256 = None
    for entry in entries:
        if args.archive:
            require(entry['archive']['kind'] == 'github_actions', 'entry is not a GitHub archive')
            archive_sha256 = hashlib.sha256(args.archive.read_bytes()).hexdigest()
            require(archive_sha256 == entry['archive']['sha256'], 'archive hash mismatch')
            with zipfile.ZipFile(args.archive) as archive:
                names = archive.namelist()
                require(len(names) == len(set(names)), 'duplicate ZIP entries')
                count = verify_receipt(entry, archive.read)
        else:
            require(entry['archive']['kind'] == 'local', 'entry requires a downloaded archive')
            root = args.root.resolve(strict=True)
            count = verify_receipt(entry, lambda name: local_read(root, name))
        checked.append({'id': entry['id'], 'attachments_verified': count})
    print(json.dumps({'status': 'HASHES_VERIFIED', 'archive_sha256': archive_sha256,
                      'checked': checked, 'execution': 'NOT_RUN'}, indent=2))


if __name__ == '__main__':
    main()
