# backend/tests/find_missing_minio_objects.py

"""
Find objects missing from the temperature-sweep MinIO buckets.

Each processed page is stored as two objects in its run's bucket:
    form-documents/<form_type>/<image>.png   (the page image)
    form-results/<form_type>/<stem>.json     (the full agent result)
A MinIO upload failure is only logged as a warning, and `bulk_upload
--skip-existing` checks MongoDB, not MinIO, so a page whose MongoDB record
was saved but whose object upload failed is skipped by every rerun.

This script compares the buckets with each other: an object present in any
compared bucket but absent from another is reported as missing there,
together with the page's MongoDB record (status) in that run's database.
Read-only: nothing is uploaded, changed or deleted.

Buckets compared by default: every <audit-bucket>-tNNN bucket on the server
(the repeat buckets -tNNN-rKK are left out; see --include-replicates).

Writes, per bucket with missing objects, missing_<bucket>.txt: one image
file name per line, usable as `bulk_upload --file-list`.

With --file-list (e.g. the page sample of the repeat runs), each bucket is
compared with that list instead: both objects of every listed page are
expected, so pages missing from every bucket are found too.

Usage (where bulk_upload runs, same backend/.env):
    python -m tests.find_missing_minio_objects
    python -m tests.find_missing_minio_objects --file-list tests/replicate_sample.txt \
        --buckets bridge-ui-forms-audit-t000-r02 bridge-ui-forms-audit-t000-r03
    python -m tests.find_missing_minio_objects --buckets bridge-ui-forms-audit-t025 bridge-ui-forms-audit-t050
"""

import re
import argparse
from pathlib import Path, PurePosixPath
from collections import defaultdict

from minio import Minio
from pymongo import MongoClient

from config.settings import settings

SCRIPT_DIR = Path(__file__).resolve().parent


def run_buckets(client: Minio, include_replicates: bool) -> list:
    """The temperature-sweep buckets on the server, sorted."""
    audit_bucket = settings._audit_names()[1]
    pattern = re.compile(
        rf"{re.escape(audit_bucket)}-t\d{{3}}" + (r"(-r\d{2})?" if include_replicates else "")
    )
    return sorted(b.name for b in client.list_buckets() if pattern.fullmatch(b.name))


def bucket_to_db(bucket: str) -> str:
    """The MongoDB database a bulk_upload run with this bucket wrote to:
    <audit-bucket>-t025 -> <audit_db>_t025, <audit-bucket>-t000-r02 -> <audit_db>_t000_r02."""
    audit_db, audit_bucket = settings._audit_names()
    if bucket == audit_bucket:
        return audit_db
    suffix = bucket[len(audit_bucket) + 1:] if bucket.startswith(audit_bucket + "-") else None
    if not suffix:
        raise ValueError(f"{bucket} is not an audit/temperature bucket")
    return f"{audit_db}_{suffix.replace('-', '_')}"


def list_objects(client: Minio, bucket: str) -> set:
    return {
        o.object_name for o in client.list_objects(bucket, recursive=True)
        if not o.is_dir
    }


def image_name_for(key: str, images_by_stem: dict) -> str:
    """The page image file name an object belongs to."""
    path = PurePosixPath(key)
    if path.parts[0] == "form-documents":
        return path.name
    return images_by_stem.get(path.stem, f"{path.stem}.png")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--buckets", nargs="+", default=None,
                        help="Buckets to compare (default: every <audit-bucket>-tNNN bucket)")
    parser.add_argument("--include-audit", action="store_true",
                        help="Also compare the T=0 audit bucket (<audit-bucket>)")
    parser.add_argument("--include-replicates", action="store_true",
                        help="Also compare the repeat buckets (<audit-bucket>-tNNN-rKK). "
                             "Repeats cover only a page sample, so compare them with each other via --buckets")
    parser.add_argument("--file-list", default=None,
                        help="Expected pages, one image name per line (e.g. tests/replicate_sample.txt): "
                             "compare each bucket with these instead of with the other buckets")
    parser.add_argument("--out-dir", default=str(SCRIPT_DIR),
                        help="Where to write missing_<bucket>.txt (default: this folder)")
    args = parser.parse_args()

    client = Minio(
        endpoint=settings.MINIO_ENDPOINT,
        access_key=settings.MINIO_ACCESS_KEY,
        secret_key=settings.MINIO_SECRET_KEY,
        secure=settings.MINIO_SECURE,
        region=settings.MINIO_REGION,
    )
    buckets = args.buckets or run_buckets(client, args.include_replicates)
    if args.include_audit:
        buckets = [settings._audit_names()[1]] + [b for b in buckets if b != settings._audit_names()[1]]
    if not buckets or (len(buckets) < 2 and not args.file_list):
        raise SystemExit(f"Need at least two buckets to compare (or --file-list), found: {buckets}")

    objects = {}
    for bucket in buckets:
        if not client.bucket_exists(bucket):
            raise SystemExit(f"Bucket {bucket} does not exist")
        objects[bucket] = list_objects(client, bucket)

    if args.file_list:
        names = {
            PurePosixPath(line.strip()).name
            for line in Path(args.file_list).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        reference = set()
        for name in names:
            folder = name.split("_", 1)[0].lower()
            reference |= {f"form-documents/{folder}/{name}",
                          f"form-results/{folder}/{PurePosixPath(name).stem}.json"}
        print(f"Expected: {len(names)} pages from {args.file_list} = {len(reference)} objects")
        for bucket in buckets:
            extra = objects[bucket] - reference
            if extra:
                print(f"   ℹ️  {bucket}: {len(extra)} object(s) not in the list (ignored)")
            objects[bucket] &= reference
    else:
        reference = set().union(*objects.values())
    images_by_stem = {
        PurePosixPath(k).stem: PurePosixPath(k).name
        for k in reference if k.startswith("form-documents/")
    }

    print(f"{'bucket':40} {'objects':>8} {'images':>7} {'results':>8} {'missing':>8}")
    for bucket in buckets:
        objs = objects[bucket]
        print(f"{bucket:40} {len(objs):>8} "
              f"{sum(k.startswith('form-documents/') for k in objs):>7} "
              f"{sum(k.startswith('form-results/') for k in objs):>8} "
              f"{len(reference - objs):>8}")
    print(f"{'(expected)' if args.file_list else '(all buckets combined)':40} {len(reference):>8}")

    mongo = MongoClient(settings.get_mongodb_uri())
    try:
        for bucket in buckets:
            missing = sorted(reference - objects[bucket])
            if not missing:
                continue
            db_name = bucket_to_db(bucket)
            coll = mongo[db_name][settings.MONGODB_DB_COLLECTION]
            by_image = defaultdict(list)
            for key in missing:
                by_image[image_name_for(key, images_by_stem)].append(key)

            records = defaultdict(list)
            for doc in coll.find(
                {"image_filename": {"$in": list(by_image)}},
                {"image_filename": 1, "status": 1, "updated_at": 1, "created_at": 1},
            ):
                records[doc["image_filename"]].append(doc)

            print(f"\n{bucket}: {len(missing)} missing object(s), {len(by_image)} page(s) "
                  f"- MongoDB {db_name}.{settings.MONGODB_DB_COLLECTION}")
            for image, keys in sorted(by_image.items()):
                docs = records.get(image, [])
                if not docs:
                    mongo_state = "no MongoDB record"
                else:
                    statuses = ", ".join(str(d.get("status")) for d in docs)
                    mongo_state = f"MongoDB: {len(docs)} record(s), status {statuses}"
                kinds = " + ".join(
                    "image" if k.startswith("form-documents/") else "result JSON" for k in keys
                )
                print(f"   {image:40} missing {kinds:22} | {mongo_state}")
                for k in keys:
                    print(f"      {k}")

            out = Path(args.out_dir) / f"missing_{bucket}.txt"
            out.write_text("\n".join(sorted(by_image)) + "\n", encoding="utf-8")
            print(f"   -> {out}")
    finally:
        mongo.close()


if __name__ == "__main__":
    main()
