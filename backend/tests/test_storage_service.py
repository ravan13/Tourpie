"""Storage-provider tests for Task 36 (Steps 1-4 audit).

Everything here is hermetic - no network, no real Cloudflare R2 and no production
credentials:

  * :class:`LocalStorageTests` runs the local provider against a real temp directory.
  * :class:`R2StorageTests` drives :class:`R2Storage` against an in-process fake
    ``boto3`` / ``botocore`` so the S3-compatible code paths (upload_fileobj,
    get_object, head_object, delete_object, public URL, presigned URL) are exercised
    without a provider connection.
  * :class:`FactoryConfigTests` covers provider selection and configuration failures.

Run with:
    backend/.venv/Scripts/python.exe tests/test_storage_service.py
"""

import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402

from app.routers import agencies  # noqa: E402
from app.services import storage  # noqa: E402


# --------------------------------------------------------------------------- #
# Fake AWS SDK so R2Storage can be exercised without boto3 installed
# --------------------------------------------------------------------------- #
def _make_fake_aws():
    """Build fake ``boto3`` / ``botocore`` modules plus the mock S3 client.

    Returns ``(modules, client, ClientError, BotoCoreError)``. ``modules`` is ready to
    feed to ``patch.dict(sys.modules, ...)``.
    """
    s3_client = MagicMock(name="s3_client")

    boto3_mod = types.ModuleType("boto3")
    boto3_mod.client = MagicMock(name="boto3.client", return_value=s3_client)

    botocore_mod = types.ModuleType("botocore")
    config_mod = types.ModuleType("botocore.config")
    exceptions_mod = types.ModuleType("botocore.exceptions")

    class Config:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class ClientError(Exception):
        def __init__(self, error_response, operation_name="Operation"):
            self.response = error_response
            self.operation_name = operation_name
            super().__init__(str(error_response))

    class BotoCoreError(Exception):
        pass

    config_mod.Config = Config
    exceptions_mod.ClientError = ClientError
    exceptions_mod.BotoCoreError = BotoCoreError
    botocore_mod.config = config_mod
    botocore_mod.exceptions = exceptions_mod

    modules = {
        "boto3": boto3_mod,
        "botocore": botocore_mod,
        "botocore.config": config_mod,
        "botocore.exceptions": exceptions_mod,
    }
    return modules, s3_client, ClientError, BotoCoreError


# --------------------------------------------------------------------------- #
# LocalStorage - upload / read / delete / URL / containment
# --------------------------------------------------------------------------- #
class LocalStorageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.store = storage.LocalStorage(root=self.root)

    def test_save_then_open_roundtrip(self):
        key = self.store.save("uploads/agency_media/5/logo.png", io.BytesIO(b"PNGDATA"))
        self.assertEqual(key, "uploads/agency_media/5/logo.png")
        self.assertTrue((self.root / key).is_file())
        with self.store.open(key) as handle:
            self.assertEqual(handle.read(), b"PNGDATA")

    def test_exists_and_delete(self):
        key = self.store.save("uploads/a/b.pdf", io.BytesIO(b"x"))
        self.assertTrue(self.store.exists(key))
        self.assertTrue(self.store.delete(key))
        self.assertFalse(self.store.exists(key))
        # Deleting a missing key reports "nothing removed".
        self.assertFalse(self.store.delete(key))

    def test_local_path_returns_contained_absolute(self):
        path = self.store.local_path("uploads/a/b.pdf")
        self.assertIsNotNone(path)
        self.assertTrue(path.is_absolute())
        self.assertTrue(storage.is_within(self.store.root, path))

    def test_public_url_uses_configured_base(self):
        store = storage.LocalStorage(root=self.root, public_base_url="https://cdn.example.com/")
        self.assertEqual(store.url("uploads/a/b.png", visibility="public"), "https://cdn.example.com/uploads/a/b.png")

    def test_public_url_falls_back_to_key(self):
        self.assertEqual(self.store.url("uploads/a/b.png", visibility="public"), "uploads/a/b.png")

    def test_private_url_is_none(self):
        self.assertIsNone(self.store.url("uploads/a/b.pdf", visibility="private"))

    def test_save_rejects_traversal_key(self):
        with self.assertRaises(storage.InvalidStorageKeyError):
            self.store.save("../escape.pdf", io.BytesIO(b"x"))

    def test_open_rejects_absolute_key(self):
        with self.assertRaises(storage.InvalidStorageKeyError):
            self.store.open("/etc/passwd")

    def test_save_enforces_max_bytes_and_removes_partial(self):
        dest = self.root / "uploads" / "big.pdf"
        with self.assertRaises(storage.FileTooLargeError):
            self.store.save("uploads/big.pdf", io.BytesIO(b"0123456789"), max_bytes=4)
        self.assertFalse(dest.exists())


# --------------------------------------------------------------------------- #
# R2Storage - mocked S3-compatible behaviour
# --------------------------------------------------------------------------- #
class R2StorageTests(unittest.TestCase):
    def setUp(self):
        modules, self.client, self.ClientError, self.BotoCoreError = _make_fake_aws()
        self._patch = patch.dict(sys.modules, modules)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.store = storage.R2Storage(
            endpoint_url="https://acct.r2.cloudflarestorage.com",
            bucket="tourpie-test",
            access_key_id="test-key",
            secret_access_key="test-secret",
            public_url="https://cdn.example.com",
        )

    def test_save_uploads_to_bucket_with_content_type(self):
        returned = self.store.save(
            "uploads/agency_media/5/logo.png", io.BytesIO(b"PNG"), content_type="image/png"
        )
        self.assertEqual(returned, "uploads/agency_media/5/logo.png")
        self.client.upload_fileobj.assert_called_once()
        args, kwargs = self.client.upload_fileobj.call_args
        self.assertEqual(args[1], "tourpie-test")
        self.assertEqual(args[2], "uploads/agency_media/5/logo.png")
        self.assertEqual(kwargs["ExtraArgs"], {"ContentType": "image/png"})

    def test_save_with_ceiling_reads_through_bounded_reader(self):
        self.store.save("uploads/a/b.pdf", io.BytesIO(b"x"), max_bytes=1024)
        reader = self.client.upload_fileobj.call_args.args[0]
        self.assertIsInstance(reader, storage._BoundedReader)

    def test_save_rejects_traversal_key(self):
        with self.assertRaises(storage.InvalidStorageKeyError):
            self.store.save("../x.pdf", io.BytesIO(b"x"))

    def test_open_returns_get_object_body(self):
        body = io.BytesIO(b"PAYLOAD")
        self.client.get_object.return_value = {"Body": body}
        self.assertIs(self.store.open("uploads/a/b.pdf"), body)
        self.client.get_object.assert_called_once_with(Bucket="tourpie-test", Key="uploads/a/b.pdf")

    def test_exists_true_on_head_object(self):
        self.assertTrue(self.store.exists("uploads/a/b.pdf"))
        self.client.head_object.assert_called_once_with(Bucket="tourpie-test", Key="uploads/a/b.pdf")

    def test_exists_false_on_not_found(self):
        self.client.head_object.side_effect = self.ClientError(
            {"Error": {"Code": "404"}}, "HeadObject"
        )
        self.assertFalse(self.store.exists("uploads/a/b.pdf"))

    def test_exists_reraises_unexpected_client_error(self):
        self.client.head_object.side_effect = self.ClientError(
            {"Error": {"Code": "AccessDenied"}}, "HeadObject"
        )
        with self.assertRaises(storage.StorageError):
            self.store.exists("uploads/a/b.pdf")

    def test_save_wraps_client_error(self):
        self.client.upload_fileobj.side_effect = self.ClientError(
            {"Error": {"Code": "AccessDenied"}}, "PutObject"
        )
        with self.assertRaises(storage.StorageError):
            self.store.save("uploads/a/b.pdf", io.BytesIO(b"x"))

    def test_save_wraps_botocore_error(self):
        self.client.upload_fileobj.side_effect = self.BotoCoreError("connection reset")
        with self.assertRaises(storage.StorageError):
            self.store.save("uploads/a/b.pdf", io.BytesIO(b"x"))

    def test_open_wraps_client_error(self):
        self.client.get_object.side_effect = self.ClientError(
            {"Error": {"Code": "NoSuchKey"}}, "GetObject"
        )
        with self.assertRaises(storage.StorageError):
            self.store.open("uploads/a/b.pdf")

    def test_open_wraps_botocore_error(self):
        self.client.get_object.side_effect = self.BotoCoreError("endpoint unreachable")
        with self.assertRaises(storage.StorageError):
            self.store.open("uploads/a/b.pdf")

    def test_exists_wraps_botocore_error(self):
        self.client.head_object.side_effect = self.BotoCoreError("endpoint unreachable")
        with self.assertRaises(storage.StorageError):
            self.store.exists("uploads/a/b.pdf")

    def test_delete_wraps_client_error(self):
        self.client.delete_object.side_effect = self.ClientError(
            {"Error": {"Code": "AccessDenied"}}, "DeleteObject"
        )
        with self.assertRaises(storage.StorageError):
            self.store.delete("uploads/a/b.pdf")

    def test_delete_wraps_botocore_error(self):
        self.client.delete_object.side_effect = self.BotoCoreError("connection reset")
        with self.assertRaises(storage.StorageError):
            self.store.delete("uploads/a/b.pdf")

    def test_delete_calls_delete_object(self):
        self.assertTrue(self.store.delete("uploads/a/b.pdf"))
        self.client.delete_object.assert_called_once_with(Bucket="tourpie-test", Key="uploads/a/b.pdf")

    def test_public_url_uses_public_base(self):
        self.assertEqual(
            self.store.url("uploads/agency_media/5/logo.png", visibility="public"),
            "https://cdn.example.com/uploads/agency_media/5/logo.png",
        )

    def test_public_url_without_base_raises(self):
        store = storage.R2Storage(
            endpoint_url="https://e", bucket="b", access_key_id="k", secret_access_key="s"
        )
        with self.assertRaises(storage.StorageError):
            store.url("uploads/a/b.png", visibility="public")

    def test_private_url_is_presigned(self):
        self.client.generate_presigned_url.return_value = "https://signed.example/abc"
        with patch.dict(os.environ, {"R2_PRESIGNED_URL_EXPIRY": "123"}):
            url = self.store.url("uploads/booking_documents/9/x.pdf", visibility="private")
        self.assertEqual(url, "https://signed.example/abc")
        _, kwargs = self.client.generate_presigned_url.call_args
        self.assertEqual(kwargs["Params"], {"Bucket": "tourpie-test", "Key": "uploads/booking_documents/9/x.pdf"})
        self.assertEqual(kwargs["ExpiresIn"], 123)

    def test_local_path_is_none(self):
        self.assertIsNone(self.store.local_path("uploads/a/b.pdf"))


# --------------------------------------------------------------------------- #
# Provider selection / configuration
# --------------------------------------------------------------------------- #
class FactoryConfigTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(storage.reset_storage_cache)
        storage.reset_storage_cache()

    def test_default_provider_is_local(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(storage.resolve_provider_name(), storage.STORAGE_PROVIDER_LOCAL)

    def test_unknown_provider_rejected(self):
        with self.assertRaises(storage.StorageError):
            storage.resolve_provider_name("gcs")

    def test_r2_requires_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(storage.StorageError) as ctx:
                storage.build_storage(storage.STORAGE_PROVIDER_R2)
        self.assertIn("R2_", str(ctx.exception))

    def test_r2_builds_with_full_config(self):
        modules = _make_fake_aws()[0]
        env = {
            "R2_ENDPOINT_URL": "https://acct.r2.cloudflarestorage.com",
            "R2_BUCKET": "tourpie-test",
            "R2_ACCESS_KEY_ID": "k",
            "R2_SECRET_ACCESS_KEY": "s",
            "R2_PUBLIC_URL": "https://cdn.example.com",
        }
        with patch.dict(sys.modules, modules), patch.dict(os.environ, env, clear=True):
            store = storage.build_storage(storage.STORAGE_PROVIDER_R2)
        self.assertIsInstance(store, storage.R2Storage)
        self.assertEqual(store.bucket, "tourpie-test")

    def test_local_dir_honors_storage_dir_env(self):
        with patch.dict(os.environ, {"STORAGE_DIR": str(Path(tempfile.gettempdir()) / "tourpie-xyz")}):
            self.assertEqual(
                storage.default_local_storage_dir(),
                (Path(tempfile.gettempdir()) / "tourpie-xyz").resolve(),
            )

    def test_get_storage_is_cached_and_resettable(self):
        first = storage.get_storage(storage.STORAGE_PROVIDER_LOCAL)
        self.assertIs(first, storage.get_storage(storage.STORAGE_PROVIDER_LOCAL))
        storage.reset_storage_cache()
        self.assertIsNot(first, storage.get_storage(storage.STORAGE_PROVIDER_LOCAL))

    def test_missing_boto3_surfaces_as_storage_error(self):
        # With no boto3 importable, opening an object must fail as a StorageError
        # (not a raw ImportError) so routers can map it to a clean response.
        store = storage.R2Storage(
            endpoint_url="https://e", bucket="b", access_key_id="k", secret_access_key="s"
        )
        real_import = __import__

        def _blocked(name, *args, **kwargs):
            if name.startswith("boto3") or name.startswith("botocore"):
                raise ImportError("blocked for test")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=_blocked):
            with self.assertRaises(storage.StorageError):
                store.open("uploads/a/b.pdf")


class _SingleRowQuery:
    def __init__(self, row):
        self._row = row

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._row


class _SingleRowDb:
    def __init__(self, row):
        self._row = row

    def query(self, model):
        return _SingleRowQuery(self._row)


def _admin():
    return types.SimpleNamespace(id=99, role="admin")


# --------------------------------------------------------------------------- #
# Agency application document download over mocked R2 (regression for Step 5)
# --------------------------------------------------------------------------- #
class R2AgencyApplicationDownloadTests(unittest.TestCase):
    """Agency verification documents must download through R2Storage (mocked S3)."""

    DOC_KEY = "uploads/agency_applications/1/business_license_lic.pdf"

    def setUp(self):
        modules, self.client, self.ClientError, _ = _make_fake_aws()
        self._aws = patch.dict(sys.modules, modules)
        self._aws.start()
        self.addCleanup(self._aws.stop)
        # Drive the real R2Storage code path against the mock client.
        self.store = storage.R2Storage(
            endpoint_url="https://acct.r2.cloudflarestorage.com",
            bucket="tourpie-test",
            access_key_id="k",
            secret_access_key="s",
        )
        self.store._client = self.client
        self._get_storage = patch.object(agencies.storage, "get_storage", return_value=self.store)
        self._get_storage.start()
        self.addCleanup(self._get_storage.stop)

    def _app_row(self):
        return types.SimpleNamespace(
            id=1,
            user_id=42,
            business_license_path=self.DOC_KEY,
            tourism_certificate_path=None,
            id_verification_path=None,
        )

    def test_r2_document_downloads_and_streams(self):
        body = io.BytesIO(b"%PDF-1.7 agency license")
        self.client.get_object.return_value = {"Body": body}
        response = agencies.download_agency_application_document(
            application_id=1, kind="business_license", db=_SingleRowDb(self._app_row()), user=_admin()
        )
        self.assertIsInstance(response, StreamingResponse)
        self.assertEqual(response.media_type, "application/pdf")
        self.client.get_object.assert_called_once_with(Bucket="tourpie-test", Key=self.DOC_KEY)

    def test_r2_document_missing_returns_404(self):
        self.client.head_object.side_effect = self.ClientError(
            {"Error": {"Code": "404"}}, "HeadObject"
        )
        with self.assertRaises(HTTPException) as ctx:
            agencies.download_agency_application_document(
                application_id=1, kind="business_license", db=_SingleRowDb(self._app_row()), user=_admin()
            )
        self.assertEqual(ctx.exception.status_code, 404)

    def test_r2_document_denied_to_unrelated_user(self):
        with self.assertRaises(HTTPException) as ctx:
            agencies.download_agency_application_document(
                application_id=1,
                kind="business_license",
                db=_SingleRowDb(self._app_row()),
                user=types.SimpleNamespace(id=7, role="user"),
            )
        self.assertEqual(ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)