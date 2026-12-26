"""Tests for the generic upload API and secure file serving (Task 36 - Step 2).

Covers:
  * purpose -> policy resolution and the fail-closed default (client visibility is never
    trusted; the server decides public vs private);
  * upload validation (declared type, magic bytes, declared/content mismatch, size);
  * authorization (staff/agency gates and booking access for private reads);
  * private vs public access on ``GET /uploads/files/<key>``;
  * storage errors mapped to HTTP responses.

Run with:
    backend/.venv/Scripts/python.exe tests/test_uploads_api.py
"""

import dataclasses
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from fastapi.responses import FileResponse, StreamingResponse  # noqa: E402

from app import models  # noqa: E402
from app.routers import uploads  # noqa: E402
from app.services import storage  # noqa: E402

PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 8
WEBP_BYTES = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 4
HTML_BYTES = b"<html><script>alert(1)</script></html>"


def make_upload(content, *, filename="doc.pdf", content_type="application/pdf", size=None):
    upload = types.SimpleNamespace()
    upload.file = io.BytesIO(content)
    upload.filename = filename
    upload.content_type = content_type
    upload.size = len(content) if size is None else size
    return upload


class FakeQuery:
    def __init__(self, result):
        self._result = result

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._result


class FakeDb:
    def __init__(self, *, agency=None, document=None, booking=None):
        self._agency = agency
        self._document = document
        self._booking = booking

    def query(self, model):
        if model is models.Agency:
            return FakeQuery(self._agency)
        if model is models.TripBookingDocument:
            return FakeQuery(self._document)
        if model is models.TripBooking:
            return FakeQuery(self._booking)
        return FakeQuery(None)


def make_user(user_id=3, role="user", agency_id=None):
    return types.SimpleNamespace(id=user_id, role=role, agency_id=agency_id)


class FakeRemoteStorage:
    """Minimal non-local backend so the streaming (``open``) serving branch is exercised."""

    name = "r2"
    PUBLIC_BASE = "https://cdn.example.com"
    PRESIGNED_URL = "https://acct.r2.cloudflarestorage.com/key?X-Amz-Expires=900&X-Amz-Signature=deadbeef"

    def __init__(self, *, exists=True, open_error=None, payload=PDF_BYTES, save_error=None):
        self._exists = exists
        self._open_error = open_error
        self._payload = payload
        self._save_error = save_error
        self.saved = {}

    def save(self, key, source, **kwargs):
        if self._save_error is not None:
            raise self._save_error
        self.saved[key] = source.read() if hasattr(source, "read") else b""
        return key

    def url(self, key, *, visibility="private", expires_in=None):
        if visibility == "public":
            return f"{self.PUBLIC_BASE}/{key}"
        # Emulate an R2 presigned URL for private objects.
        return self.PRESIGNED_URL

    def exists(self, key):
        return self._exists

    def open(self, key):
        if self._open_error is not None:
            raise self._open_error
        return io.BytesIO(self._payload)


ACTIVE_AGENCY = types.SimpleNamespace(id=5, status="active")
PENDING_AGENCY = types.SimpleNamespace(id=5, status="pending")
AGENCY_USER = make_user(user_id=10, role="agency", agency_id=5)
ADMIN_USER = make_user(user_id=99, role="admin")
CUSTOMER_USER = make_user(user_id=3, role="user")


def _replace_policy(name, **changes):
    return dataclasses.replace(uploads.UPLOAD_POLICIES[name], **changes)


class StorageSandboxMixin:
    """Provides a real LocalStorage rooted in a temporary directory."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = storage.LocalStorage(root=self.root)
        self._get_storage = patch.object(uploads.storage, "get_storage", return_value=self.store)
        self._get_storage.start()
        self.addCleanup(self._get_storage.stop)
        self.addCleanup(self._tmp.cleanup)

    def write_file(self, key, content=PDF_BYTES):
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return key


# --------------------------------------------------------------------------- #
# Policy resolution / client-visibility is never trusted
# --------------------------------------------------------------------------- #
class PolicyResolutionTests(unittest.TestCase):
    def test_default_purpose_is_private_booking_document(self):
        policy = uploads._resolve_policy(None)
        self.assertEqual(policy.name, uploads.UPLOAD_PURPOSE_BOOKING_DOCUMENT)
        self.assertEqual(policy.visibility, storage.VISIBILITY_PRIVATE)

    def test_blank_purpose_fails_closed_to_private(self):
        self.assertEqual(
            uploads._resolve_policy("   ").name, uploads.UPLOAD_PURPOSE_BOOKING_DOCUMENT
        )

    def test_agency_media_purpose_is_public(self):
        policy = uploads._resolve_policy("agency_media")
        self.assertEqual(policy.visibility, storage.VISIBILITY_PUBLIC)

    def test_purpose_aliases_and_shape(self):
        self.assertEqual(uploads._resolve_policy("media").name, uploads.UPLOAD_PURPOSE_AGENCY_MEDIA)
        self.assertEqual(uploads._resolve_policy("Agency-Media").name, uploads.UPLOAD_PURPOSE_AGENCY_MEDIA)
        self.assertEqual(uploads._resolve_policy("document").name, uploads.UPLOAD_PURPOSE_BOOKING_DOCUMENT)

    def test_unknown_purpose_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            uploads._resolve_policy("secrets")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_every_policy_has_a_server_side_visibility(self):
        for policy in uploads.UPLOAD_POLICIES.values():
            self.assertIn(policy.visibility, storage.SUPPORTED_VISIBILITIES)


# --------------------------------------------------------------------------- #
# Upload validation + response contract
# --------------------------------------------------------------------------- #
class UploadEndpointTests(StorageSandboxMixin, unittest.TestCase):
    def _upload(self, upload, *, purpose=None, db=None, who=ADMIN_USER):
        return uploads.upload_file(file=upload, purpose=purpose, db=db or FakeDb(), user=who)

    def test_response_contract(self):
        result = self._upload(make_upload(PDF_BYTES), who=ADMIN_USER)
        self.assertEqual(set(result.keys()), {"url", "file_url"})

    def test_booking_document_stored_privately_returns_internal_key(self):
        result = self._upload(make_upload(PDF_BYTES), purpose=None, who=ADMIN_USER)
        self.assertTrue(result["file_url"].startswith("uploads/booking_documents/99/"))
        self.assertTrue(result["file_url"].endswith(".pdf"))
        # Local private files have no public URL, so the internal key is returned verbatim.
        self.assertEqual(result["url"], result["file_url"])

    def test_agency_media_stored_publicly_under_agency_prefix(self):
        result = self._upload(
            make_upload(PNG_BYTES, filename="logo.png", content_type="image/png"),
            purpose="agency_media",
            db=FakeDb(agency=ACTIVE_AGENCY),
            who=AGENCY_USER,
        )
        self.assertIn("uploads/agency_media/5/", result["file_url"])
        self.assertEqual(result["url"], result["file_url"])
        self.assertTrue((self.root / result["file_url"]).is_file())

    def test_agency_media_rejects_non_image(self):
        with self.assertRaises(HTTPException) as ctx:
            self._upload(
                make_upload(PDF_BYTES),
                purpose="agency_media",
                db=FakeDb(agency=ACTIVE_AGENCY),
                who=AGENCY_USER,
            )
        self.assertEqual(ctx.exception.status_code, 400)

    def test_unknown_magic_bytes_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            self._upload(make_upload(HTML_BYTES, content_type="application/octet-stream"), who=ADMIN_USER)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_declared_type_mismatch_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            self._upload(make_upload(PDF_BYTES, filename="x.png", content_type="image/png"), who=ADMIN_USER)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("match", ctx.exception.detail.lower())

    def test_declared_size_over_limit_rejected(self):
        policy = _replace_policy(uploads.UPLOAD_PURPOSE_BOOKING_DOCUMENT, max_bytes=8)
        with patch.dict(uploads.UPLOAD_POLICIES, {uploads.UPLOAD_PURPOSE_BOOKING_DOCUMENT: policy}):
            with self.assertRaises(HTTPException) as ctx:
                self._upload(make_upload(PDF_BYTES, size=9), who=ADMIN_USER)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("large", ctx.exception.detail.lower())

    def test_stream_size_ceiling_mapped_to_400(self):
        policy = _replace_policy(uploads.UPLOAD_PURPOSE_BOOKING_DOCUMENT, max_bytes=8)
        with patch.dict(uploads.UPLOAD_POLICIES, {uploads.UPLOAD_PURPOSE_BOOKING_DOCUMENT: policy}):
            with self.assertRaises(HTTPException) as ctx:
                # Unknown declared size -> the streaming ceiling is what rejects it.
                self._upload(make_upload(PDF_BYTES, size=None), who=ADMIN_USER)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("large", ctx.exception.detail.lower())

    def test_traversal_filename_is_sanitized(self):
        result = self._upload(
            make_upload(PDF_BYTES, filename="../../../etc/passwd.pdf"), who=ADMIN_USER
        )
        self.assertNotIn("..", result["file_url"])
        self.assertTrue(result["file_url"].endswith(".pdf"))


# --------------------------------------------------------------------------- #
# Authorization
# --------------------------------------------------------------------------- #
class UploadAuthorizationTests(StorageSandboxMixin, unittest.TestCase):
    def test_booking_document_rejects_non_staff(self):
        with self.assertRaises(HTTPException) as ctx:
            uploads.upload_file(
                file=make_upload(PDF_BYTES), purpose="booking_document", db=FakeDb(), user=CUSTOMER_USER
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_booking_document_allows_agency_and_admin(self):
        for who in (AGENCY_USER, ADMIN_USER):
            result = uploads.upload_file(
                file=make_upload(PDF_BYTES), purpose="booking_document", db=FakeDb(), user=who
            )
            self.assertIn("uploads/booking_documents/", result["file_url"])

    def test_agency_media_rejects_non_agency(self):
        with self.assertRaises(HTTPException) as ctx:
            uploads.upload_file(
                file=make_upload(PNG_BYTES, content_type="image/png"),
                purpose="agency_media",
                db=FakeDb(),
                user=CUSTOMER_USER,
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_agency_media_rejects_inactive_agency(self):
        with self.assertRaises(HTTPException) as ctx:
            uploads.upload_file(
                file=make_upload(PNG_BYTES, content_type="image/png"),
                purpose="agency_media",
                db=FakeDb(agency=PENDING_AGENCY),
                user=AGENCY_USER,
            )
        self.assertEqual(ctx.exception.status_code, 403)


# --------------------------------------------------------------------------- #
# Private / public file access
# --------------------------------------------------------------------------- #
class FileServingTests(StorageSandboxMixin, unittest.TestCase):
    def test_traversal_key_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            uploads.serve_upload(key="../../etc/passwd", db=FakeDb(), user=ADMIN_USER)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_unknown_prefix_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            uploads.serve_upload(key="uploads/somewhere/1/x.pdf", db=FakeDb(), user=ADMIN_USER)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_public_media_served_without_auth(self):
        key = self.write_file("uploads/agency_media/5/logo.png", PNG_BYTES)
        response = uploads.serve_upload(key=key, db=FakeDb(), user=None)
        # Local provider serves the contained path directly.
        self.assertIsInstance(response, FileResponse)
        self.assertEqual(response.media_type, "image/png")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")

    def test_remote_provider_streams_via_open(self):
        remote = FakeRemoteStorage(payload=PNG_BYTES)
        with patch.object(uploads.storage, "get_storage", return_value=remote):
            response = uploads.serve_upload(key="uploads/agency_media/5/logo.png", db=FakeDb(), user=None)
        self.assertIsInstance(response, StreamingResponse)
        self.assertEqual(response.media_type, "image/png")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")

    def test_missing_file_returns_404(self):
        with self.assertRaises(HTTPException) as ctx:
            uploads.serve_upload(key="uploads/agency_media/5/missing.png", db=FakeDb(), user=None)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_private_document_requires_auth(self):
        self.write_file("uploads/booking_documents/1/x.pdf")
        with self.assertRaises(HTTPException) as ctx:
            uploads.serve_upload(key="uploads/booking_documents/1/x.pdf", db=FakeDb(), user=None)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_private_document_unreferenced_fails_closed(self):
        self.write_file("uploads/booking_documents/1/x.pdf")
        with self.assertRaises(HTTPException) as ctx:
            uploads.serve_upload(
                key="uploads/booking_documents/1/x.pdf", db=FakeDb(document=None), user=ADMIN_USER
            )
        self.assertEqual(ctx.exception.status_code, 404)

    def test_private_document_denied_to_unrelated_user(self):
        key = self.write_file("uploads/booking_documents/1/x.pdf")
        doc = types.SimpleNamespace(booking_id=7, file_url=key)
        booking = types.SimpleNamespace(id=7, user_id=42, agency_id=None)
        with self.assertRaises(HTTPException) as ctx:
            uploads.serve_upload(
                key=key, db=FakeDb(document=doc, booking=booking), user=make_user(user_id=3)
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_private_document_served_to_booking_owner(self):
        key = self.write_file("uploads/booking_documents/1/x.pdf")
        doc = types.SimpleNamespace(booking_id=7, file_url=key)
        booking = types.SimpleNamespace(id=7, user_id=3, agency_id=None)
        response = uploads.serve_upload(
            key=key, db=FakeDb(document=doc, booking=booking), user=make_user(user_id=3)
        )
        self.assertIsInstance(response, FileResponse)
        self.assertEqual(response.media_type, "application/pdf")

    def test_private_document_served_to_admin(self):
        key = self.write_file("uploads/booking_documents/1/x.pdf")
        doc = types.SimpleNamespace(booking_id=7, file_url="/" + key)
        booking = types.SimpleNamespace(id=7, user_id=42, agency_id=None)
        response = uploads.serve_upload(
            key=key, db=FakeDb(document=doc, booking=booking), user=ADMIN_USER
        )
        self.assertIsInstance(response, FileResponse)
        self.assertEqual(response.media_type, "application/pdf")


# --------------------------------------------------------------------------- #
# Storage errors
# --------------------------------------------------------------------------- #
class StorageErrorTests(StorageSandboxMixin, unittest.TestCase):
    def test_save_storage_error_maps_to_500(self):
        with patch.object(self.store, "save", side_effect=storage.StorageError("boom")):
            with self.assertRaises(HTTPException) as ctx:
                uploads.upload_file(
                    file=make_upload(PDF_BYTES),
                    purpose="booking_document",
                    db=FakeDb(),
                    user=ADMIN_USER,
                )
        self.assertEqual(ctx.exception.status_code, 500)

    def test_open_storage_error_maps_to_500(self):
        # ``open`` is the streaming (remote-provider) branch; a local read uses
        # FileResponse, so a fake remote backend drives the failure path.
        remote = FakeRemoteStorage(open_error=storage.StorageError("boom"))
        with patch.object(uploads.storage, "get_storage", return_value=remote):
            with self.assertRaises(HTTPException) as ctx:
                uploads.serve_upload(key="uploads/agency_media/5/logo.png", db=FakeDb(), user=None)
        self.assertEqual(ctx.exception.status_code, 500)

    def test_exists_storage_error_maps_to_500(self):
        class _ExistsBoom(FakeRemoteStorage):
            def exists(self, key):
                raise storage.StorageError("boom")

        with patch.object(uploads.storage, "get_storage", return_value=_ExistsBoom()):
            with self.assertRaises(HTTPException) as ctx:
                uploads.serve_upload(key="uploads/agency_media/5/logo.png", db=FakeDb(), user=None)
        self.assertEqual(ctx.exception.status_code, 500)


# --------------------------------------------------------------------------- #
# R2 private handling - stable key, authorized read, no persisted presigned URL
# --------------------------------------------------------------------------- #
class R2PrivateUploadRegressionTests(unittest.TestCase):
    """Step 5: private uploads persist a stable key and read back via auth, not presign."""

    def setUp(self):
        self.remote = FakeRemoteStorage()
        self._p = patch.object(uploads.storage, "get_storage", return_value=self.remote)
        self._p.start()
        self.addCleanup(self._p.stop)

    def _upload_private(self):
        return uploads.upload_file(
            file=make_upload(PDF_BYTES), purpose="booking_document", db=FakeDb(), user=ADMIN_USER
        )

    def test_private_upload_returns_stable_key_not_presigned(self):
        result = self._upload_private()
        self.assertTrue(result["file_url"].startswith("uploads/booking_documents/99/"))
        self.assertFalse(result["file_url"].startswith("http"))
        self.assertEqual(result["url"], result["file_url"])
        # The object really reached the provider under the persisted key.
        self.assertIn(result["file_url"], self.remote.saved)

    def test_private_upload_ignores_provider_presigned_url(self):
        # The provider hands back an expiring presigned URL for private objects; the
        # upload API must never persist it.
        result = self._upload_private()
        self.assertNotEqual(result["file_url"], FakeRemoteStorage.PRESIGNED_URL)
        self.assertNotIn("X-Amz-Signature", result["file_url"])

    def test_served_url_keeps_public_provider_url(self):
        policy = uploads.UPLOAD_POLICIES[uploads.UPLOAD_PURPOSE_AGENCY_MEDIA]
        served = uploads._served_url(self.remote, "uploads/agency_media/5/logo.png", policy)
        self.assertEqual(served, f"{FakeRemoteStorage.PUBLIC_BASE}/uploads/agency_media/5/logo.png")

    def test_public_media_upload_keeps_provider_public_url(self):
        result = uploads.upload_file(
            file=make_upload(PNG_BYTES, filename="logo.png", content_type="image/png"),
            purpose="agency_media",
            db=FakeDb(agency=ACTIVE_AGENCY),
            user=AGENCY_USER,
        )
        self.assertTrue(
            result["file_url"].startswith(FakeRemoteStorage.PUBLIC_BASE + "/uploads/agency_media/5/")
        )
        self.assertEqual(result["url"], result["file_url"])

    def test_private_key_is_readable_through_authorized_route(self):
        key = self._upload_private()["file_url"]
        doc = types.SimpleNamespace(booking_id=7, file_url=key)
        booking = types.SimpleNamespace(id=7, user_id=42, agency_id=None)
        response = uploads.serve_upload(key=key, db=FakeDb(document=doc, booking=booking), user=ADMIN_USER)
        self.assertIsInstance(response, StreamingResponse)
        self.assertEqual(response.media_type, "application/pdf")

    def test_private_key_read_denied_without_authorization(self):
        key = self._upload_private()["file_url"]
        doc = types.SimpleNamespace(booking_id=7, file_url=key)
        booking = types.SimpleNamespace(id=7, user_id=42, agency_id=None)
        with self.assertRaises(HTTPException) as ctx:
            uploads.serve_upload(
                key=key, db=FakeDb(document=doc, booking=booking), user=make_user(user_id=3)
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_private_key_read_requires_authentication(self):
        key = self._upload_private()["file_url"]
        with self.assertRaises(HTTPException) as ctx:
            uploads.serve_upload(key=key, db=FakeDb(), user=None)
        self.assertEqual(ctx.exception.status_code, 401)


# --------------------------------------------------------------------------- #
# Sprint 3.3.2 - package_image policy and secure package image upload
# --------------------------------------------------------------------------- #
class PackageImagePolicyTests(unittest.TestCase):
    def test_package_image_purpose_is_public_images_only_agency_owned(self):
        policy = uploads._resolve_policy("package_image")
        self.assertEqual(policy.name, uploads.UPLOAD_PURPOSE_PACKAGE_IMAGE)
        self.assertEqual(policy.visibility, storage.VISIBILITY_PUBLIC)
        self.assertEqual(policy.allowed_types, storage.IMAGE_MIME_EXTENSIONS)
        self.assertEqual(policy.key_prefix, "uploads/packages")
        self.assertTrue(policy.require_agency)

    def test_package_image_purpose_aliases(self):
        for alias in ("package_image", "package-image", "PACKAGE_IMAGE", "package", "packageimage"):
            with self.subTest(alias=alias):
                self.assertEqual(
                    uploads._resolve_policy(alias).name, uploads.UPLOAD_PURPOSE_PACKAGE_IMAGE
                )

    def test_unknown_purpose_still_fails_closed(self):
        # A blank purpose must remain the private booking_document default.
        self.assertEqual(
            uploads._resolve_policy(None).name, uploads.UPLOAD_PURPOSE_BOOKING_DOCUMENT
        )

    def test_package_image_default_size_cap_is_at_most_10mb(self):
        self.assertLessEqual(uploads.MAX_PACKAGE_IMAGE_UPLOAD_BYTES, 10 * 1024 * 1024)


class PackageImageUploadTests(StorageSandboxMixin, unittest.TestCase):
    def _upload(self, upload, *, db=None, who=AGENCY_USER):
        return uploads.upload_file(
            file=upload,
            purpose="package_image",
            db=db or FakeDb(agency=ACTIVE_AGENCY),
            user=who,
        )

    def test_accepts_jpeg_png_and_webp(self):
        cases = [
            ("cover.jpg", "image/jpeg", JPEG_BYTES),
            ("cover.png", "image/png", PNG_BYTES),
            ("cover.webp", "image/webp", WEBP_BYTES),
        ]
        for filename, content_type, payload in cases:
            with self.subTest(content_type=content_type):
                result = self._upload(
                    make_upload(payload, filename=filename, content_type=content_type)
                )
                self.assertIn(f"uploads/packages/{ACTIVE_AGENCY.id}/", result["file_url"])
                self.assertEqual(result["url"], result["file_url"])
                self.assertTrue((self.root / result["file_url"]).is_file())

    def test_declared_mime_mismatch_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            self._upload(make_upload(JPEG_BYTES, filename="cover.png", content_type="image/png"))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_invalid_magic_bytes_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            self._upload(make_upload(HTML_BYTES, filename="cover.png", content_type="image/png"))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_oversized_image_rejected(self):
        policy = _replace_policy(uploads.UPLOAD_PURPOSE_PACKAGE_IMAGE, max_bytes=8)
        with patch.dict(uploads.UPLOAD_POLICIES, {uploads.UPLOAD_PURPOSE_PACKAGE_IMAGE: policy}):
            with self.assertRaises(HTTPException) as ctx:
                self._upload(make_upload(PNG_BYTES, filename="cover.png", content_type="image/png"))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("large", ctx.exception.detail.lower())

    def test_traversal_filename_is_sanitized(self):
        result = self._upload(
            make_upload(PNG_BYTES, filename="../../../etc/passwd.png", content_type="image/png")
        )
        self.assertNotIn("..", result["file_url"])
        self.assertTrue(result["file_url"].endswith(".png"))

    def test_rejects_non_agency_caller(self):
        with self.assertRaises(HTTPException) as ctx:
            self._upload(
                make_upload(PNG_BYTES, filename="cover.png", content_type="image/png"),
                db=FakeDb(),
                who=CUSTOMER_USER,
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_rejects_inactive_agency(self):
        with self.assertRaises(HTTPException) as ctx:
            self._upload(
                make_upload(PNG_BYTES, filename="cover.png", content_type="image/png"),
                db=FakeDb(agency=PENDING_AGENCY),
                who=AGENCY_USER,
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_stored_key_is_owned_by_the_uploading_agency(self):
        result = self._upload(
            make_upload(PNG_BYTES, filename="cover.png", content_type="image/png")
        )
        key = result["file_url"]
        self.assertTrue(key.startswith("uploads/packages/"))
        # The agency id segment is the authenticated agency, never a client value.
        self.assertEqual(key.split("/")[2], str(ACTIVE_AGENCY.id))

    def test_public_provider_url_is_preserved(self):
        remote = FakeRemoteStorage(payload=PNG_BYTES)
        with patch.object(uploads.storage, "get_storage", return_value=remote):
            result = self._upload(
                make_upload(PNG_BYTES, filename="cover.png", content_type="image/png")
            )
        self.assertTrue(
            result["file_url"].startswith(FakeRemoteStorage.PUBLIC_BASE + "/uploads/packages/")
        )

    def test_uploaded_image_is_served_publicly_and_policy_resolves(self):
        result = self._upload(
            make_upload(PNG_BYTES, filename="cover.png", content_type="image/png")
        )
        key = result["file_url"]
        # The serving route maps the key back to the public package_image policy.
        policy = uploads._policy_for_key(storage.normalize_key(key))
        self.assertIsNotNone(policy)
        self.assertEqual(policy.visibility, storage.VISIBILITY_PUBLIC)
        response = uploads.serve_upload(key=key, db=FakeDb(), user=None)
        self.assertIsInstance(response, FileResponse)
        self.assertEqual(response.media_type, "image/png")

    def test_package_prefix_does_not_collide_with_agency_media(self):
        self.assertIs(
            uploads._policy_for_key("uploads/agency_media/5/x.png"),
            uploads.UPLOAD_POLICIES[uploads.UPLOAD_PURPOSE_AGENCY_MEDIA],
        )
        self.assertIs(
            uploads._policy_for_key("uploads/packages/5/x.png"),
            uploads.UPLOAD_POLICIES[uploads.UPLOAD_PURPOSE_PACKAGE_IMAGE],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
