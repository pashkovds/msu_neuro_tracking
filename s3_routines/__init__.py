"""Everything that talks to the S3 bucket (storage_plan.md Stages 4-5).

    s3_store.py   bytes to and from the bucket: bounded retries, multipart,
                  download-and-hash verification, the collision guard,
                  presigned URLs
    publish.py    local recordings -> published archive recordings: the
                  six-step publication order, `sync`, `sync-catalog`,
                  `rebuild-catalog`, `gc`, and the server's background publisher

Split out of `recorder/` so the recorder itself - capture, encoding, journal,
manifest, catalog - has no S3 code in it at all. The dependency runs one way:
these modules import `recorder` (the layout, the catalog), never the reverse
except lazily inside the CLI, export and retrieval functions that need a
bucket. Importing the recorder never imports boto3.
"""
