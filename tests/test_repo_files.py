import hashlib
import os
from pathlib import Path
import tempfile
import unittest

from mvai.gpt_engine import _hash_untracked_file
from mvai.repo_context import _safe_open_repo_bytes
from mvai.repo_files import open_repo_entry


class RepoEntryTests(unittest.TestCase):
    def test_nested_regular_file_hash_and_read_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = root / "nested"
            child.mkdir()
            path = child / "sample.py"
            for size in (0, 64000, 64001, 135000):
                with self.subTest(size=size):
                    data = b"z" * size
                    path.write_bytes(data)
                    with open_repo_entry(root, "nested/sample.py") as stream:
                        actual = _hash_untracked_file(stream)
                    self.assertEqual(actual, (size, hashlib.sha256(data).hexdigest(),
                                              data if size <= 64000 else None))
                    self.assertEqual(_safe_open_repo_bytes(root, "nested/sample.py", 64000),
                                     data if size <= 64000 else None)
                    self.assertEqual(_safe_open_repo_bytes(root, "nested/sample.py", 16, True), data[:16])

    def test_reject_invalid_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            for rel in ("../sample", "a/../sample", "a/C:sample", "/sample", "a\\..\\sample"):
                with self.subTest(rel=rel), self.assertRaises(OSError):
                    with open_repo_entry(Path(tmp), rel):
                        self.fail("invalid path accepted")

    @unittest.skipUnless(os.name == "nt", "Windows directory junction")
    def test_windows_junction_is_rejected_as_parent_and_as_leaf(self):
        import _winapi

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "folder"
            folder.mkdir()
            (folder / "sample").write_bytes(b"sample")
            _winapi.CreateJunction(str(folder), str(root / "alias"))
            for rel in ("alias", "alias/sample"):
                for allow_link in (False, True):
                    with self.subTest(rel=rel, allow_link=allow_link), self.assertRaises(OSError):
                        with open_repo_entry(root, rel, allow_link=allow_link):
                            self.fail("junction accepted")

    def test_linked_directory_is_rejected_and_leaf_link_only_returns_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "folder").mkdir()
            (root / "folder" / "sample").write_bytes(b"sample")
            try:
                (root / "alias").symlink_to("folder", target_is_directory=True)
                (root / "link").symlink_to("folder/sample")
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("symlink privilege unavailable")
                raise
            with self.assertRaises(OSError), open_repo_entry(root, "alias/sample", allow_link=True):
                self.fail("linked directory accepted")
            with open_repo_entry(root, "link", allow_link=True) as value:
                self.assertEqual(Path(value), Path("folder/sample"))
            self.assertIsNone(_safe_open_repo_bytes(root, "link"))
