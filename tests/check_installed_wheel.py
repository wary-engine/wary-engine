"""Run against a normal base install with python -I tests/check_installed_wheel.py."""
from importlib import metadata, resources
import json
import os
from pathlib import Path
import subprocess
import sysconfig
import tempfile

from wary.cli import CORE_COMMANDS, OPS_COMMANDS


def main():
    checkout = Path(__file__).resolve().parents[1]
    package = resources.files('wary')
    template = package.joinpath('config', 'wary.yaml.example')
    assert template.read_bytes() == (checkout / 'config/wary.yaml.example').read_bytes()
    cli = Path(sysconfig.get_path('scripts')) / ('wary.exe' if os.name == 'nt' else 'wary')
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state = root / 'state'
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('WARY_', 'GRAPHITI_')) and k != 'CONFIG_PATH'}
        env.update(WARY_STATE_ROOT=str(state), WARY_NO_DOTENV='1', WARY_NO_KEYCHAIN='1',
                   HOME=tmp, USERPROFILE=tmp, APPDATA=tmp, PYTHONIOENCODING='utf-8')

        def run(*args):
            return subprocess.check_output([cli, *args], cwd=root, env=env, encoding='utf-8',
                                           timeout=60)

        assert run('--version').strip() == f"wary {metadata.version('wary-engine')}"
        for name, *_ in (*CORE_COMMANDS, *OPS_COMMANDS):
            assert 'usage:' in run(name, '--help').lower(), name
        for adapter in ('codex', 'antigravity'):
            assert 'usage:' in run('hook', adapter, '--help').lower(), adapter

        status = json.loads(run('preflight', '--status'))
        assert status['configured_target']['profile'] == 'local', status
        private_config = state / 'config/wary.yaml'
        private_config.parent.mkdir(parents=True, exist_ok=True)
        private_config.write_text('graphiti:\n  group_id: wheel-check\n', encoding='utf-8')
        status = json.loads(run('preflight', '--status'))
        assert status['configured_target']['group'] == 'wheel-check', status
        run('hook', 'arm', '1')
        assert json.loads(run('hook', 'status'))['arm'] == 1
        assert (state / 'data/state/memory/settings.json').is_file()
        assert not (root / 'data').exists()


if __name__ == '__main__':
    main()
