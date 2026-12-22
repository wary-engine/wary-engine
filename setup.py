"""Stage root-level documentation and kit assets into `wary/_kit` during package builds."""
from __future__ import annotations

from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py

_KIT_ROOT_FILES: tuple[str, ...] = (
    'README.md',
    'AGENTS.md',
    'Wary-Quick-Reference.pdf',
    'Wary-Security-Guide.pdf',
    'SECURITY.md',
    'CHANGELOG.md',
    'CONTRIBUTING.md',
    'LICENSE',
    'NOTICE',
)


class _StageKitBuildPy(build_py):
    def run(self) -> None:
        super().run()
        if getattr(self, 'editable_mode', False):
            return
        root = Path(__file__).resolve().parent
        kit_dir = Path(self.build_lib) / 'wary' / '_kit'
        kit_dir.mkdir(parents=True, exist_ok=True)
        for name in _KIT_ROOT_FILES:
            # Keep pre-staged source kit assets (such as offline README.md when root README.md is rewritten for PyPI),
            # while always refreshing build_lib from root on repeat `pip install .` rebuilds in a clone.
            if (root / 'wary' / '_kit' / name).is_file():
                continue
            src = root / name
            if src.is_file():
                shutil.copyfile(src, kit_dir / name)


setup(cmdclass={'build_py': _StageKitBuildPy})
