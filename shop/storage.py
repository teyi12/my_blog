"""Storage for paid digital product files.

Production uses Cloudinary with ``resource_type="raw"`` and
``type="authenticated"`` so the stored asset is neither an image
delivery nor publicly reachable from a guessed URL. Downloads are
served by the authenticated order view, which opens the file through
this storage; the signed URL generated here never reaches the browser.

The previous configuration used the default media storage
(``MediaCloudinaryStorage``, ``resource_type="image"``): uploads of
PDF guides landed as raw assets, but ``storage.open()`` built an
``image/upload`` URL for them, Cloudinary answered 404 and the
download view reported the file as temporarily unavailable.
"""

import os

import cloudinary
import cloudinary.uploader
import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible


@deconstructible
class PrivateRawCloudinaryStorage(Storage):
    """Cloudinary raw storage with authenticated (signed) delivery."""

    resource_type = "raw"
    delivery_type = "authenticated"

    def _prefix(self):
        prefix = getattr(settings, "MEDIA_URL", "/media/").lstrip("/")
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        return prefix

    def _prepend_prefix(self, name):
        name = str(name).replace("\\", "/")
        prefix = self._prefix()
        if prefix and not name.startswith(prefix):
            name = prefix + name
        return name

    def _signed_url(self, name):
        public_id = self._prepend_prefix(name)
        url, _options = cloudinary.utils.cloudinary_url(
            public_id,
            resource_type=self.resource_type,
            type=self.delivery_type,
            sign_url=True,
            secure=True,
        )
        return url

    def _open(self, name, mode="rb"):
        response = requests.get(self._signed_url(name), timeout=30)
        if response.status_code == 404:
            raise FileNotFoundError(name)
        response.raise_for_status()
        file = ContentFile(response.content)
        file.name = name
        file.mode = mode
        return file

    def _save(self, name, content):
        name = self._prepend_prefix(name)
        folder = os.path.dirname(name)
        options = {
            "resource_type": self.resource_type,
            "type": self.delivery_type,
            "use_filename": True,
            "unique_filename": False,
            "overwrite": False,
        }
        if folder:
            options["folder"] = folder
        response = cloudinary.uploader.upload(content, **options)
        return response["public_id"]

    def delete(self, name):
        response = cloudinary.uploader.destroy(
            self._prepend_prefix(name),
            resource_type=self.resource_type,
            type=self.delivery_type,
            invalidate=True,
        )
        return response.get("result") == "ok"

    def exists(self, name):
        response = requests.head(self._signed_url(name), timeout=30)
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    def size(self, name):
        response = requests.head(self._signed_url(name), timeout=30)
        if response.status_code == 404:
            raise FileNotFoundError(name)
        response.raise_for_status()
        return int(response.headers["content-length"])

    def url(self, name):
        # Never expose a permanent public URL for a paid file. Callers
        # that legitimately need the bytes go through _open(); this
        # signed URL is only a fallback for admin/debug display and
        # still requires the signature.
        return self._signed_url(name)

    def get_available_name(self, name, max_length=None):
        if max_length is None:
            return name
        return name[:max_length]
