"""Storage for paid digital product files.

Production uses Cloudinary with ``resource_type="raw"`` and
``type="authenticated"`` so the stored asset is neither an image
delivery nor publicly reachable from a guessed URL. Downloads are
served by the authenticated order view, which opens the file through
this storage; the signed URL generated here never reaches the browser.

History of the two production failures (2026-12-12):

1. The default media storage (``MediaCloudinaryStorage``,
   ``resource_type="image"``) stored PDF guides as raw assets but
   ``storage.open()`` built an ``image/upload`` URL for them, so
   Cloudinary answered 404.
2. After switching to this raw/authenticated storage, the download
   still answered "temporairement indisponible" (a non-404 storage
   error). The upload relied on ``folder`` + ``use_filename`` and the
   read path re-derived the public ID by prepending the ``MEDIA_URL``
   prefix to whatever name was stored. That round-trip is fragile:
   depending on the product environment's folder mode (fixed vs
   dynamic), the ``public_id`` Cloudinary returns for a
   ``folder``/``use_filename`` upload is not guaranteed to be the
   prefixed path the read path reconstructs, and a signed
   ``raw/authenticated`` delivery URL for a public ID that does not
   match the stored asset is rejected (401/404) instead of serving
   the file. The SDK configuration was also only ever set as a side
   effect of importing ``django-cloudinary-storage`` (or from
   ``CLOUDINARY_*`` environment variables at SDK import time), never
   by this storage itself.

The fix makes the round-trip explicit and defensive:

- the Cloudinary SDK is configured from ``settings.CLOUDINARY_STORAGE``
  (falling back to the ``CLOUDINARY_*`` environment variables) before
  every operation, instead of relying on import side effects;
- uploads pass an explicit ``public_id`` (the full prefixed name,
  extension included, as required for raw assets) and store the
  ``public_id`` Cloudinary returns;
- reads try the stored name exactly as returned by Cloudinary first,
  then the prefixed/unprefixed variants, so assets uploaded by the
  previous version remain downloadable without re-uploading;
- if signed delivery URLs are rejected, reads fall back to
  Cloudinary's signed ``private_download_url`` endpoint;
- failures log the HTTP status and Cloudinary's ``x-cld-error``
  header (never the signed URL or any credential) so the next
  incident is diagnosable from the server logs.
"""

import logging
import os
import time

import cloudinary
import cloudinary.uploader
import cloudinary.utils
import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible

logger = logging.getLogger(__name__)


@deconstructible
class PrivateRawCloudinaryStorage(Storage):
    """Cloudinary raw storage with authenticated (signed) delivery."""

    resource_type = "raw"
    delivery_type = "authenticated"

    # -- configuration -------------------------------------------------

    def _ensure_config(self):
        """Configure the Cloudinary SDK from Django settings.

        ``django-cloudinary-storage`` only calls ``cloudinary.config``
        when its own storage module is imported, and the SDK only
        reads ``CLOUDINARY_*`` environment variables at import time.
        Neither is guaranteed in the worker serving a download, so
        configure explicitly (idempotent) from the same settings the
        rest of the project uses.
        """
        config = getattr(settings, "CLOUDINARY_STORAGE", None) or {}
        cloud_name = config.get("CLOUD_NAME") or os.getenv(
            "CLOUDINARY_CLOUD_NAME", ""
        )
        api_key = config.get("API_KEY") or os.getenv("CLOUDINARY_API_KEY", "")
        api_secret = config.get("API_SECRET") or os.getenv(
            "CLOUDINARY_API_SECRET", ""
        )
        if cloud_name and api_key and api_secret:
            cloudinary.config(
                cloud_name=cloud_name,
                api_key=api_key,
                api_secret=api_secret,
                secure=True,
            )

    # -- naming ----------------------------------------------------------

    def _prefix(self):
        prefix = getattr(settings, "MEDIA_URL", "/media/").lstrip("/")
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        return prefix

    def _prepend_prefix(self, name):
        name = str(name).replace("\\", "/").lstrip("/")
        prefix = self._prefix()
        if prefix and not name.startswith(prefix):
            name = prefix + name
        return name

    def _candidate_public_ids(self, name):
        """Public IDs to try for a stored name, most authoritative first.

        The name stored in the database is the ``public_id`` returned
        by the upload response, so it must be tried exactly as stored
        before any prefix reconstruction. The prefixed variant covers
        legacy snapshots taken from ``upload_to`` paths
        (``produits/fichiers/...``), and the unprefixed variant covers
        assets whose public ID does not include the media prefix
        (dynamic folder mode).
        """
        exact = str(name).replace("\\", "/").lstrip("/")
        candidates = [exact, self._prepend_prefix(exact)]
        prefix = self._prefix()
        if prefix and exact.startswith(prefix):
            candidates.append(exact[len(prefix):])
        seen = []
        for candidate in candidates:
            if candidate and candidate not in seen:
                seen.append(candidate)
        return seen

    # -- signed URLs -----------------------------------------------------

    def _signed_url(self, public_id):
        self._ensure_config()
        url, _options = cloudinary.utils.cloudinary_url(
            public_id,
            resource_type=self.resource_type,
            type=self.delivery_type,
            sign_url=True,
            secure=True,
        )
        return url

    def _private_download_url(self, public_id):
        self._ensure_config()
        _root, dot, extension = public_id.rpartition(".")
        return cloudinary.utils.private_download_url(
            public_id,
            extension if dot else "",
            resource_type=self.resource_type,
            type=self.delivery_type,
            expires_at=int(time.time()) + 3600,
        )

    def _fetch(self, url, method="GET"):
        response = requests.request(method, url, timeout=30)
        if response.status_code not in (200, 404):
            logger.warning(
                "operation=private_raw_cloudinary_fetch status=%s "
                "x_cld_error=%s",
                response.status_code,
                response.headers.get("x-cld-error", ""),
            )
        return response

    # -- Storage API -----------------------------------------------------

    def _open(self, name, mode="rb"):
        last_error_status = None
        candidates = self._candidate_public_ids(name)

        # 1. Signed delivery URL for each candidate public ID.
        for public_id in candidates:
            response = self._fetch(self._signed_url(public_id))
            if response.status_code == 200:
                file = ContentFile(response.content)
                file.name = name
                file.mode = mode
                return file
            if response.status_code != 404:
                last_error_status = response.status_code

        # 2. Signed private download endpoint (bypasses delivery
        #    restrictions that can reject the CDN delivery URL).
        for public_id in candidates:
            response = self._fetch(self._private_download_url(public_id))
            if response.status_code == 200:
                file = ContentFile(response.content)
                file.name = name
                file.mode = mode
                return file
            if response.status_code != 404:
                last_error_status = response.status_code

        if last_error_status is not None:
            raise OSError(
                "Cloudinary refused the private file download "
                f"(HTTP {last_error_status})."
            )
        raise FileNotFoundError(name)

    def _save(self, name, content):
        self._ensure_config()
        public_id = self._prepend_prefix(name)
        response = cloudinary.uploader.upload(
            content,
            public_id=public_id,
            resource_type=self.resource_type,
            type=self.delivery_type,
            overwrite=True,
            invalidate=True,
        )
        return response["public_id"]

    def delete(self, name):
        self._ensure_config()
        for public_id in self._candidate_public_ids(name):
            response = cloudinary.uploader.destroy(
                public_id,
                resource_type=self.resource_type,
                type=self.delivery_type,
                invalidate=True,
            )
            if response.get("result") == "ok":
                return True
        return False

    def exists(self, name):
        for public_id in self._candidate_public_ids(name):
            response = self._fetch(self._signed_url(public_id), method="HEAD")
            if response.status_code == 200:
                return True
        return False

    def size(self, name):
        for public_id in self._candidate_public_ids(name):
            response = self._fetch(self._signed_url(public_id), method="HEAD")
            if response.status_code == 200:
                return int(response.headers["content-length"])
        raise FileNotFoundError(name)

    def url(self, name):
        # Never expose a permanent public URL for a paid file. Callers
        # that legitimately need the bytes go through _open(); this
        # signed URL is only a fallback for admin/debug display and
        # still requires the signature.
        return self._signed_url(self._candidate_public_ids(name)[0])

    def get_available_name(self, name, max_length=None):
        if max_length is None:
            return name
        return name[:max_length]
