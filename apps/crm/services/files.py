"""Files on CRM records. What may be uploaded is decided in fieldtrack/uploads.py."""
from fieldtrack.uploads import check_upload

from ..models import Attachment


def attach(record, kind, upload, *, actor):
    check_upload(upload)
    return Attachment.objects.create(tenant_id=record.tenant_id, file=upload, name=upload.name[-200:], size=upload.size,
                                     created_by=actor, **{kind: record})
