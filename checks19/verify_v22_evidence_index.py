"""Verify indexed v22 evidence without replaying any command from an archive.

Layers: structural validation (ids, hash formats, enum values, expiry),
receipt/attachment hash verification for archives actually present, and an
explicit EVIDENCE_UNAVAILABLE report for entries whose originals cannot be
obtained from this checkout. Unavailable evidence is never counted as
verified and never raises a traceback.

Exit codes: 0 = every selected entry hash-verified; 3 = structurally valid
but some selected evidence is unavailable or was not checked; 1 = structural
or hash failure.
"""
import argparse
import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys
import zipfile

SCHEMAS = {"v22-evidence-index-r2-v1", "v22-evidence-index-r2-final-v1"}
INTEGRITY = {
    "VERIFIED_ARCHIVE_AND_ATTACHMENTS",
    "LOCAL_HASHED",
    "EVIDENCE_UNAVAILABLE",
}
ARCHIVE_KINDS = {"local", "github_actions", "unavailable"}
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def path_parts(name):
    path = PurePosixPath(name)
    require(bool(path.parts) and not path.is_absolute() and ".." not in path.parts
            and "\\" not in name and ":" not in name, f"invalid evidence path: {name}")
    return path.parts


def local_read(root, name):
    path = root.joinpath(*path_parts(name)).resolve(strict=True)
    require(path.is_relative_to(root) and path.is_file(), f"evidence outside root: {name}")
    return path.read_bytes()


def validate_structure(index):
    require(index.get("schema") in SCHEMAS, "unsupported evidence index")
    entries = index.get("entries")
    require(isinstance(entries, list) and entries, "index entries missing")
    ids = [entry.get("id") for entry in entries]
    require(all(isinstance(i, str) and i for i in ids), "entry id missing")
    require(len(ids) == len(set(ids)), "duplicate entry id")
    for entry in entries:
        where = entry["id"]
        require(isinstance(entry.get("task_ids"), list) and entry["task_ids"],
                f"{where}: task_ids missing")
        archive = entry.get("archive") or {}
        require(archive.get("kind") in ARCHIVE_KINDS, f"{where}: bad archive kind")
        integrity = entry.get("integrity")
        require(integrity in INTEGRITY, f"{where}: bad integrity value {integrity!r}")
        if archive["kind"] == "local":
            require(not str(integrity).startswith("VERIFIED_"),
                    f"{where}: local-only evidence cannot claim VERIFIED integrity")
        if archive["kind"] == "github_actions":
            require(str(archive.get("url", "")).startswith("https://github.com/"),
                    f"{where}: github archive url missing")
            require(HEX64.match(str(archive.get("sha256", ""))),
                    f"{where}: github archive sha256 malformed")
            expires = archive.get("expires_at")
            if expires:
                when = datetime.datetime.fromisoformat(expires.replace("Z", "+00:00"))
                require(when > datetime.datetime.now(datetime.timezone.utc),
                        f"{where}: github archive expired at {expires}; treat as unavailable")
        identity = entry.get("identity") or {}
        for key, value in identity.items():
            if key.endswith(("_sha",)) or key in {"skill_tree", "tests_tree"}:
                require(HEX40.match(str(value)), f"{where}: identity {key} malformed")
        if integrity == "EVIDENCE_UNAVAILABLE":
            require(entry.get("unavailable_reason"), f"{where}: unavailable_reason missing")
            require(isinstance(entry.get("missing_fields"), list) and entry["missing_fields"],
                    f"{where}: missing_fields missing")
        else:
            receipt = entry.get("receipt") or {}
            require(receipt.get("path"), f"{where}: receipt path missing")
            require(HEX64.match(str(receipt.get("sha256", ""))),
                    f"{where}: receipt sha256 malformed")
            require(type(receipt.get("attachment_count")) is int
                    and receipt["attachment_count"] >= 0,
                    f"{where}: attachment_count malformed")
        for ref in entry.get("profile_refs", []):
            if isinstance(ref, dict):
                require(ref.get("path"), f"{where}: profile_ref path missing")
                digest = ref.get("sha256")
                require(digest is None or HEX64.match(str(digest)),
                        f"{where}: profile_ref sha256 malformed")
            else:
                require(isinstance(ref, str) and ref, f"{where}: profile_ref malformed")
    return entries


def verify_receipt(entry, read):
    identity = entry["receipt"]
    body = read(identity["path"])
    require(hashlib.sha256(body).hexdigest() == identity["sha256"], "receipt hash mismatch")
    receipt = json.loads(body)
    field = identity.get("attachment_field")
    attachments = receipt[field] if field else {}
    require(len(attachments) == identity["attachment_count"], "attachment count mismatch")
    parent = PurePosixPath(identity["path"]).parent
    for name, digest in attachments.items():
        relative = parent.joinpath(*path_parts(name)).as_posix()
        require(hashlib.sha256(read(relative)).hexdigest() == digest,
                f"attachment hash mismatch: {name}")
    return len(attachments)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    parser.add_argument("--id")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--root", type=Path, help="root containing local evidence")
    source.add_argument("--archive", type=Path, help="one downloaded GitHub Actions ZIP")
    args = parser.parse_args(argv)
    try:
        index = json.loads(args.index.read_bytes())
        entries = validate_structure(index)
        if args.id:
            selected = [e for e in entries if e["id"] == args.id]
            require(bool(selected), f"no entry with id {args.id}")
        elif args.archive:
            parser.error("--archive requires one --id")
        else:
            selected = entries
        checked, unavailable, not_checked = [], [], []
        archive_sha256 = None
        for entry in selected:
            if entry["integrity"] == "EVIDENCE_UNAVAILABLE":
                unavailable.append({"id": entry["id"],
                                    "reason": entry["unavailable_reason"],
                                    "missing_fields": entry["missing_fields"]})
                continue
            if args.archive:
                require(entry["archive"]["kind"] == "github_actions",
                        "entry is not a GitHub archive")
                archive_sha256 = hashlib.sha256(args.archive.read_bytes()).hexdigest()
                require(archive_sha256 == entry["archive"]["sha256"], "archive hash mismatch")
                with zipfile.ZipFile(args.archive) as archive:
                    names = archive.namelist()
                    require(len(names) == len(set(names)), "duplicate ZIP entries")
                    count = verify_receipt(entry, archive.read)
                checked.append({"id": entry["id"], "attachments_verified": count})
            elif entry["archive"]["kind"] != "local":
                not_checked.append({"id": entry["id"],
                                    "reason": "github archive not provided; use --id with --archive"})
            else:
                root = args.root.resolve()
                try:
                    count = verify_receipt(entry, lambda name: local_read(root, name))
                except (FileNotFoundError, NotADirectoryError):
                    unavailable.append({
                        "id": entry["id"],
                        "reason": "local evidence not present in this checkout "
                                  "(LOCAL_ONLY / fresh_checkout NOT_INCLUDED)",
                        "missing_fields": ["receipt and attachments at "
                                           + entry["receipt"]["path"]],
                    })
                    continue
                checked.append({"id": entry["id"], "attachments_verified": count})
    except (ValueError, OSError, KeyError, json.JSONDecodeError) as error:
        print(json.dumps({"status": "FAILED", "error": str(error),
                          "execution": "NOT_RUN"}, indent=2))
        return 1
    complete = bool(checked) and not unavailable and not not_checked
    print(json.dumps({
        "status": "HASHES_VERIFIED" if complete else "PARTIAL_EVIDENCE_UNAVAILABLE",
        "archive_sha256": archive_sha256,
        "checked": checked,
        "unavailable": unavailable,
        "not_checked": not_checked,
        "execution": "NOT_RUN",
    }, indent=2))
    return 0 if complete else 3


if __name__ == "__main__":
    sys.exit(main())
