"""Wary Engine — local-first, evidence-anchored personal memory engine."""
import os

__version__ = '1.0.0a50'


def _no_dotenv() -> bool:
    return (os.environ.get('WARY_NO_DOTENV') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _guard_third_party_dotenv() -> None:
    """Keep third-party bare load_dotenv() (e.g. graphiti_core) from walking parent dirs under WARY_NO_DOTENV=1."""
    if not _no_dotenv():
        return
    try:
        import dotenv
    except ImportError:
        return
    orig = getattr(dotenv, 'load_dotenv', None)
    if orig is None or getattr(orig, '_wary_guarded', False):
        return

    def _guarded_load_dotenv(dotenv_path=None, *args, **kwargs):
        if dotenv_path is None and _no_dotenv():
            return False
        return orig(dotenv_path=dotenv_path, *args, **kwargs)

    _guarded_load_dotenv._wary_guarded = True  # type: ignore[attr-defined]
    dotenv.load_dotenv = _guarded_load_dotenv


# Disable upstream Graphiti PostHog telemetry by default across both local and API profiles.
os.environ.setdefault('GRAPHITI_TELEMETRY_ENABLED', 'false')

_guard_third_party_dotenv()

