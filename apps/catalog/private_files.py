"""Files only paying buyers may download (digital products). They never get a public URL:
on disk they sit in MEDIA_ROOT/private, which Caddy refuses to serve (docker/Caddyfile*),
and on S3 they sit under private/, outside the publicly readable media/ (the bucket refuses ACLs, so none is sent;
the server's role needs access to private/*, see deploy/aws/ec2-t3-small.yaml). Django streams them after checking
who asks."""
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible
from django.utils.functional import LazyObject


class PrivateFolder(FileSystemStorage):
    """MEDIA_ROOT/private, read from the settings each time (tests point MEDIA_ROOT at their own folder)."""
    @property
    def base_location(self):
        return Path(settings.MEDIA_ROOT) / "private"

    @property
    def location(self):
        return str(self.base_location.absolute())


class PrivateStorage(LazyObject):
    def _setup(self):
        if settings.STORAGES["default"]["BACKEND"].endswith("S3Storage"):
            from storages.backends.s3 import S3Storage
            self._wrapped = S3Storage(location="private", default_acl=None, object_parameters={},
                querystring_auth=True, custom_domain=None, file_overwrite=False)
        else:
            self._wrapped = PrivateFolder(base_url=None)


private_storage = PrivateStorage()


def private_storage_callable():
    return private_storage


@deconstructible
class DigitalUploadPath:
    """digital/<store>/<random>/<file name>: the buyer sees the seller's file name."""

    def __call__(self, instance, filename):
        store = getattr(instance, "store", None)
        safe = "".join(c for c in filename if c.isalnum() or c in "._- ")[:120] or "file"
        return f"digital/{store.slug if store else 'store'}/{uuid.uuid4().hex}/{safe}"
