from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from lstest.scripts import knowledge_collect as kc
from lstest.scripts import upload_lstest_patch as up


def _write(root: Path, rel: str, data: bytes | str = b"x") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)
    return path


class VendoredIdentityTest(unittest.TestCase):
    def test_uploader_and_collector_match_the_ark_node_checkout(self):
        here = Path(__file__).resolve().parent.parent
        ark_node = here.parent / "ark-node"
        if not ark_node.is_dir():
            self.skipTest("ark-node checkout not present")
        for local, shared in (
            (here / "scripts" / "upload_lstest_patch.py", ark_node / "ark_node" / "_upload_lstest_patch.py"),
            (here / "scripts" / "knowledge_collect.py", ark_node / "ark_node" / "knowledge_collect.py"),
        ):
            self.assertEqual(
                local.read_bytes().replace(b"\r\n", b"\n"),
                shared.read_bytes().replace(b"\r\n", b"\n"),
                f"{local.name} drifted from the shared implementation",
            )


class UnreadableDirectoryTest(unittest.TestCase):
    def test_unreadable_directory_is_accounted_as_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "logs/keep.log", "k\n")
            blocked = root / "locked"
            blocked.mkdir()
            real_walk = kc._os_walk

            def fake_walk(base, on_error=None):
                if on_error is not None:
                    on_error(PermissionError(13, "Permission denied", str(blocked)))
                return real_walk(base)

            with mock.patch.object(kc, "_os_walk", fake_walk):
                inventory = kc.collect_root(root)["inventory"]
            self.assertEqual([item["path"] for item in inventory["unreadable"]], ["locked"])
            self.assertEqual(
                inventory["requested"],
                inventory["collected"] + len(inventory["unreadable"]),
            )
            self.assertLess(inventory["coverage_ratio"], 1.0)


class _RecordingResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body
        self.headers: dict = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_RecordingResponse":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


class NetworkRetryTest(unittest.TestCase):
    def test_429_honours_retry_after_with_a_two_retry_ceiling(self):
        attempts: list[str] = []
        slept: list[float] = []

        def responder(request, timeout=None):
            attempts.append(request.full_url)
            if len(attempts) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "rate limited",
                    {"Retry-After": "5"}, io.BytesIO(b'{"error":"rate_limited"}'),
                )
            return _RecordingResponse(200, b'{"ok": true}')

        with mock.patch.object(up.urllib.request, "urlopen", responder), \
                mock.patch.object(up, "_sleep", slept.append):
            status, _ = up._request_json("http://fake", "GET", "/v1/x", "n1")
        self.assertEqual(status, 200)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(slept, [5.0])

    def test_auth_error_is_not_retried(self):
        attempts: list[str] = []
        slept: list[float] = []

        def responder(request, timeout=None):
            attempts.append(request.full_url)
            raise urllib.error.HTTPError(
                request.full_url, 403, "forbidden", {}, io.BytesIO(b'{"error":"forbidden"}'),
            )

        with mock.patch.object(up.urllib.request, "urlopen", responder), \
                mock.patch.object(up, "_sleep", slept.append):
            with self.assertRaises(up.UploadError) as caught:
                up._request_json("http://fake", "GET", "/v1/x", "n1")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(slept, [])


class _FakeStorage:
    def __init__(self) -> None:
        self.group = {"group_id": "kg", "group_key": "gk", "workspace": "noahsark",
                      "current_snapshot_id": ""}
        self.snapshots: dict[str, dict] = {}
        self.blobs: set[tuple[str, str]] = set()
        self.batches: dict[str, dict] = {}
        self.snapshot_seals = 0

    def resolve(self, api, node, token, manifest, group_id="", timeout=30, **kwargs):
        current = self.group["current_snapshot_id"]
        return dict(self.group), self.snapshots.get(current) if current else None

    def blob_exists(self, api, node, token, workspace, sha256, timeout=30, **kwargs):
        return (workspace, sha256) in self.blobs

    def put_blob(self, api, node, token, workspace, sha256, data, **kwargs):
        self.blobs.add((workspace, sha256))
        return 200, {}

    def get_batch(self, api, node, token, batch_id, **kwargs):
        return self.batches.get(batch_id)

    def request_json(self, api, method, path, node, token="", payload=None, timeout=60, **kwargs):
        if method == "GET" and path.endswith("/batches"):
            return 200, {"batches": [{"batch_id": b["batch_id"], "batch": b}
                                     for b in self.batches.values()]}
        if method == "GET" and "/snapshots/" in path:
            snapshot = self.snapshots.get(path.rsplit("/", 1)[-1])
            if snapshot is None:
                raise up.UploadError("snapshot missing", 404, "snapshot_not_found")
            return 200, {"snapshot": snapshot}
        if method == "POST" and path.endswith("/batches"):
            batch_id = "bat-" + hashlib.sha256(payload["batch_key"].encode()).hexdigest()[:24]
            if batch_id in self.batches:
                return 200, {"state": "existing", "batch": self.batches[batch_id]}
            self.batches[batch_id] = {
                "batch_id": batch_id, "state": "OPEN", "group_id": self.group["group_id"],
                "base_snapshot_id": payload.get("base_snapshot_id"),
                "execution_context": payload.get("execution_context") or {},
                "changes": list(payload["changes"]),
            }
            return 200, {"batch": self.batches[batch_id]}
        if method == "POST" and path.endswith("/seal"):
            batch_id = path.split("/batches/", 1)[1].split("/seal")[0]
            batch = self.batches[batch_id]
            parent = batch.get("base_snapshot_id") or ""
            merged = {item["path"]: item for item in self.snapshots.get(parent, {}).get("files", [])}
            for change in batch["changes"]:
                merged[change["path"]] = {
                    "path": change["path"], "sha256": change["sha256"],
                    "bytes": change["bytes"], "disposition": change["disposition"],
                }
            files = [merged[key] for key in sorted(merged)]
            snapshot_id = "snap-" + hashlib.sha256(
                (batch_id + json.dumps(files, sort_keys=True)).encode()).hexdigest()[:24]
            self.snapshots[snapshot_id] = {
                "snapshot_id": snapshot_id, "group_id": self.group["group_id"],
                "files": files, "trigger_batch_id": batch_id, "base_snapshot_id": parent,
            }
            self.snapshot_seals += 1
            batch.update({"state": "SEALED", "snapshot_id": snapshot_id})
            self.group["current_snapshot_id"] = snapshot_id
            return 200, {"state": "SEALED", "snapshot": self.snapshots[snapshot_id], "batch": batch}
        raise AssertionError(f"unexpected request {method} {path}")

    def patched(self):
        return mock.patch.multiple(
            up,
            _resolve_group=self.resolve,
            _blob_exists=self.blob_exists,
            _put_blob=self.put_blob,
            _get_batch=self.get_batch,
            _request_json=self.request_json,
        )


class SameGroupAttributionTest(unittest.TestCase):
    def _manifest(self, root: Path, name: str, content: str):
        target = _write(root, name, content)
        return up.build_manifest(
            node="n1", hostname="n1", task="T1", run="R1", base_commit="",
            base_version="2.9.44", files=[target], checks={}, log_sample=[],
            log_sample_note="", root=root, source_kind="document",
        )

    def test_later_upload_does_not_take_over_the_earlier_batch_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = _FakeStorage()
            with fake.patched():
                manifest_a, payloads_a = self._manifest(root, "a.md", "alpha\n")
                first, _ = up.upload_group(api="http://fake", node="n1", token="",
                                           manifest=manifest_a, payloads=payloads_a)
                batch_a = first["batch"]["batch_id"]
                snap_a = first["snapshot"]["snapshot_id"]
                manifest_b, payloads_b = self._manifest(root, "b.md", "beta\n")
                up.upload_group(api="http://fake", node="n1", token="",
                                manifest=manifest_b, payloads=payloads_b)
                retry, final_manifest = up.upload_group(
                    api="http://fake", node="n1", token="",
                    manifest=dict(manifest_a, created_at="2026-12-30 03:00:00"),
                    payloads=payloads_a,
                )
            self.assertEqual(retry["state"], "already_sealed")
            self.assertEqual(retry["batch"]["batch_id"], batch_a)
            self.assertEqual(retry["snapshot"]["snapshot_id"], snap_a)
            self.assertEqual(fake.snapshot_seals, 2)
            self.assertEqual(final_manifest["version"], "2.9.44")
            self.assertEqual(final_manifest["source_links"][0]["version"], "2.9.44")


if __name__ == "__main__":
    unittest.main()
