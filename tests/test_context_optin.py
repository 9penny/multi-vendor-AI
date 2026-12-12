import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvai import repo_context as ctx


class SessionContextTest(unittest.TestCase):
    def test_opt_in_is_per_source_and_checked_before_reads(self):
        with tempfile.TemporaryDirectory() as cfg, patch.dict(os.environ, {'MVAI_CONFIG_DIR': cfg}):
            os.environ.pop('MVAI_DISABLE_REPO_CONTEXT', None)
            os.environ.pop('MVAI_REPO_CONTEXT', None)
            root = Path(cfg)
            (root / 'repo-context').write_text('off\n')
            for source in (None, 'aoci', 'codegraph', 'aoci,codegraph', 'unknown'):
                if source is not None:
                    os.environ['MVAI_REPO_CONTEXT'] = source
                with self.subTest(source=source), \
                     patch.object(ctx, '_load_aoci_snapshot', return_value=None) as aoci, \
                     patch.object(ctx, '_has_local_codegraph_db', return_value=False) as cg:
                    ctx.collect_review_context(root, ['main.py'])
                    ctx.collect_critique_context(root, 'main.py')
                    ctx.collect_claude_ui_context(root, ['main.py'])
                    ctx.inspect_repo_indexes(root)
                    self.assertEqual(aoci.call_count, 4 if 'aoci' in (source or '') else 0)
                    self.assertEqual(cg.call_count, 4 if 'codegraph' in (source or '') else 0)

    def test_fresh_session_does_not_inherit_index_selection(self):
        with tempfile.TemporaryDirectory() as cfg, patch.dict(os.environ, {"MVAI_CONFIG_DIR": cfg}):
            os.environ.pop("MVAI_DISABLE_REPO_CONTEXT", None)
            os.environ.pop("MVAI_REPO_CONTEXT", None)
            self.assertEqual(ctx.enabled_repo_context_sources(), set())
            (Path(cfg) / "repo-context").write_text("codegraph")
            self.assertEqual(ctx.enabled_repo_context_sources(), set())
            with patch.dict(os.environ, {"MVAI_REPO_CONTEXT": "aoci"}):
                self.assertEqual(ctx.enabled_repo_context_sources(), {"aoci"})
            self.assertEqual(ctx.enabled_repo_context_sources(), set())

    def test_kill_switch_prevents_status_probes(self):
        with patch.dict(os.environ, {"MVAI_DISABLE_REPO_CONTEXT": "1", "MVAI_REPO_CONTEXT": "aoci,codegraph"}), \
             patch.object(ctx, "_load_aoci_snapshot") as aoci, patch.object(ctx, "_has_local_codegraph_db") as cg:
            self.assertEqual(ctx.inspect_repo_indexes(Path.cwd()), {"aoci": False, "codegraph": False})
            aoci.assert_not_called()
            cg.assert_not_called()
