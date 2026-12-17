# backend/tests/upload_missing_images.py

"""
Upload page images that are missing from a run's MinIO bucket, without
re-processing the pages (no LLM call, MongoDB untouched).

Does the same upload as StorageService.save_form_document(): the image goes
to form-documents/<form_type>/<image name> with the same metadata. Every
failure is printed in full, and each object is confirmed afterwards with a
stat, so this also shows WHY an upload does not land.

Input: a list of image names, e.g. the missing_<bucket>.txt written by
find_missing_minio_objects.py.

Usage:
    python -m tests.upload_missing_images --bucket bridge-ui-forms-audit-t025 \\
        --directory /opt/bridge_images --file-list tests/missing_bridge-ui-forms-audit-t025.txt
    # add --dry-run to only show what would be uploaded
"""

import argparse
import traceback
from pathlib import Path

from minio import Minio
from minio.error import S3Error

from config.settings import settings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bucket", required=True, help="Destination bucket, e.g. bridge-ui-forms-audit-t025")
    parser.add_argument("--directory", required=True, help="Folder holding the images (searched recursively)")
    parser.add_argument("--file-list", required=True, help="Image names, one per line")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be uploaded; upload nothing")
    args = parser.parse_args()

    names = [
        Path(line.strip()).name
        for line in Path(args.file_list).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    client = Minio(
        endpoint=settings.MINIO_ENDPOINT,
        access_key=settings.MINIO_ACCESS_KEY,
        secret_key=settings.MINIO_SECRET_KEY,
        secure=settings.MINIO_SECURE,
        region=settings.MINIO_REGION,
    )
    if not client.bucket_exists(args.bucket):
        raise SystemExit(f"Bucket {args.bucket} does not exist")

    wanted = set(names)
    found = {}
    for path in Path(args.directory).rglob("*"):
        if path.name in wanted and path.is_file():
            found.setdefault(path.name, []).append(path)

    ok = 0
    for name in names:
        form_type = name.split("_", 1)[0].upper()
        key = f"form-documents/{form_type.lower()}/{name}"
        paths = found.get(name, [])
        print(f"\n{name} -> s3://{args.bucket}/{key}")
        if not paths:
            print(f"   ❌ not found under {args.directory}")
            continue
        if len(paths) > 1:
            print(f"   ⚠️  {len(paths)} copies found, using the first: {[str(p) for p in paths]}")
        path = paths[0]
        resolved = path.resolve()
        print(f"   file: {path}" + (f" -> {resolved}" if resolved != path else "")
              + f" ({resolved.stat().st_size:,} bytes)")
        if args.dry_run:
            continue
        try:
            client.fput_object(
                args.bucket, key, str(path),
                metadata={"form-type": form_type, "original-name": name, "case-id": "unknown"},
            )
        except Exception as e:
            print(f"   ❌ upload failed: {type(e).__name__}: {e}")
            traceback.print_exc()
            continue
        try:
            stat = client.stat_object(args.bucket, key)
            print(f"   ✅ uploaded and confirmed ({stat.size:,} bytes in bucket)")
            ok += 1
        except S3Error as e:
            print(f"   ❌ upload reported success but the object is not there: {e}")

    print(f"\n{ok}/{len(names)} image(s) uploaded and confirmed in {args.bucket}"
          + (" (dry run: nothing uploaded)" if args.dry_run else ""))


if __name__ == "__main__":
    main()
