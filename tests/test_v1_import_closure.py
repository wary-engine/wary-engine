import ast
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = {
    'load', 'experiments', 'mlflow', 'star', 'star_infer', 'philosophy', 'world_state', 'links',
    'project_assign', 'project_context', 'people', 'email_pass', 'email_project',
    'copies', 'artifacts', 'shared_read',
    'dev_sources', 'frozen_sources', 'live_sources',
    'stage1_sources', 'antigravity_call', 'fallback_process', 'log_model',
    'session_judge', 'uncovered', 'batch', 'review_extract', 'adjudication',
    'findings', 'librarian_job', 'memory_agents.adjudication', 'memory_agents.findings',
    'memory_agents.librarian_job',
}


def _guarded(ancestors):
    for node in ancestors:
        if isinstance(node, ast.Try):
            return True
    return False


class V1ClosureTests(unittest.TestCase):
    def test_no_experiments_or_unguarded_optional_imports(self):
        py_files = [
            *sorted((ROOT / 'wary').rglob('*.py')),
        ]
        self.assertGreaterEqual(len(py_files), 75)
        for path in py_files:
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=rel)

            def walk(node, ancestors):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split('.')[0]
                        self.assertNotEqual(top, 'experiments', f'{rel}:{node.lineno}')
                        if (alias.name in FORBIDDEN or top in FORBIDDEN) and not _guarded(ancestors):
                            self.fail(f'{rel}:{node.lineno}: unguarded optional/unexported import {alias.name}')
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split('.')[0]
                    self.assertNotEqual(top, 'experiments', f'{rel}:{node.lineno}')
                    if (node.module in FORBIDDEN or top in FORBIDDEN) and not _guarded(ancestors):
                        self.fail(f'{rel}:{node.lineno}: unguarded optional/unexported import from {node.module}')
                for child in ast.iter_child_nodes(node):
                    walk(child, [*ancestors, node])

            walk(tree, [])

    def test_package_mode_imports_without_subdir_on_sys_path(self):
        script = (
            "import importlib.util, sys\n"
            "sys.path[:] = [p for p in sys.path if not p.replace(chr(92), '/').endswith('/wary')]\n"
            "import wary.cli, wary.hooks.codex_memory, wary.hooks.antigravity_memory, wary.hooks.wary_prompt\n"
            "import wary.graph.belief_prereview, wary.graph.person_names, wary.graph.projection_target\n"
            "import wary.extract.calls, wary.extract.api_billing, wary.extract.local_profile, wary.extract.model_receipts, wary.extract.floor_spans, wary.extract.lenses\n"
            "import wary.intake.personal_sources, wary.intake.chat_export_sources, wary.intake.case_studies, wary.intake.admit, wary.intake.scrub\n"
            "import wary.graph.assertion_reader, wary.graph.concept_correspondence, wary.extract.source_complexity\n"
            "if importlib.util.find_spec('graphiti_core'):\n"
            "    import wary.recall.canonical_search, wary.extract.extraction_prompts, wary.extract.runtime_profile\n"
            "    if importlib.util.find_spec('mcp'):\n"
            "        import wary.recall.serve\n"
            "assert 'mlflow' not in sys.modules\n"
        )
        proc = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_wary_hook_switch_and_antigravity_user_text_in_package_mode(self):
        import json
        import tempfile

        strip_path = "sys.path[:] = [p for p in sys.path if not p.replace(chr(92), '/').endswith('/wary')]\n"
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, WARY_MEMORY_DIR=tmp)
            cli_script = (
                "import io, json, sys\n"
                "from contextlib import redirect_stdout\n"
                + strip_path +
                "import wary.hooks.wary_prompt as wp\n"
                "outputs = []\n"
                "for argv in (['on'], ['arm', '1'], ['status'], ['off'], ['forget']):\n"
                "    buf = io.StringIO()\n"
                "    with redirect_stdout(buf):\n"
                "        rc = wp.cli(argv)\n"
                "    assert rc == 0, (argv, rc)\n"
                "    outputs.append(json.loads(buf.getvalue()))\n"
                "assert outputs[0]['enabled'] is True\n"
                "assert outputs[1]['arm'] == 1\n"
                "assert outputs[2]['enabled'] is True and outputs[2]['arm'] == 1\n"
                "assert outputs[3]['enabled'] is False and outputs[3]['arm'] == 0\n"
                "assert outputs[4]['sessions'] == [] and outputs[4]['arm'] == 0\n"
                "assert wp.antigravity_user_text('hello') == 'hello'\n"
            )
            cli_proc = subprocess.run([sys.executable, '-c', cli_script], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(cli_proc.returncode, 0, cli_proc.stdout + cli_proc.stderr)
            settings_path = Path(tmp) / 'settings.json'
            self.assertTrue(settings_path.is_file())
            self.assertEqual(json.loads(settings_path.read_text(encoding='utf-8')),
                             {'enabled': False, 'all': False, 'sessions': [], 'arm': 0})


if __name__ == '__main__':
    unittest.main()
