# backend/cli/reset_form_data.py
"""
Clear the form-processing data of the PRODUCTION destination, so a bulk
upload can be re-run from scratch.

Clears, using the names in backend/.env (config.settings):
  MongoDB <MONGODB_DB_NAME>:
    <MONGODB_DB_COLLECTION>                   form results (bulk_upload / API writes)
    <MONGODB_PATIENT_SUMMARY_COLLECTION>      built from the form results
    <MONGODB_CHANGE_STREAM_STATE_COLLECTION>  its watcher's resume position
    <MONGODB_VIZ_COLLECTION>                  built from patient_summary
    <MONGODB_VIZ_STREAM_STATE_COLLECTION>     its watcher's resume position
  MinIO <MINIO_BUCKET_NAME>: every object (the bucket itself is kept).
Any other collection in the database is left alone.

Without --confirm it only shows what would be cleared. With --confirm it asks
you to type the database name before deleting anything. It never touches the
audit or temperature-sweep destinations.

Stop the API first: its change stream watchers write to these collections and
break when a watched collection is dropped.

Usage:
    python -m cli.reset_form_data              # show what would be cleared
    python -m cli.reset_form_data --confirm    # clear it (asks for the DB name)

Then: bulk_upload, cli.backfill_patient_summary, cli.backfill_viz, start the API.
"""

import re
import sys

import click
from minio import Minio
from minio.deleteobjects import DeleteObject
from pymongo import MongoClient

from config.settings import settings


def _targets() -> tuple:
    db = settings.MONGODB_DB_NAME
    collections = [
        settings.MONGODB_DB_COLLECTION,
        settings.MONGODB_PATIENT_SUMMARY_COLLECTION,
        settings.MONGODB_CHANGE_STREAM_STATE_COLLECTION,
        settings.MONGODB_VIZ_COLLECTION,
        settings.MONGODB_VIZ_STREAM_STATE_COLLECTION,
    ]
    return db, collections, settings.MINIO_BUCKET_NAME


def _refuse_non_production(db: str, bucket: str) -> None:
    """Never clear an audit or temperature-sweep destination by mistake."""
    audit_db, audit_bucket = settings._audit_names()
    if settings.AUDIT_PROFILE_ACTIVE or db == audit_db or bucket == audit_bucket:
        sys.exit(f"❌ Refusing: {db}/{bucket} is the audit destination, not production")
    if re.search(r"_t\d{3}(_r\d{2})?$", db) or re.search(r"-t\d{3}(-r\d{2})?$", bucket):
        sys.exit(f"❌ Refusing: {db}/{bucket} looks like a temperature-sweep destination")


@click.command()
@click.option("--confirm", is_flag=True, default=False,
              help="Actually clear the data (asks you to type the database name first)")
def reset_form_data(confirm: bool) -> None:
    """Clear production form results, derived summaries and stored objects."""
    db_name, collections, bucket = _targets()
    _refuse_non_production(db_name, bucket)

    mongo = MongoClient(settings.get_mongodb_uri())
    minio = Minio(
        endpoint=settings.MINIO_ENDPOINT,
        access_key=settings.MINIO_ACCESS_KEY,
        secret_key=settings.MINIO_SECRET_KEY,
        secure=settings.MINIO_SECURE,
        region=settings.MINIO_REGION,
    )
    try:
        db = mongo[db_name]
        existing = set(db.list_collection_names())
        click.echo(f"MongoDB database: {db_name}")
        for name in collections:
            count = db[name].estimated_document_count() if name in existing else 0
            click.echo(f"   {name:40} {count:>10,} document(s)" + ("" if name in existing else "   (absent)"))
        others = sorted(existing - set(collections))
        if others:
            click.echo(f"   kept, not cleared: {', '.join(others)}")

        bucket_exists = minio.bucket_exists(bucket)
        objects = [o.object_name for o in minio.list_objects(bucket, recursive=True)] if bucket_exists else []
        click.echo(f"MinIO {settings.MINIO_ENDPOINT} bucket: {bucket}"
                   + (f"   {len(objects):,} object(s)" if bucket_exists else "   (absent)"))

        if not confirm:
            click.echo("\nNothing cleared. Re-run with --confirm to clear the above.")
            return

        typed = click.prompt(f"\nType the database name ({db_name}) to clear it", default="", show_default=False)
        if typed.strip() != db_name:
            click.echo("Names differ - nothing cleared.")
            return

        for name in collections:
            if name in existing:
                db.drop_collection(name)
                click.echo(f"   🗑️  dropped {db_name}.{name}")
        if objects:
            errors = list(minio.remove_objects(bucket, (DeleteObject(k) for k in objects)))
            for err in errors:
                click.echo(f"   ❌ {err}")
            left = sum(1 for _ in minio.list_objects(bucket, recursive=True))
            click.echo(f"   🗑️  removed {len(objects) - len(errors):,} object(s) from {bucket}; {left} left")
        click.echo("Done.")
    finally:
        mongo.close()


if __name__ == "__main__":
    reset_form_data()
